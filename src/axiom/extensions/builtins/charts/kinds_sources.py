# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Where a chart-kinds group reads its readings: gold, in one of three forms.

Every form is gold. None reads silver, and none can be pointed at it: an export
and a snapshot are copies of ``gold.signals`` rows, and a node is read through
its data door, which holds every verb to gold.

- :class:`ExportSource`: a **gold export**, a directory of windows. Each window
  is a ``window.json`` manifest beside Parquet files of gold rows (columns
  ``channel, ts, value, unit, quality``). The manifest names the window's
  ``source`` (the site), its ``start`` and ``end``, and for each file the
  ``feed`` it holds. Full rate, with every reading's quality verdict. A window
  is whatever stretch was exported (often one UTC day), never a site's day: a
  read takes every window its stretch overlaps, as one record with no reading
  twice, and :meth:`ExportSource.coverage` says which stretches the export
  holds, so a caller can tell "the export stops here" from "nothing was read".
- :class:`SnapshotSource`: a **bucketed gold snapshot**, one JSON document
  ``{site, channels: [{feed, channel, unit, source_class}], series: {"feed|channel":
  [[epoch_ms, value], ...]}}``. Coarse (minutes), many days, no verdicts: a chart
  drawn from it says the snapshot carries none.
- :class:`KitSource`: a **data kit's snapshots** (``data kit-pull``), the bounded
  windows of gold a contributor pulled through a node's door; no verdicts.
- :class:`SampleSource` is the one form that is not gold: generated values, the same for the
  same seed, so a node with no data at all can show every kind. It reads no store, and every
  chart drawn from it says SAMPLE.
- :class:`DoorSource`: a node's gold through its data door
  (:class:`~axiom.extensions.builtins.scidisplay.node_figure_source.NodeFigureSource`),
  for a deployment that serves its own gold.

A reading is ``(t, value, quality)``: ``t`` in epoch seconds, ``value`` None when
a verdict withheld it, ``quality`` one of the platform's verdicts or None when
the form carries none. Bucketing keeps the worst verdict and never averages a
withheld reading in.
"""

from __future__ import annotations

import bisect
import json
import math
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

Reading = tuple[float, float | None, str | None]

#: A verdict that withholds a reading from a mean.
WITHHELD = frozenset({"bad"})
#: Names of the time column: a manifest that lists one among its channels does not make it one.
TIME_COLUMNS = frozenset({"ts", "time", "timestamp"})
#: Two export windows this close are one stretch: a window's manifest names its first and last
#: reading, so consecutive windows are a sample or two apart, never exactly touching.
SEAM_S = 120.0


class SourceError(RuntimeError):
    """The source cannot answer this read, and why (said to the reader, not raised past them)."""


def split_ref(ref: str) -> tuple[str, str]:
    """``feed:channel`` (or ``feed|channel``) as its two halves."""
    for sep in ("|", ":"):
        if sep in ref:
            feed, _, channel = ref.partition(sep)
            return feed.strip(), channel.strip()
    raise SourceError(f"{ref!r} names no feed: write it as feed:channel")


def _epoch(value: Any) -> float:
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).timestamp()
    if isinstance(value, int | float):
        return float(value)
    return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()


def _iso_utc(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds")


def bucket(readings: Sequence[Reading], start: float, end: float, step: int) -> list[Reading]:
    """Readings in ``[start, end)`` as one point per ``step`` seconds that had any.

    A bucket's value is the mean of the readings no verdict withheld; with none
    left it is None and the bucket is ``bad`` (held). A bucket that dropped some
    withheld readings and kept others is ``suspect``: drawn, and marked.
    """
    out: list[Reading] = []
    if step <= 0:
        return [r for r in readings if start <= r[0] < end]
    current: int | None = None
    total, kept, dropped, worst = 0.0, 0, 0, None
    seen: set[str] = set()

    def flush() -> None:
        if current is None:
            return
        t = start + current * step
        if kept:
            q = "suspect" if dropped else (worst if worst not in (None, "good") else ("good" if seen else None))
            out.append((t, total / kept, q))
        else:
            out.append((t, None, "bad" if dropped else (worst or None)))

    for t, v, q in readings:
        if t < start or t >= end:
            continue
        k = int((t - start) // step)
        if k != current:
            flush()
            current, total, kept, dropped, worst = k, 0.0, 0, 0, None
            seen = set()
        if q:
            seen.add(q)
        if q in WITHHELD or v is None or (isinstance(v, float) and math.isnan(v)):
            dropped += 1
            continue
        if q in ("stale", "suspect", "saturated") and worst in (None, "good"):
            worst = q
        total += float(v)
        kept += 1
    flush()
    return out


def bucket_extreme(readings: Sequence[Reading], start: float, end: float, step: int,
                   fn: str) -> tuple[list[Reading], int]:
    """Readings in ``[start, end)`` as each ``step``'s ``max`` or ``min``, and how many were withheld.

    An extremum is one reading, so a withheld one (a ``bad`` verdict) is never it: it is left
    out and counted. A bucket with nothing left is None and ``bad``, as :func:`bucket` says it.
    The quality is the worst verdict of the readings kept.
    """
    pick = max if fn == "max" else min
    out: list[Reading] = []
    left_out = 0
    groups: dict[int, list[Reading]] = {}
    width = step if step > 0 else 1
    for r in readings:
        t = r[0]
        if t < start or t >= end:
            continue
        groups.setdefault(int((t - start) // width), []).append(r)
    rank = ("good", "stale", "saturated", "suspect")
    for k in sorted(groups):
        kept = [r for r in groups[k] if r[2] not in WITHHELD and r[1] is not None
                and not (isinstance(r[1], float) and math.isnan(r[1]))]
        left_out += sum(1 for r in groups[k] if r[2] in WITHHELD)
        t = start + k * width if step > 0 else groups[k][0][0]
        if not kept:
            out.append((t, None, "bad"))
            continue
        worst = max((q for _, _, q in kept if q in rank), key=rank.index, default=None)
        out.append((t, float(pick(v for _, v, _ in kept)), worst))
    return out, left_out


class GoldSource(Protocol):
    """What a chart-kinds group reads from."""

    def read(self, feed: str, channel: str, start: datetime, end: datetime, step: int) -> list[Reading]: ...

    def unit(self, feed: str, channel: str) -> str: ...

    def lineage(self) -> str: ...

    def carries_quality(self) -> bool: ...

    def channels(self) -> list[dict[str, Any]]:
        """Every channel this source can serve, from what it already knows of itself (a
        manifest, a catalogue), never by reading rows: each ``{feed, channel, unit}`` with
        ``last_seen`` (an ISO instant, or None when the source does not say) and, when the
        source is kept by day, ``days``. A reader picks from these; one not listed is not read."""
        ...

    # Optional: ``reading_of(feed, channel, start, end, step)`` answers what a stored reading of a
    # channel is over a stretch, as what ``figure_facts.reading_facts`` takes of one channel: any of
    # ``interval_s`` (declared), ``derivation`` (the feed's label, or ``{label: readings}``),
    # ``times`` (the stored readings' instants) and ``bucket_s`` with ``per_bucket`` (how many
    # readings each stretch of that length holds). A source that cannot say has no such method.


# ---------------------------------------------------------------------------
# A gold export: windows of full-rate gold rows.
# ---------------------------------------------------------------------------


@dataclass
class _Window:
    site: str
    start: float
    end: float
    files: dict[str, Path]  # feed -> parquet
    units: dict[tuple[str, str], str]
    exported_at: str
    exported_from: str


@dataclass
class ExportSource:
    """A directory of gold export windows for one site (see the module doc)."""

    root: Path
    site: str
    _windows: list[_Window] | None = field(default=None, repr=False)
    _cache: dict[tuple[str, str, str], list[Reading]] = field(default_factory=dict, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def windows(self) -> list[_Window]:
        if self._windows is None:
            found: list[_Window] = []
            for manifest in sorted(Path(self.root).expanduser().glob("**/window.json")):
                try:
                    doc = json.loads(manifest.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                if str(doc.get("source") or "") != self.site:
                    continue
                files: dict[str, Path] = {}
                units: dict[tuple[str, str], str] = {}
                for name, entry in (doc.get("files") or {}).items():
                    feed = str((entry or {}).get("feed") or "")
                    path = manifest.parent / f"{name}.parquet"
                    if feed and path.exists():
                        files[feed] = path
                        for ch, unit in ((doc.get("channels") or {}).get(name) or {}).items():
                            if str(ch).lower() in TIME_COLUMNS:
                                continue  # a manifest that lists the time column: not a channel
                            units[(feed, ch)] = str(unit or "")
                if files:
                    found.append(_Window(self.site, _epoch(doc["start"]), _epoch(doc["end"]), files, units,
                                         str(doc.get("exported_at") or ""), str(doc.get("exported_from") or "")))
            self._windows = found
        return self._windows

    def days(self) -> list[date]:
        return sorted({datetime.fromtimestamp(w.start, UTC).date() for w in self.windows()})

    def channels(self) -> list[dict[str, Any]]:
        """What the windows' manifests say they hold: no row is read. ``last_seen`` is the end
        of the last window that holds the channel, ``days`` the (UTC) days its windows begin on."""
        found: dict[tuple[str, str], dict[str, Any]] = {}
        for w in sorted(self.windows(), key=lambda w: w.start):
            for (feed, channel), unit in w.units.items():
                row = found.setdefault((feed, channel), {"feed": feed, "channel": channel, "unit": "", "days": []})
                row["unit"] = unit or row["unit"]
                row["last_seen"] = _iso_utc(w.end)
                day = datetime.fromtimestamp(w.start, UTC).date().isoformat()
                if day not in row["days"]:
                    row["days"].append(day)
        return [found[k] for k in sorted(found)]

    def _raw(self, w: _Window, feed: str, channel: str) -> list[Reading]:
        key = (str(w.files.get(feed)), feed, channel)
        with self._lock:
            if key in self._cache:
                return self._cache[key]
        path = w.files.get(feed)
        if path is None or channel.lower() in TIME_COLUMNS:
            return []
        try:
            import pyarrow as pa
            import pyarrow.parquet as pq
        except ImportError as exc:  # pragma: no cover - the export form needs pyarrow
            raise SourceError("reading a gold export needs pyarrow (pip install pyarrow)") from exc
        table = pq.read_table(path, columns=["channel", "ts", "value", "quality"],
                              filters=[("channel", "=", channel)])
        col = table["ts"]
        unit = getattr(col.type, "unit", "us")
        per_s = {"s": 1.0, "ms": 1e3, "us": 1e6, "ns": 1e9}[unit]
        ts = [n / per_s for n in col.cast(pa.int64()).to_pylist()]
        rows = list(zip(ts, table["value"].to_pylist(), table["quality"].to_pylist(), strict=True))
        rows.sort(key=lambda r: r[0])
        with self._lock:
            if len(self._cache) > 64:
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = rows
        return rows

    def read(self, feed: str, channel: str, start: datetime, end: datetime, step: int) -> list[Reading]:
        """The readings in ``[start, end)`` from every window the stretch overlaps, as one record.

        A stretch is an instant range (a site's day is not a window: an export of UTC days
        holds a site's evening in the next folder). The windows' rows are joined before they
        are bucketed, so a bucket that straddles two windows is one point, and a reading two
        windows both hold is counted once.
        """
        a, b = start.timestamp(), end.timestamp()
        parts: list[list[Reading]] = []
        for w in sorted(self.windows(), key=lambda w: w.start):
            if w.end < a or w.start >= b:
                continue
            rows = self._raw(w, feed, channel)
            lo = bisect.bisect_left(rows, a, key=lambda r: r[0])
            hi = bisect.bisect_left(rows, b, key=lambda r: r[0])
            if hi > lo:
                parts.append(rows[lo:hi])
        if not parts:
            return []
        if len(parts) == 1:
            return bucket(parts[0], a, b, step)
        joined: list[Reading] = []
        last = float("-inf")
        for r in sorted((r for part in parts for r in part), key=lambda r: r[0]):
            if r[0] != last:  # one reading per instant: the first window that holds it
                joined.append(r)
                last = r[0]
        return bucket(joined, a, b, step)

    #: The most stored instants handed over to measure a cadence from: enough for a median gap.
    READING_SAMPLE = 2000

    def reading_of(self, feed: str, channel: str, start: datetime, end: datetime, step: int) -> dict[str, Any]:
        """The instants of the stored readings in the stretch (its first :data:`READING_SAMPLE`):
        an export's manifest declares no interval and no derivation, so the interval is measured."""
        return {"times": [t for t, _, _ in self.read(feed, channel, start, end, 0)[: self.READING_SAMPLE]]}

    def coverage(self) -> list[tuple[float, float]]:
        """The stretches the export holds, oldest first, as (start, end) in epoch seconds.

        Windows that meet (within :data:`SEAM_S`) are one stretch. Outside these the export
        has nothing to say: no reading there means "not exported", not "nothing happened".
        """
        out: list[tuple[float, float]] = []
        for w in sorted(self.windows(), key=lambda w: w.start):
            if out and w.start - out[-1][1] <= SEAM_S:
                out[-1] = (out[-1][0], max(out[-1][1], w.end))
            else:
                out.append((w.start, w.end))
        return out

    def unit(self, feed: str, channel: str) -> str:
        """The unit the windows state for a channel: the latest window that states one.

        Windows may disagree (an older export that stated none beside a newer one that
        does); a channel is one series in one unit whichever windows a stretch crosses.
        """
        for w in sorted(self.windows(), key=lambda w: w.start, reverse=True):
            if w.units.get((feed, channel)):
                return w.units[(feed, channel)]
        return ""

    def lineage(self) -> str:
        ws = self.windows()
        if not ws:
            return f"gold export at {self.root} (no windows for {self.site})"
        days = ", ".join(sorted({datetime.fromtimestamp(w.start, UTC).date().isoformat() for w in ws}))
        origin = ws[0].exported_from or "gold"
        return f"{origin}, exported windows {days}"

    def carries_quality(self) -> bool:
        return True


# ---------------------------------------------------------------------------
# A bucketed gold snapshot.
# ---------------------------------------------------------------------------


@dataclass
class SnapshotSource:
    """A bucketed snapshot of gold rows (see the module doc). No verdicts."""

    path: Path
    site: str
    _doc: dict[str, Any] | None = field(default=None, repr=False)

    def doc(self) -> dict[str, Any]:
        if self._doc is None:
            try:
                doc = json.loads(Path(self.path).expanduser().read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise SourceError(f"the gold snapshot at {self.path} cannot be read: {exc}") from exc
            if str(doc.get("site") or "") != self.site:
                raise SourceError(f"the gold snapshot at {self.path} is of {doc.get('site')!r}, not {self.site!r}")
            self._doc = doc
        return self._doc

    def read(self, feed: str, channel: str, start: datetime, end: datetime, step: int) -> list[Reading]:
        pts = (self.doc().get("series") or {}).get(f"{feed}|{channel}")
        if pts is None:
            return []
        a, b = start.timestamp(), end.timestamp()
        rows: list[Reading] = [(ms / 1000.0, None if v is None else float(v), None) for ms, v in pts]
        return bucket(rows, a, b, step)

    def unit(self, feed: str, channel: str) -> str:
        for c in self.doc().get("channels") or []:
            if c.get("feed") == feed and c.get("channel") == channel:
                return str(c.get("unit") or "")
        return ""

    def channels(self) -> list[dict[str, Any]]:
        out = []
        for c in self.doc().get("channels") or []:
            pts = (self.doc().get("series") or {}).get(f"{c.get('feed')}|{c.get('channel')}") or []
            out.append({"feed": str(c.get("feed") or ""), "channel": str(c.get("channel") or ""),
                        "unit": str(c.get("unit") or ""),
                        "last_seen": _iso_utc(pts[-1][0] / 1000.0) if pts else None})
        return sorted(out, key=lambda c: (c["feed"], c["channel"]))

    def lineage(self) -> str:
        windows = self.doc().get("windows") or []
        span = f"{windows[0][0]}..{windows[-1][1]}" if windows else "its recorded span"
        return f"gold.signals snapshot, bucketed, {span}"

    def carries_quality(self) -> bool:
        return False


@dataclass
class KitSource:
    """A data kit's snapshots (``data kit-pull``): gold rows a contributor pulled, one file per pull.

    ``path`` is the kit (its ``data/snapshots`` is read) or that folder itself. Only the
    site's own snapshots are read; a snapshot carries no verdicts.
    """

    path: Path
    site: str
    _series: dict[str, list[Reading]] | None = field(default=None, repr=False)
    _units: dict[str, str] = field(default_factory=dict, repr=False)

    def _folder(self) -> Path:
        p = Path(self.path).expanduser()
        return p / "data" / "snapshots" if (p / "data" / "snapshots").is_dir() else p

    def series(self) -> dict[str, list[Reading]]:
        if self._series is None:
            out: dict[str, list[Reading]] = {}
            files = sorted(self._folder().glob("*.json"))
            if not files:
                raise SourceError(f"no kit snapshots under {self._folder()}")
            for f in files:
                try:
                    doc = json.loads(f.read_text(encoding="utf-8"))
                except (OSError, ValueError) as exc:
                    raise SourceError(f"the kit snapshot {f} cannot be read: {exc}") from exc
                if str(doc.get("site") or "") != self.site:
                    continue
                for row in doc.get("rows") or []:
                    key = f"{row.get('feed') or ''}|{row.get('channel')}"
                    value = row.get("value")
                    out.setdefault(key, []).append((_epoch(row["ts"]), None if value is None else float(value), None))
                    if row.get("unit"):
                        self._units[key] = str(row["unit"])
            self._series = {k: sorted(v) for k, v in out.items()}
        return self._series

    def read(self, feed: str, channel: str, start: datetime, end: datetime, step: int) -> list[Reading]:
        return bucket(self.series().get(f"{feed}|{channel}") or [], start.timestamp(), end.timestamp(), step)

    def unit(self, feed: str, channel: str) -> str:
        self.series()
        return self._units.get(f"{feed}|{channel}", "")

    def channels(self) -> list[dict[str, Any]]:
        out = []
        for key, rows in sorted(self.series().items()):
            feed, _, channel = key.partition("|")
            out.append({"feed": feed, "channel": channel, "unit": self._units.get(key, ""),
                        "last_seen": _iso_utc(rows[-1][0]) if rows else None})
        return out

    def lineage(self) -> str:
        return f"gold.signals kit snapshot ({self.site}, pulled through the node's door)"

    def carries_quality(self) -> bool:
        return False


# ---------------------------------------------------------------------------
# A node's gold through its data door.
# ---------------------------------------------------------------------------


#: How long what a stored reading of a channel is is kept: a feed's cadence seldom changes.
READING_TTL_S = 3600.0
_reading_lock = threading.Lock()
_readings: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}


@dataclass
class DoorSource:
    """A node's ``gold.signals`` through its data door."""

    figure_source: Any  # NodeFigureSource
    site: str

    def read(self, feed: str, channel: str, start: datetime, end: datetime, step: int,
             fn: str = "mean") -> list[Reading]:
        """Each bucket's ``fn`` (``mean``, or ``max``/``min``, which the door reads over the
        readings not marked ``bad``)."""
        from axiom.extensions.builtins.scidisplay.node_figure_source import Channel

        chan = Channel(site=self.site, feed=feed, channel=channel, unit="", rows=0, first=None, last=None)
        graded: dict[tuple[str, str], dict[datetime, str | None]] = {}
        got = self.figure_source.read(self.site, [chan], start, end, max(1, step), fn=fn, quality=graded)
        q = graded.get((feed, channel), {})
        return [(t.timestamp(), v, q.get(t)) for t, v in got.get((feed, channel), [])]

    def reading_of(self, feed: str, channel: str, start: datetime, end: datetime, step: int) -> dict[str, Any]:
        """How many readings gold holds in each ``step`` of the stretch, and the derivation label
        they carry: one counted read through the door (``NodeFigureSource.counted``), kept for
        :data:`READING_TTL_S`. Gold is read as every chart read is: the node's key, the site's filter.
        """
        from axiom.extensions.builtins.scidisplay.node_figure_source import Channel

        counted = getattr(self.figure_source, "counted", None)
        if not callable(counted):
            return {}
        key = (self.site, feed, channel)
        now = time.monotonic()
        with _reading_lock:
            held = _readings.get(key)
        if held and now - held[0] < READING_TTL_S:
            return dict(held[1])
        chan = Channel(site=self.site, feed=feed, channel=channel, unit="", rows=0, first=None, last=None)
        out = dict(counted(self.site, chan, start, end, max(1, int(step))))
        with _reading_lock:
            if len(_readings) > 512:
                _readings.clear()
            _readings[key] = (now, out)
        return dict(out)

    def unit(self, feed: str, channel: str) -> str:
        for c in self.figure_source.readable(self.site):
            if c.feed == feed and c.channel == channel:
                return c.unit
        return ""

    def channels(self) -> list[dict[str, Any]]:
        # The door's own list of what this node may read of the site: its catalogue, not its rows.
        return [{"feed": c.feed, "channel": c.channel, "unit": c.unit,
                 "last_seen": c.last.astimezone(UTC).isoformat(timespec="seconds") if c.last else None}
                for c in self.figure_source.readable(self.site)]

    def lineage(self) -> str:
        return f"gold.signals on the node, through its data door ({self.site})"

    def carries_quality(self) -> bool:
        return True


# ---------------------------------------------------------------------------
# Sample data: generated, deterministic, shipped with the platform. Never gold.
# ---------------------------------------------------------------------------

#: Every channel the sample source answers, with its unit. Domain-free on purpose: a level,
#: two temperatures, two positions, a flow and a pressure, plus a modelled level and its sigma.
SAMPLE_CHANNELS: dict[str, str] = {
    "level": "%", "level_model": "%", "level_sigma": "%",
    "temp_a": "°C", "temp_b": "°C", "position_a": "cm", "position_b": "cm",
    "flow": "L/min", "pressure": "kPa",
}
#: The raw cadence of generated readings, in seconds.
SAMPLE_STEP = 30


def _wobble(seed: int, key: str, t: float, period: float) -> float:
    """A smooth, deterministic wobble in [-1, 1]: two sines with phases taken from the seed."""
    import zlib

    ph = (zlib.crc32(f"{seed}:{key}".encode()) % 6283) / 1000.0
    return 0.65 * math.sin(2 * math.pi * t / period + ph) + 0.35 * math.sin(2 * math.pi * t / (period / 3.7) + 2 * ph)


@dataclass
class SampleSource:
    """Generated readings for every :data:`SAMPLE_CHANNELS` channel: the same values for the same seed.

    A day has a shape a reader recognises: off overnight, a ramp up in the morning, a hold with a
    dip at midday, a ramp down in the evening; Sundays stay off, and the hold level
    varies by day, so a week, a heatmap and a distribution have something to show. ``temp_a``
    carries a withheld span (10:00 to 10:10, verdict ``bad``) and ``temp_b`` a stale one (14:00 to
    14:20), so the quality hatch is exercised; every channel has no readings on Fridays from 10:00
    to 14:00, so a heatmap shows "no data" apart from zero. Nothing here reads a store: it is not gold, and
    every chart drawn from it says SAMPLE.
    """

    seed: str = "1"

    @property
    def _n(self) -> int:
        import zlib

        return zlib.crc32(self.seed.encode())

    def _level(self, t: float) -> float:
        day = int(t // 86400)
        if day % 7 == 3:  # Sundays (1970-01-01 was a Thursday)
            return 0.0
        h = (t % 86400) / 3600.0
        hold = 72.0 + 24.0 * ((day * 37 + self._n) % 11) / 10.0
        if h < 7 or h >= 18:
            return 0.0
        if h < 9:
            v = hold * (h - 7) / 2
        elif h >= 17:
            v = hold * (18 - h)
        else:
            v = hold - (14.0 if 12.5 <= h < 13.25 else 0.0)
        return max(0.0, v + 0.8 * _wobble(self._n, "level", t, 1800.0) if v > 0 else 0.0)

    def _value(self, channel: str, t: float) -> float:
        lv = self._level(t)
        w = _wobble(self._n, channel, t, 2400.0)
        if channel == "level":
            return round(lv, 3)
        if channel == "level_model":
            return round(self._level(t - 240) * 0.985 + 0.6, 3)
        if channel == "level_sigma":
            return 1.5 + 0.5 * abs(w)
        if channel == "temp_a":
            return round(21.0 + 0.62 * self._level(t - 600) + 0.6 * w, 3)
        if channel == "temp_b":
            return round(20.0 + 0.48 * self._level(t - 1500) + 0.5 * w, 3)
        if channel in ("position_a", "position_b"):
            h = (t % 86400) / 3600.0
            if lv <= 0:
                return 0.0
            steps = 12.0 if channel == "position_a" else 9.0
            return round(min(38.0, steps * math.floor(min(h - 7, 3.0) * 1.5)) + (2.0 if 13 <= h < 15 else 0.0), 1)
        if channel == "flow":
            return round(0.0 if lv <= 0 else 180.0 + 1.1 * lv + 6.0 * w, 2)
        if channel == "pressure":
            return round(101.3 + (0.0 if lv <= 0 else 0.35 * lv) + 0.4 * w, 3)
        raise SourceError(f"the sample source has no channel {channel!r}; it has {', '.join(SAMPLE_CHANNELS)}")

    def _quality(self, channel: str, t: float) -> str:
        s = t % 86400
        if int(t // 86400) % 7 == 1 and 10 * 3600 <= s < 14 * 3600:
            return "bad"  # Fridays 10:00 to 14:00: a weekly window with no readings, for "no data" to show
        if channel == "temp_a" and 10 * 3600 <= s < 10 * 3600 + 600:
            return "bad"
        if channel == "temp_b" and 14 * 3600 <= s < 14 * 3600 + 1200:
            return "stale"
        return "good"

    def read(self, feed: str, channel: str, start: datetime, end: datetime, step: int) -> list[Reading]:
        if channel not in SAMPLE_CHANNELS:
            raise SourceError(f"the sample source has no channel {channel!r}; it has {', '.join(SAMPLE_CHANNELS)}")
        a, b = start.timestamp(), end.timestamp()
        raw_step = SAMPLE_STEP if step < 600 else step
        t = a - (a % raw_step)
        raw: list[Reading] = []
        while t < b:
            q = self._quality(channel, t)
            raw.append((t, None if q == "bad" else self._value(channel, t), q))
            t += raw_step
        return bucket(raw, a, b, step)

    def unit(self, feed: str, channel: str) -> str:
        return SAMPLE_CHANNELS.get(channel, "")

    def channels(self) -> list[dict[str, Any]]:
        return [{"feed": "sample", "channel": c, "unit": u, "last_seen": None} for c, u in SAMPLE_CHANNELS.items()]

    def lineage(self) -> str:
        return f"SAMPLE: generated values (seed {self.seed}) shipped with the platform; not gold"

    def carries_quality(self) -> bool:
        return True


def open_source(spec: Mapping[str, Any], site: str, *, base: Path | None = None) -> GoldSource:
    """A source from its configuration: ``{export = dir}``, ``{snapshot = file}``, ``{kit = dir}`` or ``{door = url, key_ref}``."""

    def _path(raw: Any) -> Path:
        p = Path(str(raw)).expanduser()
        return p if p.is_absolute() or base is None else (base / p)

    if spec.get("sample"):
        return SampleSource(str(spec["sample"]))
    if spec.get("export"):
        return ExportSource(_path(spec["export"]), site)
    if spec.get("snapshot"):
        return SnapshotSource(_path(spec["snapshot"]), site)
    if spec.get("kit"):
        return KitSource(_path(spec["kit"]), site)
    if spec.get("door"):
        from axiom.extensions.builtins.scidisplay.node_figure_source import (
            DataDoor,
            NodeFigureSource,
            key_from_vault,
        )

        ref = str(spec.get("key_ref") or "")
        if not ref:
            raise SourceError("a door source names the vault reference of its key (key_ref)")

        def _key() -> str:
            # Asked at the first read, never when the source is only named: registering a group
            # needs no secret store. A store that cannot answer is said as a source that cannot be
            # read, with the store's own words for what it lacks.
            try:
                return key_from_vault(ref)
            except Exception as exc:  # noqa: BLE001 - every store fails in its own way
                raise SourceError(f"the data door's key ({ref}) cannot be read from the secret store: {exc}. "
                                  "Give this process the secret store's credential and ask again") from exc

        door = DataDoor(node_url=str(spec["door"]), key=_key)
        return DoorSource(NodeFigureSource(door), site)
    raise SourceError("a source is one of export (a directory), snapshot (a file), kit (a data kit), door (a node URL) "
                      "or sample (a seed: generated values, labelled SAMPLE)")


def day_bounds(day: date) -> tuple[datetime, datetime]:
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return start, start + timedelta(days=1)


__all__ = [
    "DoorSource",
    "ExportSource",
    "GoldSource",
    "KitSource",
    "Reading",
    "SAMPLE_CHANNELS",
    "SampleSource",
    "SnapshotSource",
    "SourceError",
    "bucket",
    "day_bounds",
    "open_source",
    "split_ref",
]
