# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``color-marker``: which named zone each color marker is in, or that it is not seen
(VID-034..038).

spec-video §Design, ``color-marker``. The trigger knows nothing about what a marker is
on: the markers, their colors and least sizes, the zones and the guards come from a
marker set the consumer writes (:mod:`.marker_set`), named by an absolute path in the
attachment.

Per read frame (about one per ``sample_s`` of the frames' own time): reduce the set's
bounds to the working size by a whole factor, check the exposure, and for each marker
find the patches of its colors. The largest, if it has at least the marker's least
size, puts the marker in the first zone that holds its centre, or ``elsewhere``;
otherwise the marker reads ``unknown``, ``unseen``. Over time each marker follows
``reference-match``'s rule (:mod:`.held`).

It is a heuristic and says so. Its sizes are counts of pixels, not confidences.
numpy is imported when the attachment is built, not at import.

``proof()`` (VID-041) is the bounds, watched; the masks; the zones, named; and for
each marker the lit cells of its colors and the centre of its largest patch, ``found``
when it is seen at its least size and ``missed`` otherwise.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .frame import Frame, require_numpy
from .held import Held
from .luma import LUMA, block_rgb
from .marker_set import ELSEWHERE, Marker, MarkerSet, load_marker_set
from .proof import Box, Cells, Point, Proof
from .reference_match import CLIPPED_HIGH, CLIPPED_LOW, DEFAULTS, _seconds
from .reference_set import box_pixels
from .triggers import BaseTrigger, TriggerConfigError, TriggerEvent, incident_key

#: Every key an attachment of color-marker may carry.
KEYS = frozenset({"marker_set", "severity", *DEFAULTS})
METHOD = "color_patch"
#: The reasons a marker reads ``unknown``; both make a left zone ``unknown``, not ``changing``.
GUARD_REASONS = ("exposure", "unseen")
#: Patches: the bounds are cut into cells this many working pixels on a side, and a cell
#: with at least ``LIT`` matching pixels is lit; lit cells that touch are one patch.
CELL = 4
LIT = 2
#: Decimals a position keeps in an event or in ``health()``.
DECIMALS = 4


def _path(config: Mapping[str, Any]) -> Path:
    value = config.get("marker_set")
    if not isinstance(value, str) or not value.strip():
        raise TriggerConfigError(
            "color-marker needs marker_set, the absolute path of a marker set file",
            fix='add marker_set = "/absolute/path/to/the/set.json" to the attachment',
        )
    path = Path(value)
    if not path.is_absolute():
        raise TriggerConfigError(
            f"marker_set {value!r} is not an absolute path: the capture process does not run "
            "in the directory the connector file was written from",
            fix=f"give marker_set as an absolute path, such as {str(Path.cwd() / value)!r}",
        )
    return path


@dataclass(frozen=True)
class _Reading:
    """What one read frame says about one marker, before time is taken into account."""

    label: str | None
    reasons: tuple[str, ...]
    position: tuple[float, float] | None
    pixels: int | None
    patches: int | None
    #: The lit cells of the marker's colors over the bounds' cell grid (``None``: none lit).
    cells: Any = field(default=None, compare=False)


class _Compiled:
    """A marker set as arrays, ready to read a working-size crop of the set's bounds with."""

    def __init__(self, markers: MarkerSet) -> None:
        np = require_numpy()
        self.np = np
        self.set = markers
        width, height = markers.working_size
        self.size = (width, height)
        self.rows, self.cols = box_pixels(markers.bounds, width, height)
        full = np.ones((height, width), dtype=bool)
        for box in markers.masks:
            r, c = box_pixels(box, width, height)
            full[r, c] = False
        self.unmasked = full[self.rows, self.cols]
        h, w = self.unmasked.shape
        self.grid = (-(-h // CELL), -(-w // CELL))
        gh, gw = self.grid
        #: Each working pixel's centre, as fractions of the frame, over the padded grid.
        self.ys = (np.arange(gh * CELL, dtype=np.float64) + self.rows.start + 0.5) / height
        self.xs = (np.arange(gw * CELL, dtype=np.float64) + self.cols.start + 0.5) / width
        self.weights = np.asarray(LUMA, dtype=np.float32)
        #: The cell grid as fractions of the frame (its last row and column may pass the
        #: bounds by under a cell; kept inside the frame).
        self.grid_bounds = (
            self.cols.start / width,
            self.rows.start / height,
            min(1.0, (self.cols.start + gw * CELL) / width),
            min(1.0, (self.rows.start + gh * CELL) / height),
        )

    def crop(self, array: Any, k: int) -> Any:
        """The set's bounds of a frame ``k`` times the working size, reduced to it."""
        rows, cols = self.rows, self.cols
        return block_rgb(array[rows.start * k : rows.stop * k, cols.start * k : cols.stop * k], k)

    def read(self, rgb: Any) -> dict[str, _Reading]:
        np = self.np
        luma = rgb @ self.weights
        seen = luma[self.unmasked]
        mean = float(seen.mean(dtype=np.float64)) if seen.size else 0.0
        clipped = (
            float(np.count_nonzero((seen <= CLIPPED_LOW) | (seen >= CLIPPED_HIGH))) / seen.size
            if seen.size
            else 1.0
        )
        low, high = self.set.guards.exposure
        if not low <= mean <= high or clipped > self.set.guards.clipped:
            return {
                m.name: _Reading(None, ("exposure",), None, None, None) for m in self.set.markers
            }
        hue, saturation, value, colored = self._hsv(rgb)
        base = colored & self.unmasked
        return {m.name: self._marker(m, base, hue, saturation, value) for m in self.set.markers}

    def _hsv(self, rgb: Any) -> tuple[Any, Any, Any, Any]:
        """The hexcone's hue (degrees), saturation and value (fractions), and which pixels have
        a hue at all (a spread between their channels). Channel by channel: a reduction over
        the last axis of three is many times slower in numpy."""
        np = self.np
        r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
        top = np.maximum(np.maximum(r, g), b)
        spread = top - np.minimum(np.minimum(r, g), b)
        colored = spread > 0
        scale = np.divide(np.float32(60.0), spread, out=np.zeros_like(spread), where=colored)
        red_top = top == r
        green_top = ~red_top & (top == g)
        hue = np.where(red_top, g - b, np.where(green_top, b - r, r - g)) * scale
        hue += np.where(
            red_top, np.float32(0.0), np.where(green_top, np.float32(120.0), np.float32(240.0))
        )
        hue[hue < 0] += np.float32(360.0)
        saturation = np.divide(spread, top, out=np.zeros_like(spread), where=top > 0)
        return hue, saturation, top * np.float32(1.0 / 255.0), colored

    def _marker(self, marker: Marker, base: Any, hue: Any, sat: Any, val: Any) -> _Reading:
        a, b = marker.hue
        in_hue = (hue >= a) & (hue <= b) if a < b else (hue >= a) | (hue <= b)
        match = (
            base
            & in_hue
            & (sat >= marker.saturation[0])
            & (sat <= marker.saturation[1])
            & (val >= marker.value[0])
            & (val <= marker.value[1])
        )
        patches, lit = self._patches(match)
        big = [p for p in patches if p[0] >= marker.min_pixels]
        if not patches:
            return _Reading(None, ("unseen",), None, 0, 0, lit)
        pixels, x, y = patches[0]
        position = (round(x, DECIMALS), round(y, DECIMALS))
        if not big:
            return _Reading(None, ("unseen",), position, pixels, 0, lit)
        zone = next(
            (
                z.name
                for z in self.set.zones
                if z.box[0] <= x < z.box[2] and z.box[1] <= y < z.box[3]
            ),
            ELSEWHERE,
        )
        return _Reading(zone, (), position, pixels, len(big), lit)

    def _patches(self, match: Any) -> tuple[list[tuple[int, float, float]], Any]:
        """``(pixels, x, y)`` of each patch, largest first (spec-video §Design, step 4), and
        the lit cells (``None`` when none is)."""
        np = self.np
        gh, gw = self.grid
        h, w = match.shape
        if not match.any():
            return [], None
        padded = np.zeros((gh * CELL, gw * CELL), dtype=np.uint8)
        padded[:h, :w] = match
        # Matching pixels per column within each band of cell rows, and per row within each
        # band of cell columns: their sums give each cell's count and its pixels' positions.
        by_col = padded.reshape(gh, CELL, gw * CELL).sum(axis=1, dtype=np.int32)
        by_row = padded.reshape(gh * CELL, gw, CELL).sum(axis=2, dtype=np.int32)
        counts = by_col.reshape(gh, gw, CELL).sum(axis=2)
        lit = counts >= LIT
        if not lit.any():
            return [], None
        sum_x = (by_col * self.xs).reshape(gh, gw, CELL).sum(axis=2)
        sum_y = (by_row * self.ys[:, None]).reshape(gh, CELL, gw).sum(axis=1)
        todo = {(int(i), int(j)) for i, j in zip(*np.nonzero(lit), strict=True)}
        out: list[tuple[int, float, float]] = []
        while todo:
            stack = [todo.pop()]
            n, sx, sy = 0, 0.0, 0.0
            while stack:
                i, j = stack.pop()
                n += int(counts[i, j])
                sx += float(sum_x[i, j])
                sy += float(sum_y[i, j])
                for di in (-1, 0, 1):
                    for dj in (-1, 0, 1):
                        if (i + di, j + dj) in todo:
                            todo.remove((i + di, j + dj))
                            stack.append((i + di, j + dj))
            out.append((n, sx / n, sy / n))
        out.sort(key=lambda p: (-p[0], p[1], p[2]))
        return out, lit


class _Marker(Held):
    """One marker's state over time (:class:`Held`), and its last reading."""

    def __init__(self, name: str, labels: tuple[str, ...]) -> None:
        super().__init__(name, labels)
        self.reading: _Reading | None = None


class ColorMarkerTrigger(BaseTrigger):
    """Where each marker of a set is: in which named zone, elsewhere, or not seen."""

    name = "color-marker"
    version = "0.1.0"
    description = (
        "Which named zone of the view each marker of a set is in, by its color, or elsewhere, or "
        "that it is not seen: a heuristic that finds the largest patch of each marker's colors and "
        "reads unknown, with the reason, when the exposure fails or the marker is not seen. The "
        "markers, colors, sizes and zones are the consumer's; its sizes are pixel counts, not a "
        "confidence."
    )

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        unknown = sorted(set(self.config) - KEYS)
        if unknown:
            raise TriggerConfigError(
                f"color-marker has no setting {', '.join(unknown)} (its settings: "
                f"{', '.join(sorted(KEYS))})",
                fix=f"remove or correct {', '.join(unknown)}",
            )
        path = _path(self.config)
        self.sample_s = _seconds(self.config, "sample_s")
        self.dwell_s = _seconds(self.config, "dwell_s")
        self.leave_s = _seconds(self.config, "leave_s")
        self.heartbeat_s = _seconds(self.config, "heartbeat_s", above_zero=True)
        self.marker_set = load_marker_set(path)
        self._compiled = _Compiled(self.marker_set)
        self._reset()

    def _reset(self) -> None:
        self._frames = 0
        self._matched = 0
        self._last_t: float | None = None
        self._session: str | None = None
        self._factor: int | None = None
        labels = (*(z.name for z in self.marker_set.zones), ELSEWHERE)
        self._markers = {m.name: _Marker(m.name, labels) for m in self.marker_set.markers}
        self._proof: Proof | None = None

    def start(self) -> None:
        self._reset()

    # ---- one frame -------------------------------------------------------------------

    def _factor_of(self, frame: Frame) -> int:
        width, height = self._compiled.size
        rows, cols = int(frame.array.shape[0]), int(frame.array.shape[1])
        k = rows // height
        if k < 1 or rows != k * height or cols != k * width:
            name = self.marker_set.name
            raise TriggerConfigError(
                f"a {cols}x{rows} frame is not a whole multiple of marker set {name}'s working "
                f"size {width}x{height}, so it cannot be read with it",
                fix=f"set {name}'s working size to one that divides {cols}x{rows} by a whole "
                f"number, or set the source to a multiple of {width}x{height} (such as "
                f"{2 * width}x{2 * height})",
            )
        return k

    def observe(self, frame: Frame) -> Iterable[TriggerEvent]:
        self._frames += 1
        t = datetime.fromisoformat(frame.ts).timestamp()
        new_session = frame.session_id != self._session
        back = self._last_t is not None and t < self._last_t
        if (
            not new_session
            and not back
            and self._last_t is not None
            and t - self._last_t < self.sample_s
        ):
            return []
        if (new_session and self._session is not None) or back:
            for marker in self._markers.values():
                marker.restart_run()
                if back:
                    marker.clamp(t)
        self._session, self._last_t = frame.session_id, t
        k = self._factor_of(frame)
        self._factor = k
        readings = self._compiled.read(self._compiled.crop(frame.array, k))
        self._matched += 1
        self._proof = None
        events: list[TriggerEvent] = []
        for name, reading in readings.items():
            marker = self._markers[name]
            marker.reading = reading
            said = marker.step(
                t,
                frame.ts,
                reading.label,
                reading.reasons,
                dwell_s=self.dwell_s,
                leave_s=self.leave_s,
                heartbeat_s=self.heartbeat_s,
                guards=GUARD_REASONS,
                key=lambda episode: incident_key(frame.stream, self.label, episode),
            )
            events += [self._event(frame, marker, s.kind, s.episode, **s.extra) for s in said]
        return events

    def _event(
        self, frame: Frame, marker: _Marker, kind: str, episode: str, **extra: Any
    ) -> TriggerEvent:
        reading = marker.reading
        detail = {
            "marker": marker.name,
            **extra,
            "state": marker.state,
            "reasons": list(marker.reasons),
            "position": list(reading.position) if reading and reading.position else None,
            "pixels": reading.pixels if reading else None,
            "patches": reading.patches if reading else None,
            "method": METHOD,
            "heuristic": True,
            "marker_set": self.marker_set.name,
            "marker_version": self.marker_set.version,
        }
        return self.event(frame, kind, episode, score=None, detail=detail)

    # ---- what it says about itself ------------------------------------------------------

    def proof(self) -> Proof | None:
        """What the last read frame showed (VID-041); the same object until the next one."""
        if self._matched == 0:
            return None
        if self._proof is None:
            ms = self.marker_set
            marks: list[Any] = [Box(tuple(ms.bounds), "watched", ms.name)]
            marks += [Box(tuple(m), "masked") for m in ms.masks]
            marks += [Box(tuple(z.box), "zone", z.name) for z in ms.zones]
            lines = []
            for name, marker in self._markers.items():
                reading = marker.reading
                if reading is None:
                    continue
                role = "found" if reading.label is not None else "missed"
                if reading.cells is not None:
                    marks.append(Cells(self._compiled.grid_bounds, reading.cells, role))
                if reading.position is not None:
                    marks.append(Point(reading.position, role, f"{name} {reading.pixels} px"))
                reasons = f" ({', '.join(marker.reasons)})" if marker.reasons else ""
                size = f", {reading.pixels} px" if reading.pixels else ""
                lines.append(f"{name}: {marker.state}{reasons}{size}")
            self._proof = Proof(marks=tuple(marks), lines=tuple(lines))
        return self._proof

    def health(self) -> dict[str, Any]:
        """The set, the counters, the working size, and each marker's state (spec-video
        §Design, ``color-marker``, ``health()``)."""
        ms = self.marker_set
        markers = {}
        for name, marker in self._markers.items():
            reading = marker.reading
            markers[name] = {
                "state": marker.state,
                "since": marker.since,
                "label": marker.reported,
                "reasons": list(marker.reasons),
                "position": list(reading.position) if reading and reading.position else None,
                "pixels": reading.pixels if reading else None,
                "patches": reading.patches if reading else None,
                "counts": dict(marker.counts),
                "changes": marker.changes,
                "returned": marker.returned,
                "open": marker.change_key,
            }
        return {
            "marker_set": {
                "name": ms.name,
                "version": ms.version,
                "path": str(ms.path),
                "sha256": ms.sha256,
            },
            "heuristic": True,
            "frames": self._frames,
            "matched": self._matched,
            "analysis": None
            if self._factor is None
            else {"working_size": list(ms.working_size), "factor": self._factor},
            "markers": markers,
        }

    def stop(self) -> None:
        return None


def build(config: Mapping[str, Any]) -> ColorMarkerTrigger:
    return ColorMarkerTrigger(config)


__all__ = [
    "CELL",
    "ColorMarkerTrigger",
    "GUARD_REASONS",
    "KEYS",
    "LIT",
    "METHOD",
    "build",
]
