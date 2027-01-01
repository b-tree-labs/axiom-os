# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Prepared and Raw: two views of the readings a chart draws, and what was done to get there.

ADR-20261207-1924, amendment of 2026-12-09 (A3, A4, A6).

**Raw** is every reading as its source answered it. **Prepared**, the default, leaves out a
reading whose verdict is ``bad``: its own, or one conferred by an event that covers it, when the
event's family declares that its kind confers ``bad`` (``[timeline_events.families.confers]``).
What is left out leaves a gap. Nothing is put in its place, and no stored reading is touched: the
event's verdict is joined when the readings are read.

**The explanation** (:class:`Account`) is assembled for the stretch a chart drew, from what was
read and nothing else: the source, the bucket, each event that conferred a verdict, and what
Prepared left out, as counts and spans. A fact this module was not given is written
:data:`NOT_RECORDED`, never guessed.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

#: The two views, the default first.
VIEWS = ("prepared", "raw")
DEFAULT = VIEWS[0]
#: What is written for a fact that is not stored.
NOT_RECORDED = "not recorded"
#: Why a reading was left out because of its own verdict.
OWN = "marked bad"

Reading = tuple[float, float | None, str | None]


class ViewError(ValueError):
    """A view that is not one of :data:`VIEWS`."""


def view_of(raw: Any, default: str = DEFAULT) -> str:
    """``raw`` as a view; absent is the default. Anything else is refused by name."""
    if raw in (None, ""):
        return default
    said = str(raw).strip().lower()
    if said not in VIEWS:
        raise ViewError(f"data: one of {', '.join(VIEWS)}; not {raw!r}")
    return said


@dataclass(frozen=True)
class Window:
    """A stretch an event covers, with the verdict its kind confers on the readings inside it."""

    family: str
    kind: str
    label: str
    verdict: str
    start: float
    #: None is an event still open: it covers everything after its start.
    end: float | None = None

    def covers(self, t: float) -> bool:
        return self.start <= t and (self.end is None or t < self.end)


def _ts(value: Any) -> float | None:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        return value.timestamp()
    return datetime.fromisoformat(str(value)).timestamp()


def windows_of(answer: Mapping[str, Any], confers: Mapping[str, Mapping[str, str]]) -> list[Window]:
    """The events of a ``charts.events`` answer whose kind confers a verdict, as windows.

    ``confers`` is, per family id, that family's ``kind -> verdict``. An event with no end that
    is not open is an instant: it covers no stretch and confers nothing.
    """
    out: list[Window] = []
    for item in answer.get("items") or []:
        verdict = (confers.get(str(item.get("family"))) or {}).get(str(item.get("kind")))
        start, end = _ts(item.get("start")), _ts(item.get("end"))
        if not verdict or start is None or (end is None and not item.get("open")):
            continue
        out.append(Window(family=str(item["family"]), kind=str(item["kind"]),
                          label=str(item.get("label") or item["kind"]), verdict=verdict, start=start, end=end))
    return sorted(out, key=lambda w: (w.start, w.family, w.kind))


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="seconds")


def _spans(times: Sequence[float], step: float) -> list[list[str]]:
    """Runs of bucket starts no further apart than one bucket, each as ``[first, end of last]``."""
    runs: list[list[float]] = []
    for t in times:
        if runs and t - runs[-1][1] <= step * 1.5:
            runs[-1][1] = t
        else:
            runs.append([t, t])
    return [[_iso(a), _iso(b + step)] for a, b in runs]


@dataclass
class Account:
    """What a chart's readings went through, for the stretch it drew: the explanation's facts."""

    view: str = DEFAULT
    source: str = NOT_RECORDED
    bucket_seconds: int | None = None
    windows: list[Window] = field(default_factory=list)
    #: (series, why, bucket starts) for what Prepared leaves out, in both views.
    _left: list[tuple[str, str, list[float]]] = field(default_factory=list)
    #: Series read, and how many readings each had.
    _read: dict[str, int] = field(default_factory=dict)
    unread: list[str] = field(default_factory=list)

    def take(self, name: str, readings: Sequence[Reading], *,
             every: Mapping[float, float] | None = None) -> list[Reading]:
        """``readings`` as this view draws them, recording what Prepared leaves out of them.

        A source that buckets withholds a reading marked ``bad`` itself: the point arrives with
        no value and the verdict. It is counted as left out all the same, and Raw draws it from
        ``every`` (per point, the mean of every reading in it, whatever its verdict) when the
        source can hand those back; when it cannot (it answers means only, or it stores no value
        beside a ``bad`` verdict), that is said in :attr:`unread`.
        """
        by: dict[str, list[float]] = {}
        out: list[Reading] = []
        undrawn = 0
        for t, v, q in readings:
            why = None
            if v is None and q == "bad":
                why = OWN
                v = (every or {}).get(t)
                undrawn += v is None
            elif v is not None:
                if q == "bad":
                    why = OWN
                else:
                    w = next((w for w in self.windows if w.verdict == "bad" and w.covers(t)), None)
                    why = f"inside {w.label}" if w else None
            if why:
                by.setdefault(why, []).append(t)
            out.append((t, None, q) if why and self.view == "prepared" else (t, v, q))
        self._read[name] = self._read.get(name, 0) + sum(1 for _, v, q in readings if v is not None or q == "bad")
        self._left.extend((name, why, times) for why, times in by.items())
        if undrawn and self.view == "raw":
            points = "point" if undrawn == 1 else "points"
            self.unread.append(f"{name}: {undrawn} {points} marked bad have no value in this source, "
                               "so Raw cannot draw them")
        return out

    def left_out(self) -> int:
        return sum(len(times) for _, _, times in self._left)

    def sentence(self) -> str | None:
        """One line for the chart itself; None when nothing is, or would be, left out."""
        n = self.left_out()
        if not n:
            return None
        why: dict[str, int] = {}
        for _, reason, times in self._left:
            why[reason] = why.get(reason, 0) + len(times)
        parts = ", ".join(f"{count} {reason}" for reason, count in why.items())
        points = "point" if n == 1 else "points"
        if self.view == "prepared":
            return f"Prepared: {n} {points} left out ({parts}); nothing put in their place"
        return f"Raw: every point drawn; Prepared would leave out {n} ({parts})"

    def as_mapping(self) -> dict[str, Any]:
        step = float(self.bucket_seconds or 0)
        return {
            "view": self.view,
            "source": self.source,
            "time_base": NOT_RECORDED,
            "reduction": ({"bucket_seconds": self.bucket_seconds, "kept": NOT_RECORDED}
                          if self.bucket_seconds else NOT_RECORDED),
            "flag_rules": NOT_RECORDED,
            "conform_version": NOT_RECORDED,
            "events": [{"family": w.family, "kind": w.kind, "label": w.label, "verdict": w.verdict,
                        "from": _iso(w.start), "to": _iso(w.end) if w.end is not None else None,
                        "provisional": NOT_RECORDED} for w in self.windows],
            "unread": list(self.unread),
            "points_read": sum(self._read.values()),
            "left_out": {
                "applied": self.view == "prepared",
                "points": self.left_out(),
                "by": [{"series": name, "because": why, "points": len(times), "spans": _spans(times, step)}
                       for name, why, times in self._left],
            },
        }


def confers_of(families: Iterable[Any]) -> dict[str, dict[str, str]]:
    """Per family id, the kinds that confer a verdict; families that confer none are left out."""
    return {f.id: dict(f.confers) for f in families if getattr(f, "confers", None)}


__all__ = ["DEFAULT", "NOT_RECORDED", "OWN", "VIEWS", "Account", "ViewError", "Window", "confers_of",
           "view_of", "windows_of"]
