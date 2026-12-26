# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``reference-position``: where a set's reference picture sits in a search box, or unknown
(VID-050..054).

spec-video §Design, ``reference-position``. The trigger knows nothing about what is in
view or what a position means: the items, their search boxes, their pictures and the
least match come from a position set the consumer builds (:mod:`.position_set`), named by
an absolute path in the attachment. It reports a position in fractions of the frame; a
consumer that turns a position into a quantity calibrates it and declares that quantity's
uncertainty itself.

Each frame, each item's box is reduced to the set's working size and averaged over time
with a time constant of ``smooth_s`` (0: none), which calms a fast shimmer in front of
the thing watched. About once per ``sample_s`` of the frames' own time, each picture of
the item is correlated with every place it fits in the averaged box (normalized
correlation); the best place wins if it reaches the item's ``min_match``, and its row and
column are refined to a fraction of a pixel. Otherwise the item reads ``unknown`` with the
reason: ``flat`` (the box shows nothing), ``unmatched`` (nothing matches well enough), and
``edge`` with it when the best place touches the box's edge; ``faint`` when the item sets
``min_contrast`` and the best place shows less than that share of its picture's contrast (a
correlation ignores brightness, so a dim view can match a shape out of its noise); ``off-track``
when the item sets a ``track`` (the line it moves on) and the best place's centre is farther from
it than ``within``.

Events: the first reading and each move of ``report_change`` or more (in fractions of the
frame) from the last position written are moments (``occurred``); going unknown opens an
episode (``started``) that reading again ends (``ended``); a heartbeat comes at least every
``heartbeat_s`` in every state. It is a heuristic and says so; its scores are correlations,
not confidences. numpy is imported when the attachment is built, not at import.
"""

from __future__ import annotations

import math
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .frame import Frame, require_numpy
from .luma import block_luma
from .position_set import Item, PositionSet, load_position_set
from .proof import Box, Proof
from .reference_set import FLAT_STD, box_pixels
from .triggers import BaseTrigger, TriggerConfigError, TriggerEvent

#: Every setting but ``position_set`` (required) and ``severity``, with its default.
DEFAULTS: dict[str, float] = {
    "sample_s": 1.0,
    "smooth_s": 0.5,
    "heartbeat_s": 300.0,
    "report_change": 0.002,
}
#: Every key an attachment of reference-position may carry.
KEYS = frozenset({"position_set", "severity", *DEFAULTS})
METHOD = "reference_position_ncc"
#: Decimals a position keeps (a tenth of a pixel of a 4K frame), and a score.
POSITION_DECIMALS, SCORE_DECIMALS = 6, 4


def _fix(key: str) -> str:
    return f"set {key} = {DEFAULTS[key]!r} (the default), or remove it"


def _number(
    config: Mapping[str, Any], key: str, *, above_zero: bool = False, most: float = math.inf
) -> float:
    value = config.get(key, DEFAULTS[key])
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise TriggerConfigError(f"{key} is a number, not {value!r}", fix=_fix(key))
    if value < 0 or (above_zero and value == 0) or value > most:
        bound = "above 0" if above_zero else "0 or more"
        if most < math.inf:
            bound += f" and at most {most:g}"
        raise TriggerConfigError(f"{key} is {bound}, got {value!r}", fix=_fix(key))
    return float(value)


def _path(config: Mapping[str, Any]) -> Path:
    value = config.get("position_set")
    if not isinstance(value, str) or not value.strip():
        raise TriggerConfigError(
            "reference-position needs position_set, the absolute path of a position set directory",
            fix='add position_set = "/absolute/path/to/the/set" to the attachment',
        )
    path = Path(value)
    if not path.is_absolute():
        raise TriggerConfigError(
            f"position_set {value!r} is not an absolute path: the capture process does not run "
            "in the directory the connector file was written from",
            fix=f"give position_set as an absolute path, such as {str(Path.cwd() / value)!r}",
        )
    return path


def _row(st: _ItemState) -> dict[str, Any]:
    """An item's reading as status shows it."""
    return {
        "state": st.state,
        "since": st.since,
        "position": None if st.position is None else list(st.position),
        "score": None if st.score is None else round(st.score, SCORE_DECIMALS),
        "reference": st.reference,
        "reasons": list(st.reasons),
        "last_read": st.last_read,
    }


def _ncc(np: Any, img: Any, unit: Any) -> Any:
    """The normalized correlation of ``unit`` (zero mean, unit length) with every place it fits
    in ``img``: an array of (rows - h + 1, cols - w + 1)."""
    th, tw = unit.shape
    spectrum = np.fft.rfft2(img) * np.fft.rfft2(unit[::-1, ::-1], s=img.shape)
    num = np.fft.irfft2(spectrum, s=img.shape)[th - 1 :, tw - 1 :]
    c1 = np.pad(img, ((1, 0), (1, 0))).cumsum(0).cumsum(1)
    c2 = np.pad(img * img, ((1, 0), (1, 0))).cumsum(0).cumsum(1)

    def window(c: Any) -> Any:
        return c[th:, tw:] - c[:-th, tw:] - c[th:, :-tw] + c[:-th, :-tw]

    n = th * tw
    sums = window(c1)
    energy = np.maximum(window(c2) - sums * sums / n, 1e-9)
    return np.clip(num / np.sqrt(energy), -1.0, 1.0)


def _peak(score: Any, k: int, along: int) -> float:
    """A fraction of a pixel either way of ``k`` along axis ``along``, from a parabola through
    the score and its two neighbours; 0 at the edge or on a flat top."""
    if not 0 < k < score.shape[0] - 1:
        return 0.0
    left, mid, right = float(score[k - 1]), float(score[k]), float(score[k + 1])
    curve = left - 2.0 * mid + right
    return (left - right) / (2.0 * curve) if curve < 0 else 0.0


@dataclass
class _ItemState:
    """What one item has averaged, read and written."""

    item: Item
    smooth: Any = None
    smooth_t: float | None = None
    state: str = "unknown"
    reasons: tuple[str, ...] = ("unread",)
    since: str | None = None
    position: tuple[float, float] | None = None
    found: tuple[float, float, float, float] | None = None
    score: float | None = None
    reference: str | None = None
    last_read: dict[str, Any] | None = None
    written: tuple[float, float] | None = None
    episode: str | None = None
    last_event_t: float | None = None
    #: What status shows: one whole reading, replaced at once when a sample is done, so a status
    #: taken from another thread mid-read never shows a reading half made.
    published: dict[str, Any] | None = None


class ReferencePositionTrigger(BaseTrigger):
    """Where each item of a set sits in its search box."""

    name = "reference-position"
    version = "0.1.0"
    description = (
        "Where a set's reference picture sits in a search box, in fractions of the frame, or "
        "unknown with the reason: a heuristic that averages the box over time, correlates each "
        "picture with every place it fits and refines the best to a fraction of a pixel. The "
        "items, boxes, pictures and least match are the consumer's; a position means nothing "
        "to it, and its scores are correlations, not a confidence."
    )

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        super().__init__(config)
        unknown = sorted(set(self.config) - KEYS)
        if unknown:
            raise TriggerConfigError(
                f"reference-position has no setting {', '.join(unknown)} (its settings: "
                f"{', '.join(sorted(KEYS))})",
                fix=f"remove or correct {', '.join(unknown)}",
            )
        path = _path(self.config)
        self.sample_s = _number(self.config, "sample_s")
        self.smooth_s = _number(self.config, "smooth_s")
        self.heartbeat_s = _number(self.config, "heartbeat_s", above_zero=True)
        self.report_change = _number(self.config, "report_change", above_zero=True, most=1.0)
        self.np = require_numpy()
        self.position_set: PositionSet = load_position_set(path)
        self._units = {
            it.name: [self._unit(p.array) for p in it.references] for it in self.position_set.items
        }
        self._reset()

    def _unit(self, values: Any) -> Any:
        centred = values.astype(self.np.float64) - float(values.mean(dtype=self.np.float64))
        return centred / float(self.np.linalg.norm(centred))

    def _reset(self) -> None:
        self._frames = 0
        self._matched = 0
        self._last_t: float | None = None
        self._session: str | None = None
        self._factor: int | None = None
        self._items = {it.name: _ItemState(it) for it in self.position_set.items}
        self._proof: Proof | None = None

    def start(self) -> None:
        self._reset()

    # ---- one frame -------------------------------------------------------------------

    def _factor_of(self, frame: Frame) -> int:
        width, height = self.position_set.working_size
        rows, cols = int(frame.array.shape[0]), int(frame.array.shape[1])
        k = rows // height
        if k < 1 or rows != k * height or cols != k * width:
            name = self.position_set.name
            raise TriggerConfigError(
                f"a {cols}x{rows} frame is not a whole multiple of position set {name}'s working "
                f"size {width}x{height}, so its pictures cannot be compared with it",
                fix=f"rebuild {name} at a working size that divides {cols}x{rows} by a whole number",
            )
        return k

    def _box_luma(self, frame: Frame, item: Item, k: int) -> Any:
        width, height = self.position_set.working_size
        rows, cols = box_pixels(item.bounds, width, height)
        crop = frame.array[rows.start * k : rows.stop * k, cols.start * k : cols.stop * k]
        return block_luma(crop, k).astype(self.np.float64)

    def observe(self, frame: Frame) -> Iterable[TriggerEvent]:
        self._frames += 1
        t = datetime.fromisoformat(frame.ts).timestamp()
        new_session = frame.session_id != self._session
        back = self._last_t is not None and t < self._last_t
        k = self._factor_of(frame)
        self._factor = k
        for st in self._items.values():
            luma = self._box_luma(frame, st.item, k)
            restart = new_session or back or st.smooth is None or st.smooth_t is None
            if restart or self.smooth_s == 0 or t <= st.smooth_t:
                st.smooth = luma
            else:
                alpha = 1.0 - math.exp(-(t - st.smooth_t) / self.smooth_s)
                st.smooth = st.smooth + alpha * (luma - st.smooth)
            st.smooth_t = t
        if (
            not new_session
            and not back
            and self._last_t is not None
            and t - self._last_t < self.sample_s
        ):
            return []
        self._session, self._last_t = frame.session_id, t
        self._matched += 1
        self._proof = None
        events: list[TriggerEvent] = []
        for st in self._items.values():
            events += self._step(frame, t, st)
        return events

    def _read(self, st: _ItemState) -> tuple[Any, Any, Any, Any, tuple[str, ...]]:
        """One reading of ``st``'s averaged box: ``(position, found, score, reference, reasons)``.
        It leaves ``st`` as it was; ``_step`` takes the reading as a whole."""
        np = self.np
        item = st.item
        img = st.smooth
        if float(img.std()) < FLAT_STD:
            return None, None, None, None, ("flat",)
        best = (-2.0, 0, 0, 0)
        maps = []
        for i, unit in enumerate(self._units[item.name]):
            score = _ncc(np, img, unit)
            maps.append(score)
            r, c = np.unravel_index(int(np.argmax(score)), score.shape)
            if score[r, c] > best[0]:
                best = (float(score[r, c]), i, int(r), int(c))
        value, i, r, c = best
        score = maps[i]
        if value < item.min_match:
            edge = any(self._half_at_edge(img, p.array, item.min_match) for p in item.references)
            return None, None, value, None, (("unmatched", "edge") if edge else ("unmatched",))
        picture = item.references[i].array
        if item.min_contrast > 0:
            ph, pw = picture.shape
            shown = float(img[r : r + ph, c : c + pw].std())
            if shown < item.min_contrast * float(picture.std()):
                return None, None, value, None, ("faint",)
        y = r + _peak(score[:, c], r, 0)
        x = c + _peak(score[r, :], c, 0)
        width, height = self.position_set.working_size
        rows, cols = box_pixels(item.bounds, width, height)
        ph, pw = item.references[i].array.shape
        top, left = rows.start + y, cols.start + x
        cx, cy = (left + pw / 2) / width, (top + ph / 2) / height
        if item.track is not None:
            if item.track.distance(cx, cy, width, height) > item.track.within * width:
                return None, None, value, None, ("off-track",)
        position = (round(cx, POSITION_DECIMALS), round(cy, POSITION_DECIMALS))
        found = (left / width, top / height, (left + pw) / width, (top + ph) / height)
        return position, found, value, item.references[i].file, ()

    def _half_at_edge(self, img: Any, picture: Any, least: float) -> bool:
        """Does half of ``picture`` match at an edge of the box: is the thing there, partly out?
        Its lower half against the top rows, its upper half against the bottom rows, and the
        same with its right and left halves against the left and right columns."""
        np = self.np
        ph, pw = picture.shape
        halves = (
            (picture[ph - ph // 2 :, :], lambda m: m[0, :]),
            (picture[: ph // 2, :], lambda m: m[-1, :]),
            (picture[:, pw - pw // 2 :], lambda m: m[:, 0]),
            (picture[:, : pw // 2], lambda m: m[:, -1]),
        )
        for half, at_edge in halves:
            if min(half.shape) < 2 or float(half.std()) < FLAT_STD:
                continue
            if float(at_edge(_ncc(np, img, self._unit(half))).max()) >= least:
                return True
        return False

    def _step(self, frame: Frame, t: float, st: _ItemState) -> list[TriggerEvent]:
        was = st.state
        st.position, st.found, st.score, st.reference, st.reasons = self._read(st)
        events: list[TriggerEvent] = []
        if st.position is not None:
            st.state = "read"
            st.last_read = {
                "position": list(st.position),
                "score": round(st.score, SCORE_DECIMALS),
                "reference": st.reference,
                "at": frame.ts,
            }
            if was != "read":
                st.since = frame.ts
            if st.episode is not None:
                events.append(self._event(frame, st, "ended", st.episode))
                st.episode = None
            if st.written is None:
                events.append(self._moment(frame, st, "read"))
            else:
                moved = math.dist(st.position, st.written)
                if moved >= self.report_change:
                    events.append(
                        self._moment(frame, st, "moved", moved_by=round(moved, POSITION_DECIMALS))
                    )
            if any(e.kind == "occurred" for e in events):
                st.written = st.position
        else:
            st.state = "unknown"
            if was != "unknown" or st.since is None:
                st.since = frame.ts
            if st.episode is None:
                st.episode = uuid.uuid4().hex
                events.append(self._event(frame, st, "started", st.episode))
        if events:
            st.last_event_t = t
        elif st.last_event_t is None or t - st.last_event_t >= self.heartbeat_s:
            events.append(self._moment(frame, st, "heartbeat"))
            st.last_event_t = t
        st.published = _row(st)
        return events

    def _moment(self, frame: Frame, st: _ItemState, change: str, **extra: Any) -> TriggerEvent:
        return self._event(frame, st, "occurred", uuid.uuid4().hex, change=change, **extra)

    def _event(
        self, frame: Frame, st: _ItemState, kind: str, episode: str, **extra: Any
    ) -> TriggerEvent:
        detail = {
            "item": st.item.name,
            **extra,
            "state": st.state,
            "position": None if st.position is None else list(st.position),
            "score": None if st.score is None else round(st.score, SCORE_DECIMALS),
            "reference": st.reference,
            "reasons": list(st.reasons),
            "last_read": st.last_read if st.position is None else None,
            "method": METHOD,
            "heuristic": True,
            "position_set": self.position_set.name,
            "position_set_version": self.position_set.version,
        }
        return self.event(
            frame,
            kind,
            episode,
            score=None if st.position is None else round(st.score, SCORE_DECIMALS),
            detail=detail,
        )

    # ---- what it says about itself ------------------------------------------------------

    def proof(self) -> Proof | None:
        """The boxes searched and where each item matched (VID-041)."""
        if self._matched == 0:
            return None
        if self._proof is None:
            marks: list[Any] = []
            lines = []
            for st in self._items.values():
                marks.append(Box(tuple(st.item.bounds), "watched", st.item.name))
                if st.found is not None:
                    marks.append(Box(st.found, "found", f"{st.item.name} {st.score:.2f}"))
                    lines.append(f"{st.item.name}: at {st.position[0]:.4f}, {st.position[1]:.4f}")
                else:
                    said = f"{st.item.name}: unknown ({', '.join(st.reasons)})"
                    marks.append(Box(tuple(st.item.bounds), "missed", said))
                    lines.append(said)
            self._proof = Proof(marks=tuple(marks), lines=tuple(lines))
        return self._proof

    def health(self) -> dict[str, Any]:
        """The set, the counters, the working size, and each item's reading (spec-video
        §Design, ``reference-position``, ``health()``)."""
        ps = self.position_set
        items = {
            name: dict(st.published if st.published is not None else _row(st))
            for name, st in self._items.items()
        }
        return {
            "position_set": {"name": ps.name, "version": ps.version, "path": str(ps.path)},
            "heuristic": True,
            "frames": self._frames,
            "matched": self._matched,
            "analysis": None
            if self._factor is None
            else {"working_size": list(ps.working_size), "factor": self._factor},
            "items": items,
        }

    def stop(self) -> None:
        return None


def build(config: Mapping[str, Any]) -> ReferencePositionTrigger:
    return ReferencePositionTrigger(config)


__all__ = ["DEFAULTS", "KEYS", "METHOD", "ReferencePositionTrigger", "build"]
