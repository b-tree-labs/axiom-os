# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What a drawn figure says beside its picture, made in one place for every surface.

A chart card needs three small things the picture alone does not say. Each is made here, by one
function, whichever path drew the chart (a group on the Charts page, a chart in a chat answer):

- **What a reading is** (:func:`reading_facts`): how often a reading was stored and how it was
  made from what was measured. The interval is the one a source declares; when nothing declares
  it, it is measured from the stored readings in the drawn stretch and flagged ``measured``. The
  derivation is the feed's own label, quoted. What cannot be known is left out, never guessed:
  the gap between two drawn points is not a cadence when each point is a mean of many readings.
- **Its value axes** (:func:`value_axes`): by unit, what each axis spans, what the data spans and
  whether a log axis could draw it; and the range a reader asks an axis to be drawn at
  (:func:`value_range_of`).
- **How much of it there may be** (the byte bounds below). These are facts about a chart, never
  its readings: no instant and no value between the two ends of an axis is carried.

Nothing here reads a store. A source hands over what it knows of its readings; this decides what
may honestly be said of them and words it.
"""

from __future__ import annotations

import html
import json
import math
import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any

#: The most a figure's ``reading`` may weigh, as compact JSON.
READING_MAX_BYTES = 2048
#: The most a figure's ``value_axes`` may weigh.
AXES_MAX_BYTES = 1024
#: The most a chart's ``event_layers`` may weigh.
LAYERS_MAX_BYTES = 2048
#: Everything a chart carries beside its picture and its data: the three above together.
FACTS_MAX_BYTES = READING_MAX_BYTES + AXES_MAX_BYTES + LAYERS_MAX_BYTES
#: The most one event's ``details`` may weigh.
DETAILS_MAX_BYTES = 512
#: Channels said one by one when they differ; past this the rest are counted (``more``).
MAX_CHANNELS = 8
#: A name or a derivation label longer than this is cut: it is a label, not a document.
MAX_WORDS = 96
#: Readings a point may hold and still be one stored reading (a count that is not quite whole).
_ONE_READING = 1.05

_UNITS = ((86400, "day", "a"), (3600, "hour", "an"), (60, "minute", "a"), (1, "second", "a"))


def size_of(doc: Any) -> int:
    """How much ``doc`` weighs on the wire: compact JSON, in bytes."""
    return len(json.dumps(doc, separators=(",", ":"), default=str).encode())


def _tidy(value: float) -> int | float:
    """Three significant figures, a whole number as one: 59.98 is 60, 0.1 stays 0.1."""
    v = float(f"{value:.3g}")
    return int(v) if v == int(v) else v


def _seconds(t: Any) -> float | None:
    if isinstance(t, bool):
        return None
    if isinstance(t, int | float):
        return float(t) if math.isfinite(t) else None
    if isinstance(t, datetime):
        return t.timestamp()
    try:
        return datetime.fromisoformat(str(t).strip().replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def cadence_words(interval_s: float) -> str:
    """How often a reading is stored, in plain words: ``1 reading a minute``."""
    gap = float(_tidy(interval_s))
    if gap < 1:
        return f"{_tidy(1 / gap):g} readings a second"
    for size, word, article in _UNITS:
        n = gap / size
        if n >= 1 and abs(n - round(n)) < 1e-9:
            return f"1 reading {article} {word}" if round(n) == 1 else f"1 reading every {round(n)} {word}s"
    return f"1 reading every {gap:g} seconds"


def _interval(ch: Mapping[str, Any]) -> tuple[float | None, bool]:
    """The seconds between a channel's stored readings, and whether that was measured."""
    declared = ch.get("interval_s")
    if isinstance(declared, int | float) and not isinstance(declared, bool) and math.isfinite(declared) and declared > 0:
        return float(declared), False
    bucket = ch.get("bucket_s")
    bucketed = isinstance(bucket, int | float) and not isinstance(bucket, bool) and bucket > 0
    if bucketed:
        # Each drawn point holds the readings of one stretch: how many decides what may be said.
        held = ch.get("per_bucket")
        counts = [float(c) for c in (held if isinstance(held, Sequence) else [held])
                  if isinstance(c, int | float) and not isinstance(c, bool) and c > 0]
        if len(counts) > 2:
            counts = counts[1:-1]  # the first and the last stretch are seldom whole
        if not counts:
            return None, False
        per = statistics.median(counts)
        if per > _ONE_READING:
            return float(bucket) / per, True
    times = sorted(t for t in map(_seconds, ch.get("times") or []) if t is not None)
    gaps = [b - a for a, b in zip(times, times[1:], strict=False) if b > a]
    if gaps:
        return statistics.median(gaps), True
    return (float(bucket), True) if bucketed else (None, False)


def _derivation(raw: Any) -> str | None:
    """The feed's own label for how a reading was made; none when it says none, or several."""
    if isinstance(raw, Mapping):
        labels = [str(k).strip() for k, n in raw.items() if str(k).strip() and n]
        raw = labels[0] if len(labels) == 1 else None
    said = str(raw).strip() if isinstance(raw, str) else ""
    return said[:MAX_WORDS] or None


def _one(ch: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    interval, measured = _interval(ch)
    if interval:
        out["interval_s"] = _tidy(interval)
        if measured:
            out["measured"] = True
        out["cadence"] = cadence_words(interval)
    derivation = _derivation(ch.get("derivation"))
    if derivation:
        out["derivation"] = derivation
    return out


def reading_facts(channels: Iterable[Mapping[str, Any]]) -> dict[str, Any] | None:
    """What a stored reading of a figure's drawn channels is, or None when nothing can be said.

    Each channel is what its source knows of it, any of: ``name``; ``derivation`` (the feed's
    label, or ``{label: readings}``); ``interval_s`` (declared); ``times`` (the instants of the
    stored readings drawn); ``bucket_s`` with ``per_bucket`` (each drawn point is a stretch of
    that many seconds holding that many readings, a number or one per point).

    Said once when every channel says the same (``{interval_s, measured?, cadence, derivation}``),
    else channel by channel (``{channels: [{name, ...}], more?}``). ``measured`` marks an interval
    worked out from the drawn stretch because nothing declared one.
    """
    given = [ch for ch in channels if isinstance(ch, Mapping)]
    rows = [(str(ch.get("name") or "")[:MAX_WORDS], _one(ch)) for ch in given]
    said = [(name, facts) for name, facts in rows if facts]
    if not said:
        return None
    if len(said) == len(rows) and all(facts == said[0][1] for _, facts in said):
        return said[0][1]
    out: dict[str, Any] = {"channels": [{"name": name, **facts} for name, facts in said[:MAX_CHANNELS]]}
    if len(said) > MAX_CHANNELS:
        out["more"] = len(said) - MAX_CHANNELS
    while size_of(out) > READING_MAX_BYTES and out["channels"]:
        out["channels"].pop()
        out["more"] = len(said) - len(out["channels"])
    return out


_READING_KEYS = {"interval_s": (int, float), "measured": (bool,), "cadence": (str,), "derivation": (str,)}


def _reading_row(raw: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, kinds in _READING_KEYS.items():
        v = raw.get(key)
        if isinstance(v, kinds) and (kinds == (bool,) or not isinstance(v, bool)):
            if isinstance(v, str):
                v = v.strip()[:MAX_WORDS]
            if v not in ("", False) and not (isinstance(v, float) and not math.isfinite(v)):
                out[key] = v
    return out


def reading_said(raw: Any) -> dict[str, Any] | None:
    """A ``reading`` a figure's data carries, kept to its own fields and its bound; else None.

    A figure source answers one beside its series and a chart document may carry one in its
    data. Either way it is data from outside the renderer: what is not a known field of the
    right kind is dropped, so a document cannot put anything else under the picture.
    """
    if not isinstance(raw, Mapping):
        return None
    out = _reading_row(raw)
    rows = raw.get("channels")
    if not out and isinstance(rows, Sequence) and not isinstance(rows, str):
        kept = [{"name": str(r.get("name") or "")[:MAX_WORDS], **_reading_row(r)}
                for r in rows if isinstance(r, Mapping) and _reading_row(r)][:MAX_CHANNELS]
        if kept:
            out = {"channels": kept}
            more = raw.get("more")
            if isinstance(more, int) and not isinstance(more, bool) and more > 0:
                out["more"] = more
    return out if out and size_of(out) <= READING_MAX_BYTES else None


# ---------------------------------------------------------------------------
# The value axes.
# ---------------------------------------------------------------------------


def _number(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool) and math.isfinite(v)


def _spans(data: Mapping[str, Any]) -> dict[str, tuple[float, float]]:
    """By unit, the least and the greatest value of the data: a source's own account of the
    whole stretch (``y_range``) where it gave one, else the drawn series' values."""
    out: dict[str, tuple[float, float]] = {}
    held = data.get("y_range")
    for unit, got in (held.items() if isinstance(held, Mapping) else ()):
        if isinstance(got, Sequence) and len(got) >= 2 and _number(got[0]) and _number(got[1]):
            out[str(unit)] = (float(got[0]), float(got[1]))
    for s in data.get("series") or []:
        unit = str(s.get("unit") or "") if isinstance(s, Mapping) else ""
        if not isinstance(s, Mapping) or unit in (held or {}):
            continue
        values = [float(v) for v in s.get("y") or [] if _number(v)]
        if values:
            lo, hi = out.get(unit, (min(values), max(values)))
            out[unit] = (min(lo, *values), max(hi, *values))
    return out


def value_axes(svg: str, data: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """A drawn figure's value axes, by unit; none for a figure that drew none.

    Each is ``{unit, kind, low, high}`` exactly as the renderer said them on the figure's root
    (``data-y-axes``: the numbers at the plot's foot and top), with ``data`` (the least and the
    greatest value of what is drawn on it) and ``log`` (whether a log axis could draw it: every
    value above zero) where the data has values.
    """
    head = svg[: svg.index(">")] if ">" in svg else svg
    said = re.search(r'\sdata-y-axes="([^"]*)"', head)
    if not said:
        return []
    try:
        axes = json.loads(html.unescape(said.group(1)))
    except ValueError:
        return []
    spans = _spans(data or {})
    out: list[dict[str, Any]] = []
    for a in axes if isinstance(axes, list) else []:
        if not isinstance(a, Mapping) or not (_number(a.get("low")) and _number(a.get("high"))):
            continue
        unit = str(a.get("unit") or "")
        one: dict[str, Any] = {"unit": unit, "kind": "log" if a.get("kind") == "log" else "linear",
                               "low": a["low"], "high": a["high"]}
        if unit in spans:
            lo, hi = spans[unit]
            one.update(data=[lo, hi], log=lo > 0)
        if size_of([*out, one]) > AXES_MAX_BYTES:
            break
        out.append(one)
    return out


def value_range_of(raw: Any, units: Sequence[str]) -> tuple[dict[str, list[float]], list[str]]:
    """The value range a reader chose for each unit's axis (``value_range``), and what to say.

    ``{unit: [low, high]}``: two finite numbers, low below high, for a unit this chart draws. A
    range that is not that is not applied and is said, by unit, so a zoom never fails silently
    and never draws an axis upside down. Whether a log axis can take it is the renderer's to
    decide, since the scale is the document's.
    """
    if not isinstance(raw, Mapping):
        return {}, ["Value range not applied: it is a range by unit, such as {\"percent\": [20, 60]}"]
    asked: dict[str, list[float]] = {}
    notes: list[str] = []
    for unit, got in raw.items():
        unit = str(unit)
        pair = list(got) if isinstance(got, (list, tuple)) else []
        numbers = len(pair) == 2 and all(_number(v) for v in pair)
        if unit not in units:
            notes.append(f"Value range not applied: this chart has no {unit or 'unitless'} axis")
        elif not numbers or not pair[0] < pair[1]:
            notes.append(f"Value range not applied to {unit or 'the axis'}: it takes a low and a high number, low first")
        else:
            asked[unit] = [float(pair[0]), float(pair[1])]
            notes.append(f"Value axis zoomed to {pair[0]:g} to {pair[1]:g} {unit}".rstrip())
    return asked, notes


__all__ = [
    "AXES_MAX_BYTES", "DETAILS_MAX_BYTES", "FACTS_MAX_BYTES", "LAYERS_MAX_BYTES", "MAX_CHANNELS",
    "READING_MAX_BYTES", "cadence_words", "reading_facts", "reading_said", "size_of", "value_axes",
    "value_range_of",
]
