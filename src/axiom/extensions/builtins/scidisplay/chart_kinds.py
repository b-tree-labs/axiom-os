# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Every kind of chart a ChartSpec 2.0 can name, drawn. SVG, no dependencies.

:func:`render_spec` is the one door: a document and a state in, a figure out.
It never reads ``source``, so an imported chart and a native one with the
same content are drawn byte-for-byte alike (the seamlessness test holds this).

A time series goes to :func:`.chart_svg.render_svg`, the renderer the Charts
page already draws with, so a line imported from Plotly is the platform's line
and not a lookalike. Every other kind is drawn here in the same chrome: the
same paper, ink, rules and type sizes, the same serif for numbers and sans for
labels, units stated once on each axis, tokens for everything that themes.

**Accessible by construction.** The root is ``role="img"`` with a ``<title>``
and a ``<desc>`` that says what the chart shows. Every data mark carries
``data-axk-mark``, an ``aria-label`` with its value and unit, and a ``<title>``
for a hover tooltip; up to :data:`FOCUSABLE_MAX` marks are also keyboard
focusable. Past that (a 4,000-cell field) one summary mark takes focus instead,
because tabbing through four thousand cells is not access, it is a trap.
"""

from __future__ import annotations

import html
import math
import statistics
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from . import chart_marks, palettes
from . import unified_spec as us
from .chart_colour import assign_colours
from .chart_svg import (
    AXIS_GAP,
    FONT,
    GUTTER_FLOOR,
    INK,
    LABEL_EDGE,
    LABEL_FONT,
    LABEL_LEAD,
    LABEL_REACH,
    MUTED,
    PAPER,
    RIGHT_PAD,
    RULE,
    Geometry,
    Series,
    _fit,
    _nice_ticks,
    _quiet,
    _time_labels,
    _time_ticks,
    fit_labels,
    label_key,
    label_link,
    label_plan,
    label_width,
    of_series,
    render_svg,
    short_names,
    themed,
)
from .numeric_format import format_number
from .units import declared
from .units import label as unit_label
from .units import pretty as pretty_unit
from .units import qualify as qualify_unit

TRACK = themed("--axk-plot-track", "#e5e7eb")
#: Marks past this count get a hover title but not a tab stop; see the module doc.
FOCUSABLE_MAX = 240
#: Past this a field's cells carry no title either; the summary mark speaks for it.
TITLED_MAX = 2600



@dataclass
class Rendered:
    svg: str
    notes: list[str] = field(default_factory=list)
    state: dict[str, Any] = field(default_factory=dict)
    controls: list[dict[str, Any]] = field(default_factory=list)
    spec_id: str = ""
    readout: dict[str, Any] | None = None
    #: How far the store's readings go, when a resolver said; lets a window
    #: control stop at the edge of the record.
    bounds: dict[str, str] | None = None
    #: A 3D kind's resolved scene, for the browser's WebGL view to draw into
    #: ``scene["box"]`` of the SVG.
    scene: dict[str, Any] | None = None
    #: The title the figure source answered, when what it read makes the document's own title
    #: untrue (a day's total read over a range); a page shows it in place of the document's.
    title: str = ""
    #: The series a reader asked to add that were not, each ``{ref, reason}``: the reason is a
    #: sentence a page can show beside what was asked for.
    refused: list[dict[str, Any]] = field(default_factory=list)
    #: What the figure source says its readings went through (the view drawn, the events that
    #: conferred a verdict, what was left out), when it says: a page shows it when asked.
    prepared: dict[str, Any] | None = None
    #: What a stored reading on this figure is (its interval, cadence and derivation), when the
    #: data says: absent from a figure that draws computed or filed-table data.
    reading: dict[str, Any] | None = None
    #: The value axes drawn, by unit: what each spans, what the data spans, whether log could draw it.
    value_axes: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        out = {"svg": self.svg, "notes": self.notes, "state": self.state,
               "controls": self.controls, "spec_id": self.spec_id}
        if self.prepared:
            out["prepared"] = self.prepared
        if self.reading:
            out["reading"] = self.reading
        if self.value_axes:
            out["value_axes"] = self.value_axes
        if self.refused:
            out["refused"] = self.refused
        if self.readout:
            out["readout"] = self.readout
        if self.bounds:
            out["bounds"] = self.bounds
        if self.scene:
            out["scene"] = self.scene
        if self.title:
            out["title"] = self.title
        return out


#: ``resolve(document, data, state) -> data`` turns a ``query`` or ``verb``
#: block into inline ``series``. It belongs to a figure source, which knows the
#: store; the renderer never does.
Resolver = Callable[[Mapping[str, Any], Mapping[str, Any], us.ResolvedState], Mapping[str, Any]]


# ---------------------------------------------------------------------------
# Small things used everywhere.
# ---------------------------------------------------------------------------


def _esc(text: Any) -> str:
    return html.escape(str(text), quote=True)


_PRETTY_UNITS = {"degC": "°C", "degF": "°F", "percent": "%", "pct": "%", "degK": "K"}


def _pretty(unit: str) -> str:
    # One spelling for the whole renderer: units.pretty (degC -> °C, console_units -> units).
    return pretty_unit(unit) or (unit or "")


def _num(v: float, span: float | None = None) -> str:
    if abs(v) >= 1e6 or (0 < abs(v) < 1e-3):
        span = None
    if span is not None and span > 0:
        places = max(0, min(4, 2 - int(math.floor(math.log10(span)))))
        return format_number(round(v, places))
    mag = abs(v)
    if v == int(v) and 1e6 <= mag < 1e12:
        # A whole number of millions is a count or a rating, read with its commas: 1,877,776.
        return f"{int(v):,}"
    if mag >= 1e6 or (0 < mag < 1e-3):
        e = int(math.floor(math.log10(mag)))
        return f"{v / 10 ** e:.2f}×10{_sup(e)}"
    if mag >= 1000 or mag == 0:
        return format_number(round(v, 0 if mag >= 100 else 2))
    digits = max(0, 3 - int(math.floor(math.log10(mag))) - 1)
    return format_number(round(v, min(digits, 4)))


def _places(shown: str) -> int:
    """How many decimals a number was shown with: a change is given no finer than its value."""
    digits = shown.replace(",", "").split(".")
    return len(digits[1].rstrip("%")) if len(digits) == 2 and digits[1][:1].isdigit() else 0


def _compact(v: float) -> str:
    """A count in few characters: 1,881,550 reads 1.88M. Under a thousand it is as it is."""
    mag = abs(v)
    for limit, suffix in ((1e12, "T"), (1e9, "B"), (1e6, "M"), (1e3, "k")):
        if mag >= limit:
            return f"{v / limit:.3g}{suffix}"
    return _num(v)


def _with_unit(v: float | None, unit: str, span: float | None = None) -> str:
    if v is None:
        return "no reading"
    text = _num(v + 0.0 if v == 0 else v, span)
    if not declared(unit):
        return f"{text} (no unit)"
    u = _pretty(unit)
    return f"{text}{'' if u in ('%', '°C', '°F') else ' '}{u}"


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _instant(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    if isinstance(v, str) and len(v) >= 8 and v[:4].isdigit() and v[4] == "-":
        try:
            m = datetime.fromisoformat(v.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
        return m if m.tzinfo else m.replace(tzinfo=UTC)
    return None


def _uid(*parts: Any) -> str:
    return "%08x" % (zlib.crc32("|".join(str(p) for p in parts).encode()) & 0xFFFFFFFF)


class _Marks:
    """Counts marks so the focus budget is applied per figure."""

    def __init__(self, total: int) -> None:
        self.focus = total <= FOCUSABLE_MAX
        self.titled = total <= TITLED_MAX

    def attrs(self, label: str) -> str:
        tab = ' tabindex="0"' if self.focus else ""
        return f' data-axk-mark=""{tab} aria-label="{_esc(label)}"'

    def el(self, tag: str, attrs: str, label: str) -> str:
        if not self.titled:
            return f"<{tag} {attrs} data-axk-mark=\"\"/>"
        return f"<{tag} {attrs}{self.attrs(label)}><title>{_esc(label)}</title></{tag}>"


def _root(geo: Geometry, title: str, desc: str, kind: str) -> list[str]:
    tid = f"axk-t-{_uid(kind, title, geo.width, geo.height)}"
    return [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{geo.width}" height="{geo.height}" '
        f'viewBox="0 0 {geo.width} {geo.height}" font-family="{FONT}" role="img" '
        f'aria-labelledby="{tid} {tid}-d" data-kind="{_esc(kind)}">',
        f'<title id="{tid}">{_esc(title)}</title><desc id="{tid}-d">{_esc(desc)}</desc>',
        f'<rect width="{geo.width}" height="{geo.height}" fill="{PAPER}"/>',
    ]


def _heading(out: list[str], geo: Geometry, title: str, subtitle: str, *, left: float | None = None,
             reserve: float = 0.0) -> float:
    """Title and subtitle exactly as the time-series renderer sets them."""
    x = geo.left if left is None else left
    line, small = 16.5 * geo.scale, 13.5 * geo.scale
    room = geo.width - x - reserve - 8
    y = line
    if title:
        out.append(f'<text class="axk-title" x="{x}" y="{y:.1f}" font-size="{16.5 * geo.scale:.2f}" '
                   f'fill="{INK}" font-family="{LABEL_FONT}" font-weight="600">'
                   f'{_esc(_fit(title, room, 16.5 * geo.scale))}</text>')
        y += small * 1.35
    if subtitle:
        out.append(f'<text x="{x}" y="{y:.1f}" font-size="{12.5 * geo.scale:.2f}" fill="{MUTED}" '
                   f'font-family="{LABEL_FONT}">{_esc(_fit(subtitle, room, 12.5 * geo.scale))}</text>')
        y += small * 1.1
    return y


def _footer(out: list[str], geo: Geometry, notes: list[str], at: float) -> float:
    for i, note in enumerate(notes):
        out.append(f'<text x="{geo.left}" y="{at + 13.5 * i * 1.25:.1f}" font-size="11" fill="{MUTED}" '
                   f'font-family="{LABEL_FONT}" font-style="italic">{_esc(note)}</text>')
    return at + 13.5 * 1.25 * len(notes)


def _finish(out: list[str], geo: Geometry, bottom: float) -> str:
    height = max(geo.height, int(math.ceil(bottom + 6)))
    if height != geo.height:
        out[0] = out[0].replace(f'height="{geo.height}" viewBox="0 0 {geo.width} {geo.height}"',
                                f'height="{height}" viewBox="0 0 {geo.width} {height}"', 1)
        out[2] = out[2].replace(f'height="{geo.height}"', f'height="{height}"', 1)
    out.append("</svg>")
    return "\n".join(out)


def _empty(geo: Geometry, kind: str, title: str, message: str) -> str:
    out = _root(geo, title, message, kind)
    y = _heading(out, geo, title, "")
    out.append(f'<text x="{geo.left}" y="{max(y + 30, geo.height / 2):.1f}" font-size="13" fill="{MUTED}" '
               f'font-family="{LABEL_FONT}" font-style="italic">{_esc(message)}</text>')
    return _finish(out, geo, 0)


def _placeholder(geo: Geometry, kind: str, title: str, subtitle: str, message: str) -> str:
    """A chart whose place is kept: its title, an empty frame, and what it waits for, centred.

    The picture says ``data-placeholder="true"`` so a page can draw it dimmed. No marks, no axes.
    """
    out = _root(geo, title, message, kind)
    out[0] = out[0].replace(f' data-kind="{_esc(kind)}">', f' data-kind="{_esc(kind)}" data-placeholder="true">', 1)
    top = _heading(out, geo, title, subtitle) + 6
    pad, size = 14.0, 13.0
    # Wrapped by an estimate of the text's width, a little generous so a line never overruns.
    per_line = max(12, int((geo.width - 2 * geo.left - 2 * pad) / (size * 0.56)))
    lines: list[str] = []
    for word in message.split():
        if lines and len(lines[-1]) + 1 + len(word) <= per_line:
            lines[-1] += " " + word
        else:
            lines.append(word)
    pitch = size * 1.45
    need = len(lines) * pitch + 2 * pad
    height = max(geo.height - top - 12, need)
    out.append(f'<rect class="axk-placeholder-frame" x="{geo.left}" y="{top:.1f}" '
               f'width="{geo.width - 2 * geo.left}" height="{height:.1f}" rx="6" fill="none" '
               f'stroke="{RULE}" stroke-dasharray="4 4"/>')
    first = top + (height - len(lines) * pitch) / 2 + size
    out.append(f'<text class="axk-placeholder" text-anchor="middle" font-size="{size:g}" fill="{MUTED}" '
               f'font-family="{LABEL_FONT}">'
               + "".join(f'<tspan class="axk-placeholder-line" x="{geo.width / 2:.1f}" y="{first + i * pitch:.1f}">'
                         f'{_esc(line)}</tspan>' for i, line in enumerate(lines)) + "</text>")
    return _finish(out, geo, top + height + 6)


def _slots(series: Sequence[Mapping[str, Any]]) -> list[int]:
    """Each series' place in the chart's colour order.

    The place its source fixed (``slot``: the same channel the same colour on every chart of a
    group, and the same when another series is turned off), else its place among the chart's
    series. One channel split into several series (a shared ``group``) is one place.
    """
    seen: dict[str, int] = {}
    out: list[int] = []
    for s in series:
        given = s.get("slot")
        if isinstance(given, int) and not isinstance(given, bool) and given >= 0:
            out.append(given)
        else:
            out.append(seen.setdefault(str(s.get("group") or s["name"]), len(seen)))
    return out


def _paired(doc: Mapping[str, Any]) -> bool:
    """Whether the chart asks for a model to wear the colour of what it models (``pair_colour``)."""
    return (doc.get("encoding") or {}).get("pair_colour") is True


def _series_colours(series: Sequence[Mapping[str, Any]], doc: Mapping[str, Any],
                    preferred: Mapping[str, str] | None, total: int = 0) -> list[str]:
    """Every series its own colour, in the palette's series order across the whole chart.

    One series is the default series colour (the order's first). A modelled series takes the
    next colour like any other and keeps its dash: two lines are never told apart by a dash
    alone. A chart that says ``encoding.pair_colour`` gives a model the colour of what it
    models instead. *total* is how many series the chart has when some are turned off, so a
    ramp is spread over all of them and a shown series keeps its colour.

    A palette NAMED on the document is the reader's choice for this chart: it is honoured
    whatever the units and whatever colour the document's series declared. A colour set for one
    series by name (``series_colours``, or the person's own preference) always wins. Without a
    named palette a series with no declared unit keeps the undeclared grey (the platform rule
    in chart_colour), which is a finding, not a style.
    """
    chosen = str(doc.get("palette") or "")
    named = chosen in palettes.CATEGORICAL
    asked = {} if named else {s["name"]: s["colour"] for s in series if s.get("colour")}
    asked.update(doc.get("series_colours") or {})

    def want(s: Mapping[str, Any]) -> str:
        return asked.get(s["name"]) or (preferred or {}).get(s["name"]) or ""

    pair = _paired(doc)
    takers = [s for s in series if not (pair and s.get("modelled"))] or list(series)
    if not named and not all(declared(s.get("unit") or "") for s in series):
        colours, _ = assign_colours([(s["name"], s.get("unit") or "") for s in series],
                                    declared=asked, preferred=preferred)
        by_name = {s["name"]: i for i, s in enumerate(series) if not s.get("modelled")}
        for i, s in enumerate(series):
            if s.get("modelled") and s.get("against") in by_name and not s.get("colour"):
                colours[i] = colours[by_name[s["against"]]]
        return [palettes.series_colour(c) for c in colours]
    slots = _slots(takers)
    pal = palettes.series_palette(chosen or None, max([total, *(n + 1 for n in slots)]))
    picked = {s["name"]: want(s) or pal[slot % len(pal)] for s, slot in zip(takers, slots, strict=True)}
    out = [picked.get(s["name"]) or want(s) or picked.get(s.get("against") or "") or pal[0] for s in series]
    return [palettes.series_colour(c) for c in out]


def _category_colours(n: int, doc: Mapping[str, Any]) -> list[str]:
    # The series order (blue, amber, aqua, ...), so groups and series take one assignment.
    pal = palettes.series_palette(doc.get("palette"), n)
    return [palettes.series_colour(pal[i % len(pal)]) for i in range(n)]


# ---------------------------------------------------------------------------
# Scales.
# ---------------------------------------------------------------------------


class _Scale:
    """One axis: a domain, a pixel range, ticks and their labels."""

    def __init__(self, kind: str, lo: Any, hi: Any, a: float, b: float, *,
                 categories: list[str] | None = None) -> None:
        self.kind, self.lo, self.hi, self.a, self.b = kind, lo, hi, a, b
        self.categories = categories or []

    def __call__(self, v: Any) -> float | None:
        if self.kind == "category":
            if v not in self.categories:
                return None
            n = len(self.categories)
            step = (self.b - self.a) / max(n, 1)
            return self.a + step * (self.categories.index(v) + 0.5)
        if self.kind == "time":
            m = _instant(v)
            if m is None:
                return None
            span = (self.hi - self.lo).total_seconds() or 1.0
            return self.a + (self.b - self.a) * ((m - self.lo).total_seconds() / span)
        if not _is_num(v):
            return None
        if self.kind == "log":
            if v <= 0:
                return None
            lo, hi = math.log10(self.lo), math.log10(self.hi)
            return self.a + (self.b - self.a) * ((math.log10(v) - lo) / ((hi - lo) or 1))
        return self.a + (self.b - self.a) * ((v - self.lo) / ((self.hi - self.lo) or 1))

    @property
    def band(self) -> float:
        return abs(self.b - self.a) / max(len(self.categories), 1)

    def ticks(self) -> list[tuple[float, str]]:
        if self.kind == "category":
            return [(self(c), c) for c in self.categories]  # type: ignore[misc]
        if self.kind == "time":
            ticks, step = _time_ticks(self.lo, self.hi)
            labels = _time_labels(ticks, step)
            return [(self(t), lab[0] + (f" {lab[1]}" if lab[1] else "")) for t, lab in zip(ticks, labels, strict=True)]  # type: ignore[misc]
        if self.kind == "log":
            lo, hi = math.floor(math.log10(self.lo) + 1e-9), math.ceil(math.log10(self.hi) - 1e-9)
            out = []
            for e in range(int(lo), int(hi) + 1):
                text = f"10{_sup(e)}" if abs(e) >= 3 else format_number(10.0 ** e)
                out.append((self(10.0 ** e), text))
            return [(p, t) for p, t in out if p is not None]
        span = self.hi - self.lo
        ticks = _nice_ticks(self.lo, self.hi)
        texts = [_num(t, span) for t in ticks]
        if any("," in x for x in texts) and all(float(t) == int(t) for t in ticks):
            # One axis, one way of writing a number: where a tick takes thousands separators
            # (1,000,000), every tick does (500,000), never 500000 beside it.
            texts = [f"{int(t):,}" for t in ticks]
        return [(self(t), x) for t, x in zip(ticks, texts, strict=True)]  # type: ignore[misc]


_SUP = str.maketrans("-0123456789", "⁻⁰¹²³⁴⁵⁶⁷⁸⁹")


def _sup(e: int) -> str:
    return str(e).translate(_SUP)


def _numeric_domain(values: list[float], *, kind: str, zero: bool, fixed: Sequence[Any] | None,
                    pad: float = 0.08) -> tuple[float, float]:
    if fixed and len(fixed) == 2 and _is_num(fixed[0]) and _is_num(fixed[1]):
        return float(fixed[0]), float(fixed[1])
    vals = [v for v in values if _is_num(v) and (kind != "log" or v > 0)]
    if not vals:
        return (1.0, 10.0) if kind == "log" else (0.0, 1.0)
    lo, hi = min(vals), max(vals)
    if kind == "log":
        return 10 ** math.floor(math.log10(lo)), 10 ** math.ceil(math.log10(hi))
    if zero:
        lo, hi = min(lo, 0.0), max(hi, 0.0)
    if lo == hi:
        d = abs(lo) * 0.1 or 1.0
        return lo - d, hi + d
    d = (hi - lo) * pad
    return (lo if zero and lo == 0 else lo - d), (hi if zero and hi == 0 else hi + d)


#: The axis kinds that span numbers, and so can be zoomed to a stretch of them.
NUMBER_AXES = ("linear", "log")

#: The kinds a reader can zoom to a box of both axes (``render_spec``'s ``view``).
VIEW_KINDS = frozenset({"scatter"})


def _with_view(doc: Mapping[str, Any], view: Mapping[str, Any]) -> tuple[Mapping[str, Any], str]:
    """The document drawn over the box *view* (``{x: [lo, hi], y: [lo, hi]}``), or why it cannot be.

    A view is the axes' ranges for one drawing: the renderer lays the axes out over it and writes
    its own ticks, so what a zoomed chart says on its axes is true of the numbers under them. A
    view it cannot take is refused whole, never half-applied, and the chart is drawn as it is.
    """
    if doc["kind"] not in VIEW_KINDS:
        return doc, f"A {doc['kind']} chart has no box to zoom to; the view was not applied."
    axes = dict(doc.get("axes") or {})
    for axis in ("x", "y"):
        if axis not in view or view[axis] is None:
            continue
        rng = view[axis]
        kind = (axes.get(axis) or {}).get("type") or "linear"
        if kind not in NUMBER_AXES:
            return doc, f"The {axis} axis is not drawn over numbers; the view was not applied."
        ok = (isinstance(rng, Sequence) and not isinstance(rng, str) and len(rng) == 2
              and all(_is_num(v) and math.isfinite(float(v)) for v in rng) and float(rng[0]) < float(rng[1]))
        if not ok:
            return doc, f"The view's {axis} needs two numbers, the lower first; the view was not applied."
        if kind == "log" and float(rng[0]) <= 0:
            return doc, f"The {axis} axis is logarithmic and the view reaches zero or below; the view was not applied."
        axes[axis] = {**(axes.get(axis) or {}), "range": [float(rng[0]), float(rng[1])]}
    return {**doc, "axes": axes}, ""


def _x_kind(doc: Mapping[str, Any], series: Sequence[Mapping[str, Any]]) -> str:
    declared_type = ((doc.get("axes") or {}).get("x") or {}).get("type")
    if declared_type:
        return declared_type
    xs = [x for s in series for x in (s.get("x") or [])]
    if not xs:
        # Nothing drawn yet on an axis fixed to a stretch of time (a replay's first moment) is
        # still that stretch of time.
        rng = ((doc.get("axes") or {}).get("x") or {}).get("range") or []
        return "time" if len(rng) == 2 and all(_instant(v) is not None for v in rng) else "linear"
    if all(_instant(x) is not None for x in xs[:50]):
        return "time"
    if all(_is_num(x) for x in xs):
        return "linear"
    return "category"


def _xs(s: Mapping[str, Any]) -> list[Any]:
    return list(s.get("x") or range(len(s.get("y") or [])))


# ---------------------------------------------------------------------------
# The cartesian frame: axes, ticks, gridlines, marks layer, a plot box.
# ---------------------------------------------------------------------------


@dataclass
class _Frame:
    out: list[str]
    geo: Geometry
    box: tuple[float, float, float, float]
    x: _Scale
    y: dict[str, _Scale]
    units: dict[str, str]
    clip: str
    bottom: float


def _frame(doc: Mapping[str, Any], geo: Geometry, *, title: str, subtitle: str, desc: str,
           x_kind: str, x_values: list[Any], y_values: dict[str, list[float]],
           y_units: dict[str, str], zero: bool, right: float, categories: list[str] | None = None,
           horizontal: bool = False, legend: Sequence[tuple[str, ...]] | None = None,
           y_kind: dict[str, str] | None = None,
           key: list[tuple[str, str, str, str]] | None = None, gutter: float = 0.0) -> _Frame:
    """Lay out a plot and draw everything that is not data."""
    axes = doc.get("axes") or {}
    y_kind = y_kind or {}
    # Value scales first, so the left gutter can be measured from their labels.
    ydom: dict[str, tuple[float, float]] = {}
    for axis, vals in y_values.items():
        kind = y_kind.get(axis) or (axes.get(axis) or {}).get("type") or "linear"
        ydom[axis] = _numeric_domain(vals, kind=kind, zero=zero, fixed=(axes.get(axis) or {}).get("range"))
        y_kind[axis] = kind
    tick_px = 11.5 * geo.scale

    def labels_of(axis: str) -> list[str]:
        lo, hi = ydom[axis]
        return [t for _, t in _Scale(y_kind[axis], lo, hi, 0, 1).ticks()]

    value_axes = list(ydom)
    primary = "y" if "y" in ydom else (value_axes[0] if value_axes else "y")
    if horizontal:
        # Categories down the left: the gutter fits the longest category name.
        longest = max((len(c) for c in categories or []), default=4)
        left = min(max(56.0, longest * tick_px * 0.56 + 18), geo.width * 0.34)
    else:
        # The widest value label and its gap, measured; the unit above the axis does not widen it.
        widest = max((len(t) for t in labels_of(primary)), default=0) if primary in ydom else 0
        # *gutter* is the least a panel that shares its x axis with another may take, so both
        # plots begin at one place.
        left = float(max(GUTTER_FLOOR * geo.scale, math.ceil(widest * tick_px * 0.62 + AXIS_GAP), gutter))
    # The title, the legend and the key begin where the plot does (a horizontal chart's wide
    # category gutter aside): no band of empty paper beside them.
    heads = replace(geo, left=int(min(left, GUTTER_FLOOR * geo.scale) if horizontal else left))
    out = _root(geo, title, desc, doc["kind"])
    top = _heading(out, heads, title, subtitle)
    if legend:
        top = _legend(out, heads, legend, top)
    if key:
        # The end-of-line labels, as a key, when the margin could not hold them apart.
        parts, last = label_key(key, left=float(heads.left), right=geo.width - 8.0, top=top + 2,
                                scale=geo.scale)
        out.extend(parts)
        top = last + 8
    small = 13.5 * geo.scale
    top += small * 1.4  # room for the unit above the value axis

    y2 = "y2" in ydom
    gutter2 = max((len(t) for t in labels_of("y2")), default=3) * tick_px * 0.62 + 20 if y2 else 0.0
    x_title = ((axes.get("x") or {}).get("title") or "")
    bottom_room = small * 2.1 + (small * 1.3 if x_title else 0)
    plot_l = left
    plot_w = max(60.0, geo.width - left - right - gutter2)
    plot_t = top
    plot_h = max(60.0, geo.height - top - bottom_room)

    # The category / x scale.
    if horizontal:
        xs = _Scale("category", None, None, plot_t, plot_t + plot_h, categories=categories)
        val_a, val_b = plot_l, plot_l + plot_w
    else:
        if x_kind == "category":
            xs = _Scale("category", None, None, plot_l, plot_l + plot_w, categories=categories)
        elif x_kind == "time":
            moments = [m for m in (_instant(v) for v in x_values) if m]
            rng = (axes.get("x") or {}).get("range")
            lo = _instant(rng[0]) if rng else None
            hi = _instant(rng[1]) if rng else None
            lo = lo or (min(moments) if moments else datetime(2000, 1, 1, tzinfo=UTC))
            hi = hi or (max(moments) if moments else lo)
            if hi <= lo:
                hi = datetime.fromtimestamp(lo.timestamp() + 1, UTC)
            xs = _Scale("time", lo, hi, plot_l, plot_l + plot_w)
        else:
            lo, hi = _numeric_domain([v for v in x_values if _is_num(v)], kind=x_kind, zero=False,
                                     fixed=(axes.get("x") or {}).get("range"), pad=0.0)
            xs = _Scale(x_kind, lo, hi, plot_l, plot_l + plot_w)
        val_a, val_b = plot_t + plot_h, plot_t
    yscales = {a: _Scale(y_kind[a], ydom[a][0], ydom[a][1], val_a, val_b) for a in ydom}

    # Gridlines and value ticks.
    if primary in yscales:
        ys = yscales[primary]
        lo_px, hi_px = sorted((ys.a, ys.b))
        for pos, text in ys.ticks():
            if pos is None or not (lo_px - 1 <= pos <= hi_px + 1):
                continue
            if horizontal:
                out.append(f'<line x1="{pos:.1f}" y1="{plot_t:.1f}" x2="{pos:.1f}" y2="{plot_t + plot_h:.1f}" '
                           f'stroke="{RULE}" stroke-width="1"/>')
                out.append(f'<text x="{pos:.1f}" y="{plot_t + plot_h + small * 1.45:.1f}" font-size="{tick_px:.2f}" '
                           f'fill="{MUTED}" text-anchor="middle">{_esc(text)}</text>')
            else:
                out.append(f'<line x1="{plot_l:.1f}" y1="{pos:.1f}" x2="{plot_l + plot_w:.1f}" y2="{pos:.1f}" '
                           f'stroke="{RULE}" stroke-width="1"/>')
                out.append(f'<text x="{plot_l - 10:.1f}" y="{pos + 4:.1f}" font-size="{tick_px:.2f}" '
                           f'fill="{MUTED}" text-anchor="end">{_esc(text)}</text>')
        unit = y_units.get(primary, "")
        ink = MUTED
        quiet = '' if declared(unit) else ' font-style="italic"'
        if horizontal:
            out.append(f'<text x="{plot_l + plot_w:.1f}" y="{plot_t + plot_h + small * 2.75:.1f}" font-size="11" '
                       f'fill="{ink}"{quiet} text-anchor="end" font-family="{LABEL_FONT}" letter-spacing="0.05em">'
                       f'{_esc(unit_label(_pretty(unit), brief=True))}</text>')
        else:
            caption = unit_label(_pretty(unit), brief=True)
            fits = len(caption) * 11 * 0.62 * 1.05 + 10 <= plot_l
            out.append(f'<text x="{plot_l - 10 if fits else 2:.1f}" y="{plot_t - 9:.1f}" font-size="11" '
                       f'fill="{ink}"{quiet} text-anchor="{"end" if fits else "start"}" '
                       f'font-family="{LABEL_FONT}" letter-spacing="0.05em">{_esc(caption)}</text>')
    if y2 and not horizontal:
        ys = yscales["y2"]
        rx = plot_l + plot_w
        out.append(f'<line x1="{rx:.1f}" y1="{plot_t:.1f}" x2="{rx:.1f}" y2="{plot_t + plot_h:.1f}" '
                   f'stroke="{INK}" stroke-width="1.1"/>')
        for pos, text in ys.ticks():
            if pos is None or not (plot_t - 1 <= pos <= plot_t + plot_h + 1):
                continue
            out.append(f'<line x1="{rx:.1f}" y1="{pos:.1f}" x2="{rx + 4:.1f}" y2="{pos:.1f}" stroke="{INK}" stroke-width="1"/>')
            out.append(f'<text x="{rx + 8:.1f}" y="{pos + 4:.1f}" font-size="{tick_px:.2f}" fill="{MUTED}" '
                       f'text-anchor="start">{_esc(text)}</text>')
        unit = y_units.get("y2", "")
        out.append(f'<text x="{rx + 8:.1f}" y="{plot_t - 9:.1f}" font-size="11" '
                   f'fill="{MUTED}"{_quiet(unit)} text-anchor="start" '
                   f'font-family="{LABEL_FONT}" letter-spacing="0.05em">{_esc(unit_label(_pretty(unit), brief=True))}</text>')

    # The category / x axis.
    if horizontal:
        for pos, text in xs.ticks():
            out.append(f'<text x="{plot_l - 8:.1f}" y="{pos + 4:.1f}" font-size="{tick_px:.2f}" fill="{MUTED}" '
                       f'text-anchor="end" font-family="{LABEL_FONT}">'
                       f'{_esc(_fit(text, plot_l - 14, tick_px))}</text>')
        out.append(f'<line x1="{plot_l:.1f}" y1="{plot_t:.1f}" x2="{plot_l:.1f}" y2="{plot_t + plot_h:.1f}" '
                   f'stroke="{INK}" stroke-width="1.1"/>')
    else:
        ticks = [(p, t) for p, t in xs.ticks() if p is not None and plot_l - 1 <= p <= plot_l + plot_w + 1]
        need = max((len(t) for _, t in ticks), default=4) * tick_px * 0.62 + tick_px * 1.6
        kept: list[tuple[float, str]] = []
        for p, t in ticks:
            if not kept or p - kept[-1][0] >= need:
                kept.append((p, t))
        out.append('<g class="axk-xticks">')
        for p, t in kept:
            anchor = "middle"
            if xs.kind != "category":
                anchor = "start" if p <= plot_l + 1 else ("end" if p >= plot_l + plot_w - 1 else "middle")
            out.append(f'<text x="{p:.1f}" y="{plot_t + plot_h + small * 1.45:.1f}" font-size="{tick_px:.2f}" '
                       f'fill="{MUTED}" text-anchor="{anchor}">{_esc(t)}</text>')
        out.append("</g>")
        out.append(f'<line x1="{plot_l:.1f}" y1="{plot_t + plot_h:.1f}" x2="{plot_l + plot_w:.1f}" '
                   f'y2="{plot_t + plot_h:.1f}" stroke="{INK}" stroke-width="1.1"/>')
    bottom = plot_t + plot_h + small * 2.1
    if x_title:
        out.append(f'<text x="{plot_l + plot_w / 2:.1f}" y="{bottom + small * 0.6:.1f}" font-size="11.5" '
                   f'fill="{MUTED}" text-anchor="middle" font-family="{LABEL_FONT}">'
                   f'{_esc(chart_marks.strip_html(x_title))}</text>')
        bottom += small * 1.3
    clip = f"axk-plot-{_uid(plot_l, plot_t, plot_w, plot_h, doc['kind'])}"
    out.append(f'<clipPath id="{clip}"><path d="M{plot_l:.1f},{plot_t:.1f} h{plot_w:.1f} v{plot_h:.1f} '
               f'h-{plot_w:.1f} Z"/></clipPath>')
    # Where the plot is, and the stretch of time it spans, on the root: what a page needs to map
    # a pointer or a moment to a place, the same on every kind (the time-series line says both).
    said = f'data-plot="{plot_l:.1f} {plot_t:.1f} {plot_w:.1f} {plot_h:.1f}" '
    if not horizontal and xs.kind == "time":
        said += f'data-time="{xs.lo.isoformat()} {xs.hi.isoformat()}" '
    # And the numbers each axis spans, where it spans numbers: what a page needs to turn a box a
    # reader dragged into the view it asks the renderer for (a scatter zoomed to a box).
    if not horizontal and xs.kind in NUMBER_AXES:
        said += f'data-x-domain="{xs.kind} {xs.lo:.12g} {xs.hi:.12g}" '
    if not horizontal and primary in yscales and yscales[primary].kind in NUMBER_AXES:
        ys = yscales[primary]
        said += f'data-y-domain="{ys.kind} {ys.lo:.12g} {ys.hi:.12g}" '
    out[0] = out[0].replace('font-family="', said + 'font-family="', 1)
    return _Frame(out, geo, (plot_l, plot_t, plot_w, plot_h), xs, yscales, y_units, clip, bottom)


def _point(shape: str, px: float, py: float, r: float) -> tuple[str, str]:
    """The element and geometry of one point drawn as *shape*, each shape about a circle's area."""
    if shape == "square":
        h = r * 0.89
        return "rect", f'x="{px - h:.1f}" y="{py - h:.1f}" width="{h * 2:.1f}" height="{h * 2:.1f}"'
    if shape == "triangle":
        a, b, c = r * 1.3, r * 1.17, r * 0.72
        return "path", f'd="M{px:.1f},{py - a:.1f} L{px + b:.1f},{py + c:.1f} L{px - b:.1f},{py + c:.1f} Z"'
    if shape == "diamond":
        a = r * 1.25
        return "path", (f'd="M{px:.1f},{py - a:.1f} L{px + a:.1f},{py:.1f} L{px:.1f},{py + a:.1f} '
                        f'L{px - a:.1f},{py:.1f} Z"')
    return "circle", f'cx="{px:.1f}" cy="{py:.1f}" r="{r}"'


def _legend(out: list[str], geo: Geometry, items: Sequence[tuple[str, ...]], top: float) -> float:
    """A one-line key under the heading, for marks a direct label cannot reach.

    An item is (name, colour) and, for a series drawn in a shape, that shape: its swatch is the
    mark itself. The shape ``line`` is a dashed reference line.
    """
    x = float(geo.left)
    y = top + 2
    for name, colour, *more in items:
        w = len(name) * 11.5 * 0.56 + 26
        if x + w > geo.width - 12:
            x = float(geo.left)
            y += 16
        if more and more[0] == "line":
            out.append(f'<line x1="{x:.1f}" y1="{y - 3.5:.1f}" x2="{x + 12:.1f}" y2="{y - 3.5:.1f}" '
                       f'stroke="{colour}" stroke-width="1.2" stroke-dasharray="4 2"/>')
        elif more and more[0]:
            tag, geom = _point(more[0], x + 5.5, y - 3.5, 4.4)
            out.append(f'<{tag} {geom} fill="{colour}" fill-opacity="0.7" stroke="{colour}" stroke-width="1"/>')
        else:
            out.append(f'<rect x="{x:.1f}" y="{y - 9:.1f}" width="11" height="11" rx="2" fill="{colour}"/>')
        out.append(f'<text x="{x + 16:.1f}" y="{y:.1f}" font-size="11.5" fill="{INK}" '
                   f'font-family="{LABEL_FONT}">{_esc(name)}</text>')
        x += w
    return y + 8


def _marks_layer(fr: _Frame, doc: Mapping[str, Any], hidden: set[str], panel: str | None,
                 *, over: bool) -> None:
    marks = chart_marks.visible(doc.get("marks"), hidden, panel)
    if not marks:
        return

    def y_of(v: Any, axis: str) -> float | None:
        sc = fr.y.get(axis)
        return sc(v) if sc else None

    fn = chart_marks.draw_over if over else chart_marks.draw_under
    kwargs: dict[str, Any] = {"box": fr.box, "x_of": fr.x, "y_of": y_of, "label_font": LABEL_FONT}
    if over:
        kwargs["ink"] = INK
    fr.out.extend(fn(marks, **kwargs))


#: A direct label's distance from the canvas edge, and the least run of leader before it.
_LABEL_EDGE = LABEL_EDGE
_LABEL_LEAD = LABEL_LEAD


def _direct_labels(fr: _Frame, items: list[tuple[Any, ...]], gap: float) -> None:
    """Name each line at its end, *gap* apart at the least, so no two collide.

    *items* are (the height the line ends at, short name, colour, reading, full name, where
    along the plot it ends, or None for the plot's edge). The label says the short name; its
    group carries the full one (``<title>`` and ``data-full``). A line that ends far from the
    edge is not led to its label (:func:`.chart_svg.label_link`): its end dot is among the marks.
    A seventh item, when given, is the series' id: the label and its leader say it
    (``data-series``), so a page that hides the series hides them.
    """
    left, top, width, height = fr.box
    # Right-justified against the canvas edge: the ragged left tells the labels apart and the
    # plot keeps every pixel the labels do not need.
    x = fr.geo.width - _LABEL_EDGE
    items = sorted(items, key=lambda item: item[:5])
    placed: list[float] = []
    for want, *_ in items:
        placed.append(want if not placed else max(want, placed[-1] + gap))
    overflow = (placed[-1] - (top + height)) if placed else 0
    if overflow > 0:
        placed = [p - overflow for p in placed]
    fr.out.append('<g class="axk-end-labels">')
    for y, (want, name, colour, reading, full, ends_at, *more) in zip(placed, items, strict=True):
        edge = left + width
        sid = str(more[0]) if more else full
        fr.out.append(of_series(label_link(edge if ends_at is None else min(ends_at, edge), want,
                                           x - label_width(name, reading), y, colour, plot_right=edge)[0], sid))
        fr.out.append(f'<g class="axk-end-label" data-series="{_esc(sid)}">'
                      f'<g text-anchor="end" class="axk-label" data-full="{_esc(full)}">'
                      f'<title>{_esc(full)}: {_esc(reading)}</title>'
                      f'<text x="{x:.1f}" y="{y + 3.5:.1f}" font-size="12" fill="{colour}" '
                      f'font-family="{LABEL_FONT}" font-weight="600">{_esc(name)}'
                      f'<tspan fill="{MUTED}" font-weight="400" dx="{4.5 if name else 0}" font-size="11">'
                      f'{_esc(reading)}</tspan></text></g></g>')
    fr.out.append("</g>")


# ---------------------------------------------------------------------------
# Kinds on axes.
# ---------------------------------------------------------------------------


@dataclass
class _Ctx:
    doc: Mapping[str, Any]
    data: Mapping[str, Any]
    state: us.ResolvedState
    geo: Geometry
    notes: list[str]
    preferred: Mapping[str, str] | None = None
    panel: str | None = None
    readout: dict[str, Any] | None = None
    scene: dict[str, Any] | None = None
    #: The least left gutter this drawing takes: a panel aligned with the ones it shares x with.
    gutter: float = 0.0
    #: The least right gutter, for the same reason: a time panel's labels sit there.
    gutter_right: float = 0.0

    @property
    def title(self) -> str:
        return self.doc.get("title", "")

    @property
    def subtitle(self) -> str:
        return self.doc.get("subtitle", "")

    def series(self) -> list[dict[str, Any]]:
        from .unified_spec import resolve_counterparts

        out = []
        for s in self.data.get("series") or []:
            if self.panel is not None and s.get("panel") not in (None, self.panel):
                continue
            out.append(dict(s))
        # A simulated counterpart is its measured series' hue, dashed and labelled (MVP-03-A3).
        return resolve_counterparts(out)


def _time_readout(ctx: _Ctx, rows: Sequence[tuple[str, str, Sequence[tuple[datetime, float | None]]]],
                  ) -> dict[str, Any]:
    """What a chart over time drew, beside its picture: the stretch of time and each reading.

    ``from`` and ``to`` are the stretch the x axis spans: the window a reader chose, else the
    range the document or its source fixed, else the first and last reading. A page reads them to
    offer its date range on the chart, and the readings to say whether the stretch held any.
    One shape for every kind with a time x axis.
    """
    window = None
    rng = ((ctx.doc.get("axes") or {}).get("x") or {}).get("range")
    if ctx.state.window:
        rng = list(ctx.state.window)
    if rng:
        a, b = _instant(rng[0]), _instant(rng[1])
        if a and b and a < b:
            window = (a, b)
    stamps = [m for _, _, pts in rows for m, v in pts if v is not None]
    return {"from": (window[0] if window else min(stamps)).isoformat() if stamps else "",
            "to": (window[1] if window else max(stamps)).isoformat() if stamps else "",
            "series": [{"name": name, "unit": unit, "points": [[int(m.timestamp() * 1000), v] for m, v in pts]}
                       for name, unit, pts in rows]}


def _held_ranges(ctx: _Ctx, log_units: Sequence[str] = ()) -> dict[str, tuple[float, float]]:
    """The value range a source says its whole stretch spans, by unit (``y_range``).

    A source that draws a stretch in steps (a replay) answers the range of the whole stretch
    with every step, so the value axis is the same at each one and in the picture of the whole.
    Each range is ``[low, high]`` or ``[low, high, least above zero]``; a unit on a log axis
    (*log_units*) starts at the third, and is not held without it.
    """
    out: dict[str, tuple[float, float]] = {}
    held = ctx.data.get("y_range")
    for unit, got in (held.items() if isinstance(held, Mapping) else ()):
        if not isinstance(got, (list, tuple)) or len(got) not in (2, 3) or not all(_is_num(v) for v in got):
            continue
        lo, hi = float(got[0]), float(got[1])
        if str(unit) in log_units:
            if len(got) < 3 or got[2] <= 0:
                continue
            lo = float(got[2])
        if lo <= hi:
            out[str(unit)] = (lo, hi)
    return out


def _asked_ranges(ctx: _Ctx) -> dict[str, tuple[float, float]]:
    """The value range a reader chose for a unit's axis (``y_asked``), by unit: ``[low, high]``.

    The source has already checked it; what is not a range of two numbers in order is left out
    here too, so a document that carries one by hand cannot draw an axis upside down.
    """
    out: dict[str, tuple[float, float]] = {}
    asked = ctx.data.get("y_asked")
    for unit, got in (asked.items() if isinstance(asked, Mapping) else ()):
        if isinstance(got, (list, tuple)) and len(got) == 2 and all(_is_num(v) for v in got) and got[0] < got[1]:
            out[str(unit)] = (float(got[0]), float(got[1]))
    return out


def _timed(s: Mapping[str, Any]) -> list[tuple[datetime, float | None]]:
    """A series' readings that sit at an instant, in order."""
    out = []
    for x, v in zip(s.get("x") or [], s.get("y") or [], strict=False):
        m = _instant(x)
        if m is not None:
            out.append((m, v if _is_num(v) else None))
    return out


def _line_label(s: Mapping[str, Any]) -> str:
    return s["name"] + (s.get("label_suffix") or (" (model)" if s.get("modelled") else ""))


def _xy_points(s: Mapping[str, Any], x_kind: str) -> list[tuple[Any, float | None]]:
    ys = s.get("y") or []
    return list(zip(_xs(s), [v if _is_num(v) else None for v in ys], strict=False))


def _draw_lines(ctx: _Ctx) -> str:
    """line / step / area, on any x axis that is not time-only-line."""
    doc, kind = ctx.doc, ctx.doc["kind"]
    series = ctx.series()
    if not series:
        return _empty(ctx.geo, kind, ctx.title, "no series to draw")
    x_kind = _x_kind(doc, series)
    enc = doc.get("encoding") or {}
    stack = enc.get("stack", "none") if kind == "area" else "none"
    step = kind == "step" or enc.get("curve") == "step"
    colours = _series_colours(series, doc, ctx.preferred, int(ctx.data.get("series_count") or 0))
    categories = None
    if x_kind == "category":
        categories = list(dict.fromkeys(str(x) for s in series for x in _xs(s)))
    # Stacking sums along x, per axis.
    stacked: list[list[tuple[Any, float | None, float]]] = []
    base: dict[Any, float] = {}
    totals: dict[Any, float] = {}
    if stack == "percent":
        for s in series:
            for x, v in _xy_points(s, x_kind):
                if v is not None:
                    totals[x] = totals.get(x, 0.0) + v
    for s in series:
        pts = []
        for x, v in _xy_points(s, x_kind):
            if stack == "none":
                pts.append((x, v, 0.0))
                continue
            if v is not None and stack == "percent":
                v = 100.0 * v / (totals.get(x) or 1.0)
            lo = base.get(x, 0.0)
            hi = lo + (v or 0.0)
            base[x] = hi
            pts.append((x, None if v is None else hi, lo))
        stacked.append(pts)
    y_values: dict[str, list[float]] = {}
    y_units: dict[str, str] = {}
    for s, pts in zip(series, stacked, strict=True):
        axis = s.get("axis", "y")
        y_values.setdefault(axis, []).extend(v for _, v, _ in pts if v is not None)
        if stack != "none":
            y_values[axis].extend(lo for _, _, lo in pts)
        y_units.setdefault(axis, "%" if stack == "percent" else (s.get("unit") or ""))
    zero = kind == "area" and (doc.get("axes") or {}).get("y", {}).get("type") != "log"
    held = _held_ranges(ctx, [u for a, u in y_units.items()
                              if ((doc.get("axes") or {}).get(a) or {}).get("type") == "log"])
    if held and stack == "none":
        axes = dict(doc.get("axes") or {})
        for axis, unit in y_units.items():
            if unit in held and not (axes.get(axis) or {}).get("range"):
                lo, hi = held[unit]
                if zero:
                    lo, hi = min(lo, 0.0), max(hi, 0.0)
                pad = (hi - lo) * 0.06 or abs(hi) * 0.1 or 1.0
                axes[axis] = {**(axes.get(axis) or {}), "range": [lo if zero and lo == 0 else lo - pad, hi + pad]}
        doc = {**doc, "axes": axes}
    # The end-of-line labels, measured before the frame: each series' short name and the reading
    # it will print. The right margin is the widest of them as drawn, the leader and the edge.
    fulls = [_line_label(s) for s in series]
    shorts = short_names(fulls, [s.get("short") or "" for s in series])
    readings: list[str | None] = []
    for s, pts in zip(series, stacked, strict=True):
        live = [v for _, v, _ in pts if v is not None]
        raw = [v for v in (s.get("y") or []) if _is_num(v)]
        span = (max(raw) - min(raw)) if raw else None
        readings.append(_with_unit(raw[-1] if raw else live[-1], s.get("unit") or "", span) if live else None)
    said = [i for i, r in enumerate(readings) if r is not None]
    if len(said) == 1 and series[said[0]]["name"].strip() == (ctx.title or "").strip():
        shorts = [""] * len(series)  # the title names the one line: its label is the reading
    shorts, fitted, label_values = fit_labels(shorts, {i: readings[i] or "" for i in said}, width=ctx.geo.width)
    labelled = [fitted.get(i) for i in range(len(series))]
    widest = max((label_width(shorts[i], fitted[i]) for i in said), default=0.0)
    desc = f"{kind} chart of {', '.join(s['name'] for s in series)}"

    def framed(right: float, key: list[tuple[str, str, str, str]] | None = None) -> _Frame:
        return _frame(doc, ctx.geo, title=ctx.title, subtitle=ctx.subtitle, desc=desc, x_kind=x_kind,
                      x_values=[x for s in series for x in _xs(s)], y_values=y_values, y_units=y_units,
                      zero=zero, right=right, categories=categories, key=key)

    # Laid out once to learn the plot's height, and again with the labels as a key under the
    # title when they would take too much of the width or could not clear each other.
    keyed, right, label_gap = label_plan(len(said), widest, width=ctx.geo.width, plot_h=1e9)
    fr = framed(right)
    if not keyed:
        keyed, right, label_gap = label_plan(len(said), widest, width=ctx.geo.width, plot_h=fr.box[3])
    if keyed:
        fr = framed(right, [(shorts[i], fitted[i], colours[i], fulls[i]) for i in said])
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=False)
    left, top, width, height = fr.box
    measured = any(not s.get("modelled") for s in series)
    labels: list[tuple[float, str, str, str, str, float | None]] = []
    summaries: list[Any] = []
    n_marks = sum(1 for s in series)
    marks = _Marks(n_marks)
    fr.out.append(f'<g class="axk-marks" clip-path="url(#{fr.clip})">')
    for s, pts, colour in zip(series, stacked, colours, strict=True):
        ys = fr.y[s.get("axis", "y")]
        sid = str(s.get("id") or s["name"])
        # Every mark of the series in one group that names it: a page hides one series there.
        fr.out.append(f'<g class="axk-series" data-series="{_esc(sid)}" data-name="{_esc(s["name"])}" '
                      f'data-colour="{colour}">')
        dash = ' stroke-dasharray="5 3.5"' if s.get("modelled") and measured else ""
        runs: list[list[tuple[float, float, float]]] = [[]]
        for x, v, lo in pts:
            px = fr.x(x if x_kind != "category" else str(x))
            py = ys(v) if v is not None else None
            if px is None or py is None:
                if runs[-1]:
                    runs.append([])
                continue
            pb = ys(lo) if stack != "none" else (ys.a if zero else None)
            if pb is None:
                pb = top + height
            runs[-1].append((px, py, pb))
        for run in runs:
            if not run:
                continue
            path: list[str] = []
            for i, (px, py, _) in enumerate(run):
                if i == 0:
                    path.append(f"M{px:.1f},{py:.1f}")
                elif step:
                    path.append(f"H{px:.1f}V{py:.1f}")
                else:
                    path.append(f"L{px:.1f},{py:.1f}")
            if kind == "area":
                back = []
                for i, (px, _, pb) in enumerate(reversed(run)):
                    back.append(f"L{px:.1f},{pb:.1f}" if not step or i == 0 else f"V{pb:.1f}H{px:.1f}")
                fill = "".join(path) + "".join(back) + "Z"
                fr.out.append(f'<path d="{fill}" fill="{colour}" fill-opacity="{0.18 if stack == "none" else 0.55}" stroke="none"/>')
            fr.out.append(f'<path d="{"".join(path)}" fill="none" stroke="{colour}" stroke-width="1.6" '
                          f'stroke-linejoin="round" stroke-linecap="round"{dash}/>')
        live = [(x, v) for x, v, _ in pts if v is not None]
        if live:
            last_x, last_v = live[-1]
            raw = [v for v in (s.get("y") or []) if _is_num(v)]
            span = (max(raw) - min(raw)) if raw else None
            index = len(summaries)
            reading = readings[index] or ""
            py = ys(last_v)
            if py is not None:
                # Where the line ends along the plot. A category has no "before the range ends".
                ends_at = None if x_kind == "category" else fr.x(last_x)
                if labelled[index] is not None:
                    labels.append((py, shorts[index], colour, labelled[index], fulls[index], ends_at, sid))
                if not keyed and labelled[index] is not None and ends_at is not None and left + width - ends_at > LABEL_REACH:
                    fr.out.append(of_series(label_link(ends_at, py, 0.0, py, colour, plot_right=left + width)[1], sid))
            lo_v, hi_v = (min(raw), max(raw)) if raw else (last_v, last_v)
            fr.out.append(marks.el("g", f'class="axk-series" data-series="{_esc(s["name"])}"',
                                   f"{_line_label(s)}: last {reading}; range "
                                   f"{_with_unit(lo_v, s.get('unit') or '', span)} to "
                                   f"{_with_unit(hi_v, s.get('unit') or '', span)}"))
        fr.out.append("</g>")
        summaries.append(s)
    fr.out.append("</g>")
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=True)
    if not keyed:
        _direct_labels(fr, labels, label_gap)
    if x_kind == "time":
        # An area or a step over time says what stretch it drew, as a line does.
        ctx.readout = _time_readout(ctx, [(s["name"], s.get("unit") or "", _timed(s)) for s in series])
        ctx.readout["plot"] = [round(v, 1) for v in fr.box]
        ctx.readout["keyed"] = keyed
        ctx.readout["label_values"] = label_values
        for i, (s, row) in enumerate(zip(series, ctx.readout["series"], strict=True)):
            sc = fr.y[s.get("axis", "y")]
            raw = [v for v in (s.get("y") or []) if _is_num(v)]
            shown = _num(raw[-1], (max(raw) - min(raw))) if raw else ""
            row.update({"scale": {"lo": sc.lo, "hi": sc.hi, "type": "log" if sc.kind == "log" else "linear"},
                        "label": fulls[i], "short": shorts[i],
                        "format": {"divisor": 1.0, "unit": _pretty(s.get("unit") or ""), "places": _places(shown)}})
    return _finish(fr.out, ctx.geo, _footer(fr.out, ctx.geo, ctx.notes, fr.bottom + 4))


def _draw_time_line(ctx: _Ctx) -> str:
    """A line over time: the platform's own time-series renderer, unchanged."""
    doc = ctx.doc
    series = ctx.series()
    if not series:
        return _empty(ctx.geo, "line", ctx.title, "no series to draw")
    rendered: list[Series] = []
    for s in series:
        points = []
        band = []
        ys = s.get("y") or []
        lows, highs = s.get("low") or [], s.get("high") or []
        # A band is a range somebody declared, with numbers in it: both ends finite somewhere.
        carries_band = any(_is_num(lo) and _is_num(hi) for lo, hi in zip(lows, highs, strict=False))
        for i, (x, v) in enumerate(zip(_xs(s), ys, strict=False)):
            m = _instant(x)
            if m is not None:
                points.append((m, v if _is_num(v) else None))
                lo = lows[i] if i < len(lows) else None
                hi = highs[i] if i < len(highs) else None
                band.append((lo if _is_num(lo) else None, hi if _is_num(hi) else None))
        rendered.append(Series(name=s["name"], id=str(s.get("id") or ""), points=points, unit=s.get("unit") or "",
                               band=band if carries_band else [],
                               band_label=str(s.get("band_label") or "") if carries_band else "",
                               modelled=bool(s.get("modelled")), colour=s.get("colour") or "",
                               against=s.get("against") or "",
                               label_suffix=s.get("label_suffix") or "",
                               short=str(s.get("short") or ""),
                               mark="scatter" if (doc.get("encoding") or {}).get("show_points") else "line"))
    # A model is drawn against the one measurement that shares its unit.
    for r in rendered:
        if r.modelled and not r.against:
            partners = [o for o in rendered if not o.modelled and o.unit == r.unit]
            if len(partners) == 1:
                r.against = partners[0].name
    # Every series takes its own colour, in the palette's series order across the whole chart:
    # one series is the default series colour, and a model is the next colour, dashed, never
    # the hue of what it models (unless the chart says ``pair_colour``). The chart's or the
    # person's own colour for a series wins. Several measured series with a unit nobody
    # declared keep the finding grey (chart_colour), and their models follow them.
    measured = [r for r in rendered if not r.modelled]
    named = (doc.get("series_colours") or {}) | dict(ctx.preferred or {})
    pair = _paired(doc)
    if len(measured) <= 1 or all(declared(r.unit) for r in measured):
        takers = [(r, s) for r, s in zip(rendered, series, strict=True) if not (pair and r.modelled)]
        slots = _slots([s for _, s in takers])
        total = int(ctx.data.get("series_count") or 0)
        pal = palettes.series_palette(doc.get("palette"), max([total, *(n + 1 for n in slots)], default=1))
        for (r, _s), slot in zip(takers, slots, strict=True):
            if not r.colour and r.name not in named:
                r.colour = pal[slot % len(pal)]
        by_name = {r.name: r for r in measured}
        for r in rendered:
            if pair and r.modelled and not r.colour and r.against in by_name:
                r.colour = by_name[r.against].colour
    axes = doc.get("axes") or {}
    secondary = next((s.get("unit") or "" for s in series if s.get("axis") == "y2"), "")
    log_units = tuple(u for axis, u in (("y", next((s.get("unit") or "" for s in series if s.get("axis", "y") == "y"), "")),
                                         ("y2", secondary))
                      if (axes.get(axis) or {}).get("type") == "log" and u)
    window = None
    rng = (axes.get("x") or {}).get("range")
    if ctx.state.window:
        rng = list(ctx.state.window)
    if rng:
        a, b = _instant(rng[0]), _instant(rng[1])
        if a and b and a < b:
            window = (a, b)
    layout: dict[str, Any] = {}
    svg = render_svg(
        rendered, title=ctx.title, subtitle=ctx.subtitle, geometry=ctx.geo, layout=layout,
        held_extent=_held_ranges(ctx, log_units) or None,
        asked_extent=_asked_ranges(ctx) or None,
        secondary_unit=secondary, log_units=log_units, display_units=doc.get("display_units"),
        series_colours=doc.get("series_colours"), preferred_colours=ctx.preferred, window=window,
        marks=chart_marks.visible(doc.get("marks"), ctx.state.hidden_layers, ctx.panel),
        divergence=(doc.get("encoding") or {}).get("compare") is True,
        elapsed_from=_instant(ctx.data.get("elapsed_from")) if ctx.data.get("elapsed_from") else None,
        gutters=(ctx.gutter, ctx.gutter_right),
    )
    desc = f"line chart over time of {', '.join(s['name'] for s in series)}"
    tid = f"axk-t-{_uid('line', ctx.title, ctx.geo.width, ctx.geo.height)}"
    head, _, rest = svg.partition(">")
    svg = (f'{head} role="img" aria-labelledby="{tid} {tid}-d" data-kind="line">'
           f'<title id="{tid}">{_esc(ctx.title)}</title><desc id="{tid}-d">{_esc(desc)}</desc>{rest}')
    # One focusable summary per line: its last reading and its range, so a
    # keyboard reaches what the crosshair shows a pointer.
    marks = _Marks(len(rendered))
    summaries = []
    for r in rendered:
        vals = [v for _, v in r.points if v is not None]
        if not vals:
            continue
        span = max(vals) - min(vals)
        summaries.append(marks.el("g", f'class="axk-series-summary" data-series="{_esc(r.name)}"',
                                  f"{r.name}{r.label_suffix or (' (model)' if r.modelled else '')}: last {_with_unit(vals[-1], r.unit, span)}; "
                                  f"range {_with_unit(min(vals), r.unit, span)} to {_with_unit(max(vals), r.unit, span)}"))
    svg = svg[: svg.rfind("</svg>")] + "".join(summaries) + "</svg>"
    ctx.readout = _time_readout(ctx, [(r.name, r.unit, r.points) for r in rendered])
    # Where the plot is and how each series is scaled, named and written: one shape for every
    # kind with a time x axis, so a page can slide the marks and write a label's value itself.
    if layout:
        ctx.readout["plot"], ctx.readout["keyed"] = layout["plot"], layout["keyed"]
        ctx.readout["label_values"] = layout["label_values"]
        if layout.get("divergence"):
            ctx.readout["divergence"] = layout["divergence"]
    for r, row in zip(rendered, ctx.readout["series"], strict=True):
        row.update((layout.get("series") or {}).get(r.name) or {})
        if r.band:
            # The range beside each point, for the crosshair to read out.
            row["band"] = [[lo, hi] for lo, hi in r.band]
            if r.band_label:
                row["band_label"] = r.band_label
    return svg


def _bar_values(ctx: _Ctx, series: list[dict[str, Any]]) -> tuple[list[str], list[list[float | None]]]:
    cats: list[str] = []
    for s in series:
        for x in _xs(s):
            label = _cat_label(x)
            if label not in cats:
                cats.append(label)
    table = []
    for s in series:
        row: dict[str, float | None] = {}
        for x, v in zip(_xs(s), s.get("y") or [], strict=False):
            row[_cat_label(x)] = v if _is_num(v) else None
        table.append([row.get(c) for c in cats])
    return cats, table


def _cat_label(x: Any) -> str:
    m = _instant(x)
    if m is not None and isinstance(x, str) and len(x) <= 10:
        return m.strftime("%b %-d")
    if m is not None:
        return m.strftime("%b %-d %H:%M")
    return str(x)


def _draw_bar(ctx: _Ctx) -> str:
    doc = ctx.doc
    series = ctx.series()
    if not series:
        return _empty(ctx.geo, "bar", ctx.title, "no series to draw")
    enc = doc.get("encoding") or {}
    stack = enc.get("stack", "none")
    horizontal = enc.get("orientation") == "horizontal"
    cats, table = _bar_values(ctx, series)
    if stack == "percent":
        totals = [sum(r[i] or 0.0 for r in table) or 1.0 for i in range(len(cats))]
        table = [[None if v is None else 100.0 * v / totals[i] for i, v in enumerate(r)] for r in table]
    multi = len(series) > 1
    colours = (_series_colours(series, doc, ctx.preferred) if multi
               else _series_colours(series, doc, ctx.preferred))
    if not multi and doc.get("palette"):
        colours = [palettes.series_colour(palettes.categorical(doc.get("palette"))[0])]
    if stack != "none":
        tops = [sum(max(r[i] or 0.0, 0.0) for r in table) for i in range(len(cats))]
        vals = tops + [0.0]
    else:
        vals = [v for r in table for v in r if v is not None] + [0.0]
    unit = "%" if stack == "percent" else (series[0].get("unit") or "")
    legend = [(s["name"], c) for s, c in zip(series, colours, strict=True)] if multi else None
    desc = f"bar chart of {', '.join(s['name'] for s in series)} by category"
    fr = _frame(doc, ctx.geo, title=ctx.title, subtitle=ctx.subtitle, desc=desc, x_kind="category",
                x_values=cats, y_values={"y": vals}, y_units={"y": unit}, zero=True, right=RIGHT_PAD,
                categories=cats, horizontal=horizontal, legend=legend)
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=False)
    ys = fr.y["y"]
    band = fr.x.band
    inner = band * 0.72
    marks = _Marks(len(cats) * len(series))
    show_values = enc.get("labels", len(cats) * (1 if stack != "none" else len(series)) <= 16)
    fr.out.append(f'<g class="axk-marks" clip-path="url(#{fr.clip})">')
    base = [0.0] * len(cats)
    labels_out: list[str] = []
    for si, (s, row, colour) in enumerate(zip(series, table, colours, strict=True)):
        for ci, v in enumerate(row):
            if v is None:
                continue
            centre = fr.x(cats[ci])
            if centre is None:
                continue
            if stack == "none":
                w = inner / len(series)
                off = (si - (len(series) - 1) / 2) * w
                lo, hi = 0.0, v
            else:
                w, off = inner, 0.0
                lo, hi = base[ci], base[ci] + v
                base[ci] = hi
            a, b = ys(lo), ys(hi)
            if a is None or b is None:
                continue
            shown = _with_unit(v, unit if stack == "percent" else (s.get("unit") or ""))
            raw_v = None
            if stack == "percent":
                orig = [rv for rv in (s.get("y") or [])]
                raw_v = orig[ci] if ci < len(orig) else None
            label = f"{s['name']}, {cats[ci]}: {shown}" + (
                f" ({_with_unit(raw_v, s.get('unit') or '')})" if raw_v is not None else "")
            if horizontal:
                x0, x1 = sorted((a, b))
                attrs = (f'x="{x0:.1f}" y="{centre + off - w / 2:.1f}" width="{x1 - x0:.1f}" '
                         f'height="{w * 0.94:.1f}" fill="{colour}" fill-opacity="0.85"')
            else:
                y0, y1 = sorted((a, b))
                attrs = (f'x="{centre + off - w / 2:.1f}" y="{y0:.1f}" width="{w * 0.94:.1f}" '
                         f'height="{y1 - y0:.1f}" fill="{colour}" fill-opacity="0.85"')
            fr.out.append(marks.el("rect", attrs, label))
            if show_values and stack == "none":
                if horizontal:
                    labels_out.append(f'<text x="{max(a, b) + 4:.1f}" y="{centre + off + 4:.1f}" font-size="11" '
                                      f'fill="{MUTED}" font-family="{LABEL_FONT}">{_esc(_num(v))}</text>')
                else:
                    labels_out.append(f'<text x="{centre + off:.1f}" y="{min(a, b) - 4:.1f}" font-size="11" '
                                      f'fill="{MUTED}" text-anchor="middle" font-family="{LABEL_FONT}">{_esc(_num(v))}</text>')
    fr.out.append("</g>")
    fr.out.extend(labels_out)
    # A category with nothing in it is said, not left as an empty band that
    # reads as a drawing fault.
    # A zero is a value and its label already says 0; "none" is for a category with no value at all,
    # or, in a share, one whose parts sum to nothing (there is no share of nothing).
    for ci, cat in enumerate(cats):
        if all(r[ci] is None for r in table) or (stack == "percent" and not any(r[ci] for r in table)):
            centre = fr.x(cat)
            text = "no values in this view"
            if horizontal:
                fr.out.append(f'<text x="{fr.box[0] + 8:.1f}" y="{centre + 4:.1f}" font-size="11" fill="{MUTED}" '
                              f'font-style="italic" font-family="{LABEL_FONT}">{text}</text>')
            else:
                fr.out.append(f'<text x="{centre:.1f}" y="{fr.box[1] + fr.box[3] - 6:.1f}" font-size="11" '
                              f'fill="{MUTED}" font-style="italic" text-anchor="middle" '
                              f'font-family="{LABEL_FONT}">none</text>')
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=True)
    return _finish(fr.out, ctx.geo, _footer(fr.out, ctx.geo, ctx.notes, fr.bottom + 4))


def _bins(values: list[float], asked: int | None) -> list[float]:
    lo, hi = min(values), max(values)
    if lo == hi:
        return [lo - 0.5, hi + 0.5]
    if asked:
        n = asked
    else:
        q = statistics.quantiles(values, n=4) if len(values) >= 4 else [lo, hi]
        iqr = (q[-1] - q[0]) or (hi - lo) / 4
        width = 2 * iqr / (len(values) ** (1 / 3))
        n = int(max(5, min(60, math.ceil((hi - lo) / width)))) if width > 0 else 10
    step = (hi - lo) / n
    return [lo + step * i for i in range(n)] + [hi]


def _within_fences(values: list[float]) -> tuple[float, float] | None:
    """The range the bulk of *values* sits in, or None when nothing sits outside it.

    A few stray readings (a ramp, a fault) must not set the bin range: one reading 340 degrees
    from 2,000 that agree to within 5 puts every bin width past the whole distribution, and
    the histogram becomes one bar. Fences are three interquartile ranges out, wider than the
    box plot's 1.5 so that a real tail is still drawn.
    """
    if len(values) < 8:
        return None
    q1, _, q3 = statistics.quantiles(values, n=4, method="inclusive")
    iqr = q3 - q1
    if iqr <= 0:
        return None
    lo, hi = q1 - 3 * iqr, q3 + 3 * iqr
    if min(values) >= lo and max(values) <= hi:
        return None
    return lo, hi


def _draw_histogram(ctx: _Ctx) -> str:
    doc = ctx.doc
    series = ctx.series()
    values_by = [[v for v in (s.get("y") or []) if _is_num(v)] for s in series]
    pooled = [v for vs in values_by for v in vs]
    if not pooled:
        return _empty(ctx.geo, "histogram", ctx.title, "no readings to bin")
    fences = _within_fences(pooled)
    if fences:
        lo_f, hi_f = fences
        outside = [v for v in pooled if not lo_f <= v <= hi_f]
        values_by = [[v for v in vs if lo_f <= v <= hi_f] for vs in values_by]
        pooled = [v for vs in values_by for v in vs]
        unit0 = series[0].get("unit") or ""
        ctx.notes.append(f"{len(outside)} reading{'s' if len(outside) != 1 else ''} outside the range shown "
                         f"({_with_unit(min(outside), unit0)} to {_with_unit(max(outside), unit0)}) not drawn")
    edges = _bins(pooled, (doc.get("encoding") or {}).get("bins"))
    counts = []
    for vs in values_by:
        c = [0] * (len(edges) - 1)
        for v in vs:
            i = min(len(c) - 1, max(0, int((v - edges[0]) / ((edges[-1] - edges[0]) or 1) * len(c))))
            c[i] += 1
        counts.append(c)
    colours = _series_colours(series, doc, ctx.preferred)
    unit = series[0].get("unit") or ""
    doc2 = dict(doc)
    axes = dict(doc.get("axes") or {})
    axes.setdefault("x", {})
    doc2["axes"] = axes
    legend = [(s["name"], c) for s, c in zip(series, colours, strict=True)] if len(series) > 1 else None
    desc = f"histogram of {', '.join(s['name'] for s in series)}, {len(pooled)} readings"
    fr = _frame(doc2, ctx.geo, title=ctx.title, subtitle=ctx.subtitle, desc=desc, x_kind="linear",
                x_values=[edges[0], edges[-1]], y_values={"y": [0.0] + [n for c in counts for n in c]},
                y_units={"y": "readings"}, zero=True, right=RIGHT_PAD, legend=legend)
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=False)
    ys = fr.y["y"]
    marks = _Marks(sum(len(c) for c in counts))
    span = edges[-1] - edges[0]
    fr.out.append(f'<g class="axk-marks" clip-path="url(#{fr.clip})">')
    for s, c, colour in zip(series, counts, colours, strict=True):
        for i, n in enumerate(c):
            if n == 0:
                continue
            x0, x1 = fr.x(edges[i]), fr.x(edges[i + 1])
            y0, y1 = ys(n), ys(0)
            if None in (x0, x1, y0, y1):
                continue
            label = (f"{s['name']}: {n} reading{'s' if n != 1 else ''} from "
                     f"{_with_unit(edges[i], unit, span)} to {_with_unit(edges[i + 1], unit, span)}")
            fr.out.append(marks.el("rect", f'x="{x0 + 0.5:.1f}" y="{y0:.1f}" width="{max(0.5, x1 - x0 - 1):.1f}" '
                                   f'height="{y1 - y0:.1f}" fill="{colour}" '
                                   f'fill-opacity="{0.85 if len(series) == 1 else 0.5}"', label))
    fr.out.append("</g>")
    # The value's unit, stated under the axis it is drawn along.
    fr.out.append(f'<text x="{fr.box[0] + fr.box[2]:.1f}" y="{fr.box[1] + fr.box[3] + 13.5 * 2.75:.1f}" '
                  f'font-size="11" fill="{MUTED}" text-anchor="end" font-family="{LABEL_FONT}" '
                  f'letter-spacing="0.05em">{_esc(unit_label(_pretty(unit), brief=True))}</text>')
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=True)
    # Below the unit drawn under the axis's right end, never on its line.
    return _finish(fr.out, ctx.geo, _footer(fr.out, ctx.geo, ctx.notes, fr.bottom + 24))


def _quartiles(vs: list[float]) -> tuple[float, float, float, float, float, list[float]]:
    vs = sorted(vs)
    q1, med, q3 = statistics.quantiles(vs, n=4, method="inclusive") if len(vs) > 1 else (vs[0],) * 3
    iqr = q3 - q1
    lo_f, hi_f = q1 - 1.5 * iqr, q3 + 1.5 * iqr
    inside = [v for v in vs if lo_f <= v <= hi_f] or vs
    outliers = [v for v in vs if v < lo_f or v > hi_f]
    return min(inside), q1, med, q3, max(inside), outliers


def _draw_box(ctx: _Ctx) -> str:
    doc = ctx.doc
    series = [s for s in ctx.series() if any(_is_num(v) for v in s.get("y") or [])]
    if not series:
        return _empty(ctx.geo, "box", ctx.title, "no readings to summarise")
    cats = [s["name"] for s in series]
    stats = [_quartiles([v for v in s["y"] if _is_num(v)]) for s in series]
    unit = series[0].get("unit") or ""
    colours = _series_colours(series, doc, ctx.preferred)
    vals = [v for st in stats for v in (st[0], st[4], *st[5])]
    desc = f"box plot of {', '.join(cats)}"
    fr = _frame(doc, ctx.geo, title=ctx.title, subtitle=ctx.subtitle, desc=desc, x_kind="category",
                x_values=cats, y_values={"y": vals}, y_units={"y": unit}, zero=False, right=RIGHT_PAD,
                categories=cats)
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=False)
    ys = fr.y["y"]
    span = (max(vals) - min(vals)) if vals else None
    marks = _Marks(len(series) + sum(len(st[5]) for st in stats))
    w = min(fr.x.band * 0.5, 90)
    fr.out.append(f'<g class="axk-marks" clip-path="url(#{fr.clip})">')
    for s, st, colour in zip(series, stats, colours, strict=True):
        cx = fr.x(s["name"])
        lo, q1, med, q3, hi, outliers = st
        p = {k: ys(v) for k, v in (("lo", lo), ("q1", q1), ("med", med), ("q3", q3), ("hi", hi))}
        n = sum(1 for v in s["y"] if _is_num(v))
        label = (f"{s['name']}: median {_with_unit(med, unit, span)}, quartiles "
                 f"{_with_unit(q1, unit, span)} to {_with_unit(q3, unit, span)}, range "
                 f"{_with_unit(lo, unit, span)} to {_with_unit(hi, unit, span)}, {n} readings")
        fr.out.append(f'<line x1="{cx:.1f}" y1="{p["lo"]:.1f}" x2="{cx:.1f}" y2="{p["q1"]:.1f}" stroke="{colour}" stroke-width="1.4"/>')
        fr.out.append(f'<line x1="{cx:.1f}" y1="{p["q3"]:.1f}" x2="{cx:.1f}" y2="{p["hi"]:.1f}" stroke="{colour}" stroke-width="1.4"/>')
        for k in ("lo", "hi"):
            fr.out.append(f'<line x1="{cx - w / 4:.1f}" y1="{p[k]:.1f}" x2="{cx + w / 4:.1f}" y2="{p[k]:.1f}" stroke="{colour}" stroke-width="1.4"/>')
        fr.out.append(marks.el("rect", f'x="{cx - w / 2:.1f}" y="{p["q3"]:.1f}" width="{w:.1f}" '
                               f'height="{max(1.0, p["q1"] - p["q3"]):.1f}" fill="{colour}" fill-opacity="0.22" '
                               f'stroke="{colour}" stroke-width="1.4"', label))
        fr.out.append(f'<line x1="{cx - w / 2:.1f}" y1="{p["med"]:.1f}" x2="{cx + w / 2:.1f}" y2="{p["med"]:.1f}" '
                      f'stroke="{colour}" stroke-width="2.4"/>')
        for v in outliers[:400]:
            py = ys(v)
            fr.out.append(marks.el("circle", f'cx="{cx:.1f}" cy="{py:.1f}" r="2.4" fill="none" stroke="{colour}"',
                                   f"{s['name']}: outlier {_with_unit(v, unit, span)}"))
    fr.out.append("</g>")
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=True)
    return _finish(fr.out, ctx.geo, _footer(fr.out, ctx.geo, ctx.notes, fr.bottom + 4))


def _fit_line(xs: list[float], ys: list[float]) -> tuple[float, float, float] | None:
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sxx
    icpt = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys) or 1.0
    ss_res = sum((y - (slope * x + icpt)) ** 2 for x, y in zip(xs, ys, strict=True))
    return slope, icpt, 1 - ss_res / ss_tot


#: Room kept between a scatter's outermost point (or error bar) and the frame, as a share of the span.
SCATTER_PAD = 0.06


def _when(x: Any) -> str:
    """A moment as a reader says it: the day, and the time of day when it has one."""
    m = _instant(x)
    if m is None:
        return str(x)
    return m.strftime("%Y-%m-%d" if (m.hour, m.minute, m.second) == (0, 0, 0) else "%Y-%m-%d %H:%M UTC")


def _signed(v: float, digits: int = 3) -> str:
    return f"{v:+.{digits}g}".replace("-", "\u2212")


def _plain(v: float, digits: int = 3) -> str:
    return f"{v:.{digits}g}".replace("-", "\u2212")


def _stats_lines(stats: Any, names: Sequence[str]) -> list[str]:
    """One line per series whose summary the source worked out, saying the figures it asked to show.

    The figures are the source's (a resolver computes them from the rows it read); nothing is
    worked out here. A mean is said with its standard error, which is the plain one unless the
    source says otherwise in a note.
    """
    lines = []
    for e in stats if isinstance(stats, Sequence) and not isinstance(stats, (str, bytes)) else []:
        if not isinstance(e, Mapping) or e.get("series") not in names or not e.get("n"):
            continue
        parts = []
        for key in e.get("show") or ():
            if key == "mean" and _is_num(e.get("mean")):
                of = f" of {e['label']}" if e.get("label") else ""
                se = f" \u00b1 {_plain(e['standard_error'], 2)}" if _is_num(e.get("standard_error")) else ""
                parts.append(f"mean{of} {_signed(e['mean'])}{se}")
            elif key in ("min", "max", "rms") and _is_num(e.get(key)):
                parts.append(f"{key} {_plain(e[key])}")
        if not parts:
            continue
        unit = _pretty(str(e.get("unit") or ""))
        lines.append(f"{e['series']}: {', '.join(parts)}{' ' + unit if unit else ''}, n {e['n']}")
    return lines


def _draw_scatter(ctx: _Ctx) -> str:
    doc = ctx.doc
    series = ctx.series()
    axes = doc.get("axes") or {}
    encoding = doc.get("encoding") or {}
    x_axis, y_axis = axes.get("x") or {}, axes.get("y") or {}
    x_kind = x_axis.get("type") or "linear"
    by_category = x_kind == "category"
    by_time = x_kind == "time"

    def band(s: Mapping[str, Any], lo_key: str, hi_key: str, i: int) -> tuple[float, float] | None:
        """The interval a point reported, or None: no bar is drawn for an unreported one."""
        lows, highs = s.get(lo_key) or [], s.get(hi_key) or []
        lo = lows[i] if i < len(lows) else None
        hi = highs[i] if i < len(highs) else None
        return (float(lo), float(hi)) if _is_num(lo) and _is_num(hi) else None

    # Each point: x, y, its y interval and its x interval.
    points = []
    for s in series:
        kept = []
        for i, (x, y) in enumerate(zip(_xs(s), s.get("y") or [], strict=False)):
            if not _is_num(y) or (x is None if by_category else _instant(x) is None if by_time else not _is_num(x)):
                continue
            kept.append((_cat_label(x) if by_category else x, y, band(s, "low", "high", i),
                         None if by_category or by_time else band(s, "x_low", "x_high", i)))
        points.append(kept)
    if not any(points):
        return _empty(ctx.geo, "scatter", ctx.title, "no pairs to plot")
    colours = _series_colours(series, doc, ctx.preferred)
    if (len(series) > 1 and str(doc.get("palette") or "") not in palettes.CATEGORICAL
            and not all(declared(s.get("unit") or "") for s in series)):
        # Several series of a scatter are groups of one quantity, told apart by colour alone:
        # they take the categorical order the line kinds take (the same function), whether or
        # not the quantity's unit was stated. A declared or preferred colour still wins.
        asked = {s["name"]: s["colour"] for s in series if s.get("colour")}
        asked.update(doc.get("series_colours") or {})
        pal = _category_colours(len(series), doc)
        colours = [palettes.series_colour(asked.get(s["name"]) or (ctx.preferred or {}).get(s["name"]) or pal[i])
                   for i, s in enumerate(series)]
    if encoding.get("colour_by") == "role":
        # Hue says what kind of value a series is: every measured series the order's first
        # colour, every modelled one its second, in every panel and every chart that says so.
        # A series that is neither takes the colours after those two, so it is never read as
        # one of them. The series are told apart by their shapes.
        pal = _category_colours(2 + len(series), doc)
        rest = iter(pal[2:])
        colours = [pal[1] if s.get("modelled") else pal[0] if s.get("role") == "measured" else next(rest)
                   for s in series]
    shaped = any(s.get("shape") for s in series)
    shapes = [str(s.get("shape") or "circle") if shaped else "" for s in series]
    identity = bool(encoding.get("identity")) and x_kind == "linear"
    legend: list[tuple[str, ...]] | None = None
    if len(series) > 1:
        legend = [(s["name"], c, sh) for s, c, sh in zip(series, colours, shapes, strict=True)]
    if identity:
        legend = [*(legend or []), ("equal values", MUTED, "line")]
    desc = f"scatter of {', '.join(s['name'] for s in series)}"
    y_unit = series[0].get("unit") or y_axis.get("unit") or ""
    x_unit = x_axis.get("unit") or ""
    y_title = chart_marks.strip_html(str(y_axis.get("title") or ""))
    x_title = str(x_axis.get("title") or "")
    # Every extent a mark reaches, so an error bar is inside the frame like its point.
    y_reach = [v for p in points for _, y, yb, _ in p for v in (y, *(yb or ()))]
    # And every value a reference line marks: a line that is off the axis says nothing.
    y_reach += [float(m["value"]) for m in chart_marks.visible(doc.get("marks"), ctx.state.hidden_layers, ctx.panel)
                if m.get("type") == "rule" and m.get("axis", "y") == "y" and _is_num(m.get("value"))]
    categories = list(dict.fromkeys(x for p in points for x, *_ in p)) if by_category else None
    frame_doc: Mapping[str, Any] = doc
    if x_title and declared(x_unit):
        # The x axis names its quantity with the unit, as the y axis does.
        x_axis = {**x_axis, "title": f"{x_title} ({_pretty(x_unit)})"}
        frame_doc = {**doc, "axes": {**axes, "x": x_axis}}
    if not by_category and not x_axis.get("range") and x_kind == "linear":
        # Padded here, not in the shared frame: a point on the frame reads as clipped.
        x_reach = [v for p in points for x, _, _, xb in p for v in (x, *(xb or ()))]
        lo, hi = min(x_reach), max(x_reach)
        if encoding.get("equal_axes") and not y_axis.get("range") and (y_axis.get("type") or "linear") == "linear":
            # Both axes over one range, so the line of equal values is the diagonal of what a
            # reader compares and a point's distance from it reads the same along either axis.
            lo, hi = min(lo, *y_reach), max(hi, *y_reach)
            pad = (hi - lo) * SCATTER_PAD or (abs(lo) * 0.1 or 1.0)
            frame_doc = {**frame_doc, "axes": {**axes, "x": {**x_axis, "range": [lo - pad, hi + pad]},
                                               "y": {**y_axis, "range": [lo - pad, hi + pad]}}}
        else:
            pad = (hi - lo) * SCATTER_PAD or (abs(lo) * 0.1 or 1.0)
            frame_doc = {**frame_doc, "axes": {**axes, "x": {**x_axis, "range": [lo - pad, hi + pad]}}}
    if by_time and not x_axis.get("range"):
        span = _padded_span([x for p in points for x, *_ in p])
        if span:
            frame_doc = {**frame_doc, "axes": {**axes, "x": {**x_axis, "range": span}}}
    def framed(geo: Geometry) -> _Frame:
        return _frame(frame_doc, geo, title=ctx.title, subtitle=ctx.subtitle, desc=desc, x_kind=x_kind,
                      x_values=[x for p in points for x, *_ in p], y_values={"y": y_reach},
                      y_units={"y": y_unit}, zero=False, right=RIGHT_PAD, legend=legend, categories=categories,
                      gutter=ctx.gutter)

    fr = framed(ctx.geo)
    if encoding.get("equal_axes") and ((frame_doc.get("axes") or {}).get("y") or {}).get("range"):
        # One range on both axes and one length: the plot is as tall as it is wide (within
        # reason), so the line of equal values is the diagonal a reader expects.
        _, _, plot_w, plot_h = fr.box
        taller = min(plot_w, ctx.geo.width * 1.1) - plot_h
        if abs(taller) > 2:
            ctx.geo = replace(ctx.geo, height=int(ctx.geo.height + taller))
            fr = framed(ctx.geo)
    left, top, width, _ = fr.box
    if y_title:
        # The value axis names its quantity with the unit ("change (cents)"), in place of the
        # unit the frame wrote alone above the axis.
        alone = f'<text x="{left - 10:.1f}" y="{top - 9:.1f}" font-size="11"'
        fr.out[:] = [el for el in fr.out if not el.startswith(alone)]
        fr.out.append(f'<text class="axk-ytitle" x="{ctx.geo.left:.1f}" y="{top - 9:.1f}" font-size="11" '
                      f'fill="{MUTED}"{_quiet(y_unit)} text-anchor="start" font-family="{LABEL_FONT}" '
                      f'letter-spacing="0.05em">'
                      f'{_esc(qualify_unit(y_title, _pretty(y_unit), brief=True) if declared(y_unit) else y_title)}'
                      f'</text>')
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=False)
    ys = fr.y["y"]
    total = sum(len(p) for p in points)
    marks = _Marks(total)
    fr.out.append(f'<g class="axk-marks" clip-path="url(#{fr.clip})">')
    if identity and ys.kind == "linear":
        lo, hi = max(fr.x.lo, ys.lo), min(fr.x.hi, ys.hi)
        a, b = (fr.x(lo), ys(lo)), (fr.x(hi), ys(hi))
        if lo < hi and None not in (*a, *b):
            fr.out.append(f'<line class="axk-identity" x1="{a[0]:.1f}" y1="{a[1]:.1f}" x2="{b[0]:.1f}" '
                          f'y2="{b[1]:.1f}" stroke="{MUTED}" stroke-width="1.2" stroke-dasharray="6 3"/>')
    fit_text = []
    for s, p, colour, shape in zip(series, points, colours, shapes, strict=True):
        r = 2.6 if len(p) < 600 else 1.8
        if shape and len(p) < 600:
            r = 3.6  # a shape is read, not only seen: large enough to tell a square from a diamond
        cap = 3.0 if len(p) < 200 else 0.0
        for x, y, yb, xb in p:
            px, py = fr.x(x), ys(y)
            if px is None or py is None:
                continue
            if not (left - 0.5 <= px <= left + width + 0.5 and top - 0.5 <= py <= top + fr.box[3] + 0.5):
                # Outside the axes' ranges (a box a reader zoomed to): left out, not drawn under
                # the frame, so a mark that cannot be seen is not focused or read out either.
                continue
            at_x = x if by_category else _when(x) if by_time else _with_unit(x, x_unit)
            said = f"{s['name']}: {at_x}, {_with_unit(y, y_unit)}"
            if yb is not None:
                a, b = ys(yb[0]), ys(yb[1])
                if a is not None and b is not None and abs(a - b) >= 0.5:
                    fr.out.append(f'<line class="axk-errbar" x1="{px:.1f}" y1="{a:.1f}" x2="{px:.1f}" y2="{b:.1f}" '
                                  f'stroke="{colour}" stroke-width="1.1" stroke-opacity="0.8"/>')
                    if cap:
                        fr.out.extend(f'<path class="axk-errcap" d="M{px - cap:.1f},{e:.1f} h{cap * 2:.1f}" '
                                      f'stroke="{colour}" stroke-width="1.1" stroke-opacity="0.8"/>' for e in (a, b))
                said += f" ({_with_unit(yb[0], y_unit)} to {_with_unit(yb[1], y_unit)})"
            if xb is not None:
                a, b = fr.x(xb[0]), fr.x(xb[1])
                if a is not None and b is not None and abs(a - b) >= 0.5:
                    fr.out.append(f'<line class="axk-errbar" x1="{a:.1f}" y1="{py:.1f}" x2="{b:.1f}" y2="{py:.1f}" '
                                  f'stroke="{colour}" stroke-width="1.1" stroke-opacity="0.8"/>')
                    if cap:
                        fr.out.extend(f'<path class="axk-errcap" d="M{e:.1f},{py - cap:.1f} v{cap * 2:.1f}" '
                                      f'stroke="{colour}" stroke-width="1.1" stroke-opacity="0.8"/>' for e in (a, b))
            if shape:
                tag, geom = _point(shape, px, py, r)
                fr.out.append(marks.el(tag, f'{geom} data-shape="{shape}" fill="{colour}" fill-opacity="0.55" '
                                            f'stroke="{colour}" stroke-width="1"', said))
                continue
            fr.out.append(marks.el("circle", f'cx="{px:.1f}" cy="{py:.1f}" r="{r}" fill="{colour}" fill-opacity="0.55"',
                                   said))
        if (doc.get("encoding") or {}).get("fit") == "linear" and not by_category:
            fit = _fit_line([x for x, *_ in p], [y for _, y, *_ in p])
            if fit:
                slope, icpt, r2 = fit
                lo, hi = fr.x.lo, fr.x.hi
                a, b = (fr.x(lo), ys(slope * lo + icpt)), (fr.x(hi), ys(slope * hi + icpt))
                if None not in (*a, *b):
                    fr.out.append(f'<line x1="{a[0]:.1f}" y1="{a[1]:.1f}" x2="{b[0]:.1f}" y2="{b[1]:.1f}" '
                                  f'stroke="{INK}" stroke-width="1.4" stroke-dasharray="6 3"/>')
                fit_text.append(f"{_esc(s['name'])}: least-squares fit, slope {_num(slope)} {_esc(_pretty(y_unit))} per "
                                f"{_esc(_pretty(x_unit) or 'unit')}, R² {r2:.3f}")
    fr.out.append("</g>")
    for i, t in enumerate(fit_text):
        fr.out.append(f'<text x="{left + 8:.1f}" y="{top + 14 + i * 15:.1f}" font-size="11" fill="{INK}" '
                      f'font-family="{LABEL_FONT}">{t}</text>')
    if x_unit and not x_axis.get("title"):
        fr.out.append(f'<text x="{left + width:.1f}" y="{fr.box[1] + fr.box[3] + 13.5 * 2.75:.1f}" font-size="11" '
                      f'fill="{MUTED}" text-anchor="end" font-family="{LABEL_FONT}" letter-spacing="0.05em">'
                      f'{_esc(_pretty(x_unit))}</text>')
    _marks_layer(fr, doc, ctx.state.hidden_layers, ctx.panel, over=True)
    at = fr.bottom + (24 if x_unit else 16)
    said_stats = _stats_lines(ctx.data.get("stats"), [s["name"] for s in series])
    for line in said_stats:
        # Under the plot, in the text ink: a summary laid inside the plot would sit on points.
        fr.out.append(f'<text class="axk-stats" x="{left:.1f}" y="{at:.1f}" font-size="11.5" fill="{INK}" '
                      f'font-family="{LABEL_FONT}">{_esc(line)}</text>')
        at += 15.5
    return _finish(fr.out, ctx.geo, _footer(fr.out, ctx.geo, ctx.notes, at + (3 if said_stats else 0)))


def _padded_span(xs: Sequence[Any], pad: float = SCATTER_PAD) -> list[str] | None:
    """The stretch of time *xs* cover with room either side, so no point sits on the frame."""
    moments = [m for m in (_instant(x) for x in xs) if m]
    if not moments:
        return None
    lo, hi = min(moments), max(moments)
    room = timedelta(seconds=(hi - lo).total_seconds() * pad if hi > lo else 3600.0)
    return [(lo - room).isoformat(), (hi + room).isoformat()]


def _draw_heatmap(ctx: _Ctx) -> str:
    doc = ctx.doc
    fld = ctx.data.get("field") or {}
    z = fld.get("z") or []
    vals = [v for row in z for v in row if _is_num(v)]
    if not vals:
        return _empty(ctx.geo, "heatmap", ctx.title, "no values in the field")
    rows, cols = len(z), len(z[0])
    xs = list(fld.get("x") or range(cols))
    ys_ = list(fld.get("y") or range(rows))
    zmin = fld.get("zmin") if _is_num(fld.get("zmin")) else min(vals)
    zmax = fld.get("zmax") if _is_num(fld.get("zmax")) else max(vals)
    cmap = palettes.sequential_name((doc.get("encoding") or {}).get("colormap"))
    unit = fld.get("unit") or ""
    geo = ctx.geo
    out = _root(geo, ctx.title, f"heatmap of {fld.get('name') or 'a field'}, {rows} by {cols}, "
                f"{_with_unit(min(vals), unit)} to {_with_unit(max(vals), unit)}", "heatmap")
    top = _heading(out, geo, ctx.title, ctx.subtitle) + 13.5 * 1.2
    axes = doc.get("axes") or {}
    tick = 11.5
    left = max(48.0, max(len(_num(v)) for v in (ys_[0], ys_[-1]) if _is_num(v)) * tick * 0.62 + 30) \
        if all(_is_num(v) for v in (ys_[0], ys_[-1])) else max(56.0, max(len(_cat_label(v)) for v in ys_) * tick * 0.62 + 18)
    bar_w = 14
    bar_room = 78
    bottom_room = 13.5 * (3.4 if (axes.get("x") or {}).get("title") else 2.1)
    plot_w = geo.width - left - bar_room - 16
    plot_h = geo.height - top - bottom_room
    if (doc.get("encoding") or {}).get("aspect") == "equal":
        cell = min(plot_w / cols, plot_h / rows)
        plot_w, plot_h = cell * cols, cell * rows
    cw, ch = plot_w / cols, plot_h / rows
    total = rows * cols
    marks = _Marks(total)
    span = zmax - zmin or 1.0
    # A cell with no value is hatched, never left as paper: paper reads as the low end of the
    # scale, and "no reading" is not "zero".
    hatch = f"axk-nodata-{_uid('heatmap', ctx.title, rows, cols)}"
    out.append(f'<defs><pattern id="{hatch}" width="6" height="6" patternUnits="userSpaceOnUse" '
               f'patternTransform="rotate(45)"><rect width="6" height="6" fill="{PAPER}"/>'
               f'<line x1="0" y1="0" x2="0" y2="6" stroke="{MUTED}" stroke-width="1.2" stroke-opacity="0.55"/>'
               f'</pattern></defs>')
    out.append('<g class="axk-marks" shape-rendering="crispEdges">')
    for r, row in enumerate(z):
        y = top + plot_h - (r + 1) * ch  # row 0 at the bottom, as y increases upward
        for c, v in enumerate(row):
            if not _is_num(v):
                out.append(f'<rect class="axk-no-data" x="{left + c * cw:.2f}" y="{y:.2f}" width="{cw + 0.05:.2f}" '
                           f'height="{ch + 0.05:.2f}" fill="url(#{hatch})"><title>{_esc(_cat(xs[c]))}, '
                           f'{_esc(_cat(ys_[r]))}: no data</title></rect>')
                continue
            colour = palettes.sequential(cmap, (v - zmin) / span)
            attrs = f'x="{left + c * cw:.2f}" y="{y:.2f}" width="{cw + 0.05:.2f}" height="{ch + 0.05:.2f}" fill="{colour}"'
            if marks.titled:
                label = f"{_cat(xs[c])}, {_cat(ys_[r])}: {_with_unit(v, unit, span)}"
                out.append(marks.el("rect", attrs, label))
            else:
                out.append(f"<rect {attrs}/>")
    out.append("</g>")
    # Values in the cells, for a map small enough to read them (a pin map):
    # light text on the dark end of the scale, dark text on the light end.
    if (doc.get("encoding") or {}).get("labels") and total <= 625 and ch >= 14 and cw >= 28:
        size = 11.0  # the least type a picture carries; a cell too small for it has a tooltip instead
        out.append(f'<g class="axk-cell-labels" font-size="{size:.1f}" text-anchor="middle" aria-hidden="true">')
        for r, row in enumerate(z):
            y = top + plot_h - (r + 0.5) * ch + size * 0.35
            for c, v in enumerate(row):
                if _is_num(v):
                    light = (v - zmin) / span < 0.55
                    out.append(f'<text x="{left + (c + 0.5) * cw:.1f}" y="{y:.1f}" '
                               f'fill="{"#ffffff" if light else "#1a1a1a"}">{_esc(_num(v, span))}</text>')
        out.append("</g>")
    nulls = total - len(vals)
    # Axes: numeric ticks at nice values, placed by index interpolation.
    for axis, values, n, horizontal in (("x", xs, cols, True), ("y", ys_, rows, False)):
        if all(_is_num(v) for v in values) and len(values) > 1:
            lo, hi = float(values[0]), float(values[-1])
            for t in _nice_ticks(min(lo, hi), max(lo, hi)):
                frac = (t - lo) / ((hi - lo) or 1)
                if not -0.001 <= frac <= 1.001:
                    continue
                if horizontal:
                    px = left + (frac * (n - 1) + 0.5) * cw
                    out.append(f'<text x="{px:.1f}" y="{top + plot_h + 13.5 * 1.45:.1f}" font-size="{tick}" '
                               f'fill="{MUTED}" text-anchor="middle">{_esc(_num(t, hi - lo))}</text>')
                else:
                    py = top + plot_h - (frac * (n - 1) + 0.5) * ch
                    out.append(f'<text x="{left - 8:.1f}" y="{py + 4:.1f}" font-size="{tick}" '
                               f'fill="{MUTED}" text-anchor="end">{_esc(_num(t, hi - lo))}</text>')
        elif values:
            # Categories (days, names): every one that fits, thinned evenly so none collide.
            room = cw if horizontal else ch
            need = (max(len(_cat_label(v)) for v in values) * tick * 0.62 + 8) if horizontal else tick * 1.4
            every = max(1, math.ceil(need / max(room, 0.1)))
            for i in range(0, n, every):
                text = _cat_label(values[i])
                if horizontal:
                    px = left + (i + 0.5) * cw
                    out.append(f'<text x="{px:.1f}" y="{top + plot_h + 13.5 * 1.45:.1f}" font-size="{tick}" '
                               f'fill="{MUTED}" text-anchor="middle">{_esc(text)}</text>')
                else:
                    py = top + plot_h - (i + 0.5) * ch
                    out.append(f'<text x="{left - 8:.1f}" y="{py + 4:.1f}" font-size="{tick}" '
                               f'fill="{MUTED}" text-anchor="end">{_esc(text)}</text>')
    xt = chart_marks.strip_html((axes.get("x") or {}).get("title") or "")
    yt = chart_marks.strip_html((axes.get("y") or {}).get("title") or "")
    if xt:
        out.append(f'<text x="{left + plot_w / 2:.1f}" y="{top + plot_h + 13.5 * 2.9:.1f}" font-size="11.5" '
                   f'fill="{MUTED}" text-anchor="middle" font-family="{LABEL_FONT}">{_esc(xt)}</text>')
    if yt:
        out.append(f'<text x="{left - 8:.1f}" y="{top - 8:.1f}" font-size="11" fill="{MUTED}" '
                   f'text-anchor="end" font-family="{LABEL_FONT}" letter-spacing="0.05em">{_esc(yt)}</text>')
    # The colour bar: the scale IS the legend, so it carries the unit.
    bx = left + plot_w + 22
    steps = 48
    for i in range(steps):
        t0 = i / steps
        y = top + plot_h - (i + 1) * plot_h / steps
        out.append(f'<rect x="{bx}" y="{y:.2f}" width="{bar_w}" height="{plot_h / steps + 0.3:.2f}" '
                   f'fill="{palettes.sequential(cmap, t0 + 0.5 / steps)}"/>')
    for t in _nice_ticks(zmin, zmax):
        frac = (t - zmin) / span
        if not -0.001 <= frac <= 1.001:
            continue
        py = top + plot_h - frac * plot_h
        out.append(f'<line x1="{bx + bar_w:.1f}" y1="{py:.1f}" x2="{bx + bar_w + 4:.1f}" y2="{py:.1f}" stroke="{INK}"/>')
        out.append(f'<text x="{bx + bar_w + 7:.1f}" y="{py + 4:.1f}" font-size="11" fill="{MUTED}">{_esc(_num(t, span))}</text>')
    out.append(f'<text x="{bx:.1f}" y="{top - 8:.1f}" font-size="11" fill="{MUTED}"{_quiet(unit)} '
               f'font-family="{LABEL_FONT}" letter-spacing="0.05em">{_esc(unit_label(_pretty(unit), brief=True))}</text>')
    summary = (f"{fld.get('name') or ctx.title}: {rows} by {cols} values from {_with_unit(min(vals), unit, span)} "
               f"to {_with_unit(max(vals), unit, span)}, colour scale {cmap}")
    out.append(f'<rect x="{left:.1f}" y="{top:.1f}" width="{plot_w:.1f}" height="{plot_h:.1f}" fill="none" '
               f'stroke="{RULE}" data-axk-mark="" tabindex="0" aria-label="{_esc(summary)}"><title>{_esc(summary)}</title></rect>')
    notes = list(ctx.notes)
    if nulls:
        notes.append(f"hatched: no data ({nulls} cell{'s' if nulls != 1 else ''}); zero is the scale's low end")
    bottom = top + plot_h + bottom_room
    return _finish(out, geo, _footer(out, geo, notes, bottom + 4))


def _cat(v: Any) -> str:
    return _num(v) if _is_num(v) else str(v)


# ---------------------------------------------------------------------------
# Kinds without axes.
# ---------------------------------------------------------------------------


def _slices(ctx: _Ctx) -> list[tuple[str, float, str]]:
    series = ctx.series()
    if len(series) == 1 and len(series[0].get("y") or []) > 1:
        s = series[0]
        return [(str(x), float(v), s.get("unit") or "") for x, v in zip(_xs(s), s["y"], strict=False)
                if _is_num(v) and v > 0]
    return [(s["name"], float(s["y"][-1]), s.get("unit") or "") for s in series
            if s.get("y") and _is_num(s["y"][-1]) and s["y"][-1] > 0]


def _arc(cx: float, cy: float, r: float, a0: float, a1: float) -> str:
    """An SVG arc path from angle a0 to a1 (radians, clockwise from 12 o'clock)."""
    x0, y0 = cx + r * math.sin(a0), cy - r * math.cos(a0)
    x1, y1 = cx + r * math.sin(a1), cy - r * math.cos(a1)
    large = 1 if (a1 - a0) % (2 * math.pi) > math.pi else 0
    return f"M{x0:.2f},{y0:.2f} A{r:.2f},{r:.2f} 0 {large} 1 {x1:.2f},{y1:.2f}"


def _draw_pie(ctx: _Ctx) -> str:
    doc, geo = ctx.doc, ctx.geo
    kind = doc["kind"]
    slices = _slices(ctx)
    if not slices:
        return _empty(geo, kind, ctx.title, "nothing to divide")
    total = sum(v for _, v, _ in slices)
    unit = slices[0][2]
    hole = (doc.get("encoding") or {}).get("hole", 0.58 if kind == "donut" else 0.0)
    by_status = (doc.get("encoding") or {}).get("colour_by") == "status"
    if by_status:
        colours = [chart_marks.tone(_status(n)[0]) for n, _, _ in slices]
        slices = [(f"{_status(n)[1]} {n}", v, u) for n, v, u in slices]
    else:
        colours = _category_colours(len(slices), doc)
    out = _root(geo, ctx.title, f"{kind} of {len(slices)} parts totalling {_with_unit(total, unit)}", kind)
    top = _heading(out, geo, ctx.title, ctx.subtitle) + 10
    # The key needs room for a name, a value and a share; the pie gives way.
    key_w = 250.0
    r = max(30.0, min((geo.height - top - 18) / 2, geo.width * 0.24, (geo.width - geo.left - 46 - key_w) / 2))
    cx, cy = geo.left + r + 6, top + r
    marks = _Marks(len(slices))
    a = 0.0
    out.append('<g class="axk-marks">')
    for (name, v, _), colour in zip(slices, colours, strict=True):
        sweep = 2 * math.pi * v / total
        b = a + sweep
        pct = 100 * v / total
        label = f"{name}: {_with_unit(v, unit)} ({pct:.1f}%)"
        if len(slices) == 1:
            d = (f"M{cx:.2f},{cy - r:.2f} A{r:.2f},{r:.2f} 0 1 1 {cx - 0.01:.2f},{cy - r:.2f} Z")
        else:
            outer = _arc(cx, cy, r, a, b)
            if hole > 0:
                ri = r * hole
                x1, y1 = cx + ri * math.sin(b), cy - ri * math.cos(b)
                inner_back = _arc(cx, cy, ri, b, a).replace("A", "A", 1)
                x0i, y0i = cx + ri * math.sin(a), cy - ri * math.cos(a)
                large = 1 if sweep > math.pi else 0
                d = (outer + f" L{x1:.2f},{y1:.2f} A{ri:.2f},{ri:.2f} 0 {large} 0 {x0i:.2f},{y0i:.2f} Z")
                del inner_back
            else:
                d = f"M{cx:.2f},{cy:.2f} L" + outer[1:] + " Z"
        out.append(marks.el("path", f'd="{d}" fill="{colour}" stroke="{PAPER}" stroke-width="1.5"', label))
        if pct >= 7 and hole < 0.5:
            mid = (a + b) / 2
            tr = r * (0.62 if hole == 0 else (1 + hole) / 2)
            out.append(f'<text x="{cx + tr * math.sin(mid):.1f}" y="{cy - tr * math.cos(mid) + 4:.1f}" font-size="11" '
                       f'fill="#ffffff" text-anchor="middle" font-family="{LABEL_FONT}" font-weight="600">{pct:.0f}%</text>')
        a = b
    out.append("</g>")
    if hole > 0:
        # The total is drawn inside the hole, so it is compact ("1.88M") and sized to fit it.
        centre = _compact(total)
        room = 2 * r * hole * 0.84
        size = max(11.0, min(r * 0.28, room / (max(len(centre), 1) * 0.6)))
        out.append(f'<text x="{cx:.1f}" y="{cy + 2:.1f}" font-size="{size:.1f}" fill="{INK}" '
                   f'text-anchor="middle" font-weight="600">{_esc(centre)}</text>')
        # "total" and its unit under the number, only as much of it as fits inside the hole.
        caption = f"total {_pretty(unit)}" if declared(unit) else "total"
        if len(caption) * 11 * 0.56 > room:
            caption = "total" if room >= 5 * 11 * 0.56 else ""
        if caption:
            out.append(f'<text x="{cx:.1f}" y="{cy + 2 + max(11.0, size * 0.9):.1f}" font-size="11" fill="{MUTED}" '
                       f'text-anchor="middle" font-family="{LABEL_FONT}">{_esc(caption)}</text>')
    # The key, beside the pie: name, value, share. A pie without numbers asks
    # the reader to compare angles, which is the thing people do worst.
    lx = cx + r + 34
    ly = top + max(8.0, r - len(slices) * 11)
    for i, ((name, v, _), colour) in enumerate(zip(slices, colours, strict=True)):
        y = ly + i * 22
        out.append(f'<rect x="{lx:.1f}" y="{y - 10:.1f}" width="12" height="12" rx="2" fill="{colour}"/>')
        # A count in the key is compact, so a long name keeps its room: 1.88M readings.
        value_text = (f"{_compact(v)} {_pretty(unit)}" if declared(unit) and v == int(v) and v >= 1e5
                      else _with_unit(v, unit))
        value_x = geo.width - 64
        room = max(24.0, value_x - len(value_text) * 12 * 0.56 - 10 - (lx + 18))
        out.append(f'<text x="{lx + 18:.1f}" y="{y:.1f}" font-size="12" fill="{INK}" font-family="{LABEL_FONT}">'
                   f'{_esc(_fit(name, room, 12))}</text>')
        out.append(f'<text x="{value_x:.1f}" y="{y:.1f}" font-size="12" fill="{MUTED}" text-anchor="end">'
                   f'{_esc(value_text)}</text>')
        out.append(f'<text x="{geo.width - 16:.1f}" y="{y:.1f}" font-size="12" fill="{INK}" text-anchor="end" '
                   f'font-weight="600">{100 * v / total:.1f}%</text>')
    bottom = max(cy + r, ly + len(slices) * 22) + 10
    return _finish(out, geo, _footer(out, geo, ctx.notes, bottom + 4))


def _value(ctx: _Ctx) -> dict[str, Any]:
    v = dict(ctx.data.get("value") or {})
    return v


def _rows(ctx: _Ctx) -> list[dict[str, Any]]:
    """Value rows: one ``data.value``, or one per series (its last reading)."""
    if ctx.data.get("value") is not None:
        return [_value(ctx)]
    rows = []
    for s in ctx.series():
        ys = [v for v in s.get("y") or [] if _is_num(v)]
        rows.append({"label": s["name"], "value": ys[-1] if ys else None, "unit": s.get("unit") or "",
                     "min": s.get("low", 0.0), "max": s.get("high"), "trend": s.get("y") or [],
                     "target": None})
    return rows


def _bounds(row: Mapping[str, Any]) -> tuple[float, float]:
    lo = row.get("min") if _is_num(row.get("min")) else 0.0
    hi = row.get("max")
    if not _is_num(hi):
        hi = 100.0 if row.get("unit") in ("%", "percent") else max(1.0, (row.get("value") or 0) * 1.25)
    return float(lo), float(hi)


def _value_colour(row: Mapping[str, Any], doc: Mapping[str, Any], *, limit: bool = False) -> str:
    """The value's hue by what it measures; past a LIMIT (a gauge's), the alarm tone.

    A bullet's or a progress row's target is a goal, and passing a goal is not an alarm: only a
    limit turns the value to the alarm tone, and the gauge says "limit" in words beside it.
    """
    target = row.get("target")
    if limit and _is_num(target) and _is_num(row.get("value")) and row["value"] > target:
        return chart_marks.tone("alarm")
    # A single value is one series: the default series colour, as every single-series kind.
    return palettes.series_colour(str(row.get("colour") or palettes.DEFAULT_SERIES))


def _draw_progress(ctx: _Ctx) -> str:
    doc, geo = ctx.doc, ctx.geo
    rows = _rows(ctx)
    out = _root(geo, ctx.title, f"progress of {len(rows)} value{'s' if len(rows) != 1 else ''}", "progress")
    top = _heading(out, geo, ctx.title, ctx.subtitle) + 10
    marks = _Marks(len(rows))
    bar_h = 12
    pitch = 46
    label_w = max(60.0, min(geo.width * 0.4, max(len(str(r.get("label") or "")) for r in rows) * 12.5 * 0.6 + 16))
    x0 = geo.left + label_w
    w = geo.width - x0 - 112
    for i, row in enumerate(rows):
        y = top + i * pitch + 14
        lo, hi = _bounds(row)
        v = row.get("value")
        unit = row.get("unit") or ""
        frac = 0.0 if not _is_num(v) else max(0.0, min(1.0, (v - lo) / ((hi - lo) or 1)))
        colour = _value_colour(row, doc)
        name = str(row.get("label") or doc.get("title"))
        out.append(f'<text x="{geo.left}" y="{y + 10:.1f}" font-size="12.5" fill="{INK}" font-family="{LABEL_FONT}">'
                   f'{_esc(_fit(name, label_w - 10, 12.5))}</text>')
        out.append(f'<rect x="{x0:.1f}" y="{y:.1f}" width="{w:.1f}" height="{bar_h}" rx="{bar_h / 2}" fill="{TRACK}"/>')
        label = f"{name}: {_with_unit(v, unit)} of {_with_unit(hi, unit)} ({frac * 100:.0f}%)"
        out.append(marks.el("rect", f'x="{x0:.1f}" y="{y:.1f}" width="{max(bar_h, w * frac):.1f}" height="{bar_h}" '
                            f'rx="{bar_h / 2}" fill="{colour}"', label))
        if _is_num(row.get("target")):
            tx = x0 + w * max(0.0, min(1.0, (row["target"] - lo) / ((hi - lo) or 1)))
            out.append(f'<line x1="{tx:.1f}" y1="{y - 4:.1f}" x2="{tx:.1f}" y2="{y + bar_h + 4:.1f}" '
                       f'stroke="{INK}" stroke-width="2"/>')
        # The value against the end of its track, so a bar's length is read in numbers too.
        shown = (f"{frac * 100:.0f}%" if unit in ("%", "percent") or not declared(unit)
                 else f"{_num(v) if _is_num(v) else '—'} of {_with_unit(hi, unit)}")
        out.append(f'<text x="{geo.width - 16:.1f}" y="{y + 10:.1f}" font-size="13" fill="{INK}" text-anchor="end" '
                   f'font-weight="600">{_esc(shown)}</text>')
    bottom = top + len(rows) * pitch
    return _finish(out, geo, _footer(out, geo, ctx.notes, bottom + 4))


def _draw_gauge(ctx: _Ctx) -> str:
    doc, geo = ctx.doc, ctx.geo
    row = _rows(ctx)[0]
    v, unit = row.get("value"), row.get("unit") or ""
    lo, hi = _bounds(row)
    out = _root(geo, ctx.title, f"gauge: {_with_unit(v, unit)} between {_with_unit(lo, unit)} and "
                f"{_with_unit(hi, unit)}", "gauge")
    top = _heading(out, geo, ctx.title, ctx.subtitle) + 6
    r = max(36.0, min((geo.height - top - 30) / 1.25, geo.width / 3.4))
    if _is_num(row.get("target")):
        # The limit's label sits beside the arc, on the side the limit is on: the arc gives way
        # to it rather than the label running off the card ("limit 1.1 MW" read "limit 1.1 f").
        room = geo.width / 2 - (len(f"limit {_with_unit(row['target'], unit)}") * 11 * 0.6 + 12)
        r = max(36.0, min(r, room / 1.25))
    cx, cy = geo.width / 2, top + r + 6
    a0, a1 = -2 * math.pi / 3, 2 * math.pi / 3
    width = max(10.0, r * 0.2)
    out.append(f'<path d="{_arc(cx, cy, r, a0, a1)}" fill="none" stroke="{TRACK}" stroke-width="{width:.1f}" stroke-linecap="round"/>')
    ranges = row.get("ranges") or []
    for i, edge in enumerate(ranges):
        if _is_num(edge) and lo < edge < hi:
            aa = a0 + (a1 - a0) * (edge - lo) / (hi - lo)
            out.append(f'<line x1="{cx + (r - width) * math.sin(aa):.1f}" y1="{cy - (r - width) * math.cos(aa):.1f}" '
                       f'x2="{cx + (r + width) * math.sin(aa):.1f}" y2="{cy - (r + width) * math.cos(aa):.1f}" '
                       f'stroke="{MUTED}" stroke-width="1"/>')
        del i
    frac = 0.0 if not _is_num(v) else max(0.0, min(1.0, (v - lo) / ((hi - lo) or 1)))
    colour = _value_colour(row, doc, limit=True)
    label = f"{row.get('label') or ctx.title}: {_with_unit(v, unit)} ({frac * 100:.0f}% of range)"
    if frac > 0.002:
        out.append(_Marks(1).el("path", f'd="{_arc(cx, cy, r, a0, a0 + (a1 - a0) * frac)}" fill="none" '
                                f'stroke="{colour}" stroke-width="{width:.1f}" stroke-linecap="round"', label))
    target = row.get("target")
    if _is_num(target):
        at = a0 + (a1 - a0) * max(0.0, min(1.0, (target - lo) / ((hi - lo) or 1)))
        out.append(f'<line x1="{cx + (r - width * 0.9) * math.sin(at):.1f}" y1="{cy - (r - width * 0.9) * math.cos(at):.1f}" '
                   f'x2="{cx + (r + width * 0.9) * math.sin(at):.1f}" y2="{cy - (r + width * 0.9) * math.cos(at):.1f}" '
                   f'stroke="{INK}" stroke-width="2.5"/>')
        out.append(f'<text x="{cx + (r + width * 1.5) * math.sin(at):.1f}" y="{cy - (r + width * 1.5) * math.cos(at) + 4:.1f}" '
                   f'font-size="11" fill="{INK}" text-anchor="{"start" if math.sin(at) > 0.1 else ("end" if math.sin(at) < -0.1 else "middle")}" '
                   f'font-family="{LABEL_FONT}">limit {_esc(_with_unit(target, unit))}</text>')
    out.append(f'<text x="{cx:.1f}" y="{cy + r * 0.12:.1f}" font-size="{max(18.0, r * 0.36):.1f}" fill="{INK}" '
               f'text-anchor="middle" font-weight="600" data-axk-mark="" tabindex="0" aria-label="{_esc(label)}">'
               f'{_esc(_num(v) if _is_num(v) else "—")}<title>{_esc(label)}</title></text>')
    # The unit under the number, clear of the number's descent at any size.
    out.append(f'<text x="{cx:.1f}" y="{cy + r * 0.12 + max(18.0, r * 0.36) * 0.25 + 14:.1f}" font-size="12" '
               f'fill="{MUTED}" text-anchor="middle" '
               f'font-family="{LABEL_FONT}">{_esc(_pretty(unit) if declared(unit) else "no unit")}</text>')
    for edge, ang, anchor in ((lo, a0, "middle"), (hi, a1, "middle")):
        out.append(f'<text x="{cx + r * math.sin(ang):.1f}" y="{cy - r * math.cos(ang) + width + 12:.1f}" font-size="11" '
                   f'fill="{MUTED}" text-anchor="{anchor}">{_esc(_num(edge))}</text>')
    # The footer starts below the min and max labels, which sit under the arc's ends.
    bottom = max(cy + r * 0.62 + 16, cy + r * 0.5 + width + 12 + 14)
    return _finish(out, geo, _footer(out, geo, ctx.notes, bottom + 4))


def _spark_path(values: list[Any], x: float, y: float, w: float, h: float,
                at: Sequence[float] | None = None) -> tuple[str, tuple[float, float] | None]:
    """A small line through *values*: evenly spaced, or at the fractions *at* of the width."""
    pts = [(i, v) for i, v in enumerate(values) if _is_num(v)]
    if len(pts) < 2:
        return "", None
    lo, hi = min(v for _, v in pts), max(v for _, v in pts)
    n = max(len(values) - 1, 1)
    d, last = [], None
    prev = None
    for i, v in pts:
        px = x + w * (at[i] if at is not None and i < len(at) else i / n)
        py = y + h - h * ((v - lo) / ((hi - lo) or 1))
        d.append(("M" if prev is None or i != prev + 1 else "L") + f"{px:.1f},{py:.1f}")
        prev, last = i, (px, py)
    return "".join(d), last


def _draw_kpi(ctx: _Ctx) -> str:
    doc, geo = ctx.doc, ctx.geo
    rows = _rows(ctx)
    out = _root(geo, ctx.title, f"{len(rows)} current value{'s' if len(rows) != 1 else ''}", "kpi")
    top = _heading(out, geo, ctx.title if len(rows) > 1 else "", ctx.subtitle if len(rows) > 1 else "")
    n = len(rows)
    cols = min(n, max(1, int(geo.width // 170)))
    tile_w = (geo.width - 2 * 12) / cols
    # A tile with no trend to draw does not keep the room a sparkline needs.
    has_trend = any(sum(1 for t in (r.get("trend") or []) if _is_num(t)) >= 2 for r in rows)
    tile_h = 112 if has_trend else 80
    marks = _Marks(n)
    for i, row in enumerate(rows):
        c, r = i % cols, i // cols
        x = 12 + c * tile_w
        y = top + 6 + r * (tile_h + 8)
        unit = row.get("unit") or ""
        v = row.get("value")
        name = str(row.get("label") or ctx.title)
        colour = _value_colour(row, doc)
        trend = [t for t in row.get("trend") or []]
        delta = row.get("delta")
        live = [t for t in trend if _is_num(t)]
        if delta is None and len(live) >= 2:
            delta = live[-1] - live[0]
        if _is_num(delta) and _is_num(v):
            # A change is given no finer than the value it changes is shown: 95.8, +0.1.
            delta = round(delta, _places(_num(v)))
        label = f"{name}: {_with_unit(v, unit)}" + (f", change {('+' if delta >= 0 else '')}{_with_unit(delta, unit)}"
                                                     if _is_num(delta) else "")
        if c:
            out.append(f'<line x1="{x:.1f}" y1="{y + 6:.1f}" x2="{x:.1f}" y2="{y + tile_h - 10:.1f}" stroke="{RULE}"/>')
        out.append(f'<text x="{x + 12:.1f}" y="{y + 18:.1f}" font-size="12" fill="{MUTED}" '
                   f'font-family="{LABEL_FONT}">{_esc(_fit(name, tile_w - 24, 12))}</text>')
        fmt = row.get("format")
        shown = (fmt.format(v) if isinstance(fmt, str) and _is_num(v) else (_num(v) if _is_num(v) else "—"))
        size = 30 if tile_w > 150 else 24
        out.append(f'<text x="{x + 12:.1f}" y="{y + 54:.1f}" font-size="{size}" fill="{INK}" font-weight="600"'
                   f'{marks.attrs(label)}>{_esc(shown)}<title>{_esc(label)}</title></text>')
        if declared(unit):
            out.append(f'<text x="{x + 14 + len(shown) * size * 0.56:.1f}" y="{y + 54:.1f}" font-size="14" '
                       f'fill="{MUTED}" font-family="{LABEL_FONT}">{_esc(_pretty(unit))}</text>')
        if _is_num(delta):
            arrow = "▲" if delta > 0 else ("▼" if delta < 0 else "■")
            out.append(f'<text x="{x + 12:.1f}" y="{y + 74:.1f}" font-size="11.5" fill="{MUTED}" '
                       f'font-family="{LABEL_FONT}">{arrow} {_esc(("+" if delta > 0 else "") + _with_unit(delta, unit))}'
                       f'{" over the window" if len(live) >= 2 and row.get("delta") is None else ""}</text>')
        d, last = _spark_path(trend, x + 12, y + 82, tile_w - 30, 20)
        if d:
            out.append(f'<path d="{d}" fill="none" stroke="{colour}" stroke-width="1.5" stroke-linejoin="round"/>')
            out.append(f'<circle cx="{last[0]:.1f}" cy="{last[1]:.1f}" r="2.4" fill="{colour}"/>')
    rows_n = (n + cols - 1) // cols
    bottom = top + 6 + rows_n * (tile_h + 8)
    return _finish(out, geo, _footer(out, geo, ctx.notes, bottom + 4))


def _draw_sparkline(ctx: _Ctx) -> str:
    doc, geo = ctx.doc, ctx.geo
    series = ctx.series()
    if not series:
        return _empty(geo, "sparkline", ctx.title, "no series")
    colours = _series_colours(series, doc, ctx.preferred)
    out = _root(geo, ctx.title, f"sparkline of {', '.join(s['name'] for s in series)}", "sparkline")
    top = 6.0
    pitch = (geo.height - 12) / len(series)
    marks = _Marks(len(series))
    # One name column for every row, so every line shares one plot box and one time axis.
    name_w = min(geo.width * 0.3, max(len(s["name"]) for s in series) * 7 + 10)
    plot_x, plot_w = 8 + name_w, geo.width - name_w - 100
    timed = all(len(_timed(s)) == len(s.get("y") or []) and _timed(s) for s in series)
    moments = [m for s in series for m, _ in _timed(s)] if timed else []
    lo, hi = (min(moments), max(moments)) if moments else (None, None)
    names, lines, ends = [], [], []
    for i, (s, colour) in enumerate(zip(series, colours, strict=True)):
        y = top + i * pitch
        ys = [v for v in s.get("y") or [] if _is_num(v)]
        unit = s.get("unit") or ""
        names.append(f'<text x="8" y="{y + pitch / 2 + 4:.1f}" font-size="12" fill="{INK}" font-family="{LABEL_FONT}">'
                     f'{_esc(s["name"])}</text>')
        at = None
        if lo is not None and hi is not None and hi > lo:
            # Placed by its instant, so the row's width is the stretch of time and a gap is a gap.
            at = [(m - lo).total_seconds() / (hi - lo).total_seconds() for m, _ in _timed(s)]
        d, last = _spark_path(s.get("y") or [], plot_x, y + 4, plot_w, pitch - 10, at)
        label = (f"{s['name']}: last {_with_unit(ys[-1], unit)}, low {_with_unit(min(ys), unit)}, high "
                 f"{_with_unit(max(ys), unit)}") if ys else f"{s['name']}: no readings"
        if d:
            lines.append(marks.el("path", f'd="{d}" fill="none" stroke="{colour}" stroke-width="1.5"', label))
            lines.append(f'<circle cx="{last[0]:.1f}" cy="{last[1]:.1f}" r="2.4" fill="{colour}"/>')
        if ys:
            ends.append(f'<g class="axk-label" data-full="{_esc(s["name"])}">'
                        f'<text x="{geo.width - 8:.1f}" y="{y + pitch / 2 + 4:.1f}" font-size="12" fill="{INK}" '
                        f'text-anchor="end" font-weight="600">{_esc(_with_unit(ys[-1], unit))}</text></g>')
    clip = f"axk-plot-{_uid(plot_x, top, plot_w, geo.height, 'sparkline')}"
    out.append(f'<clipPath id="{clip}"><path d="M{plot_x - 3:.1f},0 h{plot_w + 6:.1f} v{geo.height} h-{plot_w + 6:.1f} Z"/></clipPath>')
    out.extend(names)
    out.append(f'<g class="axk-marks" clip-path="url(#{clip})">')
    out.extend(lines)
    out.append("</g>")
    out.append('<g class="axk-end-labels">')
    out.extend(ends)
    out.append("</g>")
    said = f'data-plot="{plot_x:.1f} {top:.1f} {plot_w:.1f} {geo.height - 12:.1f}" '
    if any(_timed(s) for s in series):
        # A sparkline has no axis to read the stretch from, so its readings' instants say it.
        ctx.readout = _time_readout(ctx, [(s["name"], s.get("unit") or "", _timed(s)) for s in series])
        ctx.readout["plot"] = [round(plot_x, 1), top, round(plot_w, 1), round(geo.height - 12, 1)]
        if lo is not None and hi is not None and hi > lo:
            said += f'data-time="{lo.isoformat()} {hi.isoformat()}" '
        for i, (s, row) in enumerate(zip(series, ctx.readout["series"], strict=True)):
            ys = [v for v in s.get("y") or [] if _is_num(v)]
            if ys:
                # Each row is scaled to its own readings, inside its own band of the plot box.
                row.update({"scale": {"lo": min(ys), "hi": max(ys), "type": "linear"},
                            "band": [round(top + i * pitch + 4, 1), round(pitch - 10, 1)],
                            "label": s["name"], "short": s["name"],
                            "format": {"divisor": 1.0, "unit": _pretty(s.get("unit") or ""),
                                       "places": _places(_num(ys[-1]))}})
    out[0] = out[0].replace('font-family="', said + 'font-family="', 1)
    return _finish(out, geo, geo.height - 6)


def _draw_bullet(ctx: _Ctx) -> str:
    doc, geo = ctx.doc, ctx.geo
    rows = _rows(ctx)
    out = _root(geo, ctx.title, f"bullet chart of {len(rows)} value{'s' if len(rows) != 1 else ''}", "bullet")
    top = _heading(out, geo, ctx.title, ctx.subtitle) + 8
    marks = _Marks(len(rows))
    label_w = max(60.0, min(geo.width * 0.3, max(len(str(r.get("label") or ctx.title)) for r in rows) * 7.0 + 14))
    x0 = geo.left + label_w
    w = geo.width - x0 - 30
    for i, row in enumerate(rows):
        y = top + i * 54
        lo, hi = _bounds(row)
        unit = row.get("unit") or ""
        v, target = row.get("value"), row.get("target")
        edges = [lo] + [e for e in (row.get("ranges") or []) if _is_num(e) and lo < e < hi] + [hi]
        for k in range(len(edges) - 1):
            a = x0 + w * (edges[k] - lo) / (hi - lo)
            b = x0 + w * (edges[k + 1] - lo) / (hi - lo)
            shade = 0.34 - 0.1 * k
            out.append(f'<rect x="{a:.1f}" y="{y:.1f}" width="{b - a:.1f}" height="22" fill="{MUTED}" '
                       f'fill-opacity="{max(0.08, shade):.2f}"/>')
        name = str(row.get("label") or ctx.title)
        out.append(f'<text x="{geo.left}" y="{y + 15:.1f}" font-size="12.5" fill="{INK}" font-family="{LABEL_FONT}">'
                   f'{_esc(_fit(name, label_w - 10, 12.5))}</text>')
        if _is_num(v):
            frac = max(0.0, min(1.0, (v - lo) / ((hi - lo) or 1)))
            label = f"{name}: {_with_unit(v, unit)}" + (f" against target {_with_unit(target, unit)}" if _is_num(target) else "")
            out.append(marks.el("rect", f'x="{x0:.1f}" y="{y + 7:.1f}" width="{w * frac:.1f}" height="8" '
                                f'fill="{_value_colour(row, doc)}"', label))
        if _is_num(target):
            tx = x0 + w * max(0.0, min(1.0, (target - lo) / ((hi - lo) or 1)))
            out.append(f'<line x1="{tx:.1f}" y1="{y + 3:.1f}" x2="{tx:.1f}" y2="{y + 19:.1f}" stroke="{INK}" stroke-width="2.5"/>')
        for t in _nice_ticks(lo, hi):
            tx = x0 + w * (t - lo) / ((hi - lo) or 1)
            out.append(f'<text x="{tx:.1f}" y="{y + 36:.1f}" font-size="11" fill="{MUTED}" text-anchor="middle">{_esc(_num(t, hi - lo))}</text>')
    bottom = top + len(rows) * 54
    if declared(rows[0].get("unit") or ""):
        out.append(f'<text x="{geo.width - 30:.1f}" y="{bottom - 4:.1f}" font-size="11" fill="{MUTED}" text-anchor="end" '
                   f'font-family="{LABEL_FONT}">{_esc(unit_label(_pretty(rows[0]["unit"]), brief=True))}</text>')
    return _finish(out, geo, _footer(out, geo, ctx.notes, bottom + 10))


def _state_name(v: Any, levels: Sequence[Any]) -> str:
    if isinstance(v, int | float) and not isinstance(v, bool) and float(v).is_integer() and 0 <= int(v) < len(levels):
        return str(levels[int(v)])
    return _cat(v)


#: A state band's height: a slim strip, so the band reads as a timeline and not as a bar chart.
STATE_LANE = 18.0
#: The room a state's name keeps on either side inside its band. Less room, no name: the
#: span's tooltip still says it.
STATE_LABEL_PAD = 6.0
#: The time axis's text size. A state's name on its band is written at it, never larger.
STATE_TEXT = 11.5
#: The faint fill of an off or idle state: the neutral tone, quiet, so the active stretches lead.
STATE_QUIET_OPACITY = 0.3
#: Words that name an off or idle state wherever it sits in the set, matched whole.
OFF_WORDS = frozenset({"off", "idle", "stopped", "inactive", "standby", "shut down", "shutdown",
                       "closed", "none", "down"})


@dataclass
class _StateRun:
    start: datetime
    end: datetime
    name: str | None
    readings: int = 1


def _state_tones(names: Sequence[str], order: Sequence[str], by_status: bool) -> dict[str, tuple[str, str, str]] | None:
    """Each state's fill, fill opacity and text colour, when the states read as a status.

    They do when the chart asks (``encoding.colour_by = "status"``) or when the states are an
    ordered set (a series' ``levels``, lowest first): the lowest is the off or idle state and is
    quiet, the highest is the active one and is strong, and any between is a transition with a
    tone of its own. A state named by a status word (good, suspect, failed) takes that status's
    tone, and an off word is quiet wherever it sits. Anything else keeps the categorical palette.
    """
    if not by_status and len(order) < 2:
        return None

    def worded(n: str) -> bool:
        return n.strip().lower() in STATUS or n.strip().lower() in OFF_WORDS

    # The states a word does not already place, lowest first. With an off word in the set, the
    # lowest of the rest is not the off state: it is a transition, or the active one.
    rest = [n for n in order if not worded(n)]
    has_off = any(n.strip().lower() in OFF_WORDS for n in [*order, *names])
    out: dict[str, tuple[str, str, str]] = {}
    for n in names:
        key = n.strip().lower()
        if key in STATUS:
            tone = STATUS[key][0]
        elif key in OFF_WORDS:
            tone = "quiet"
        elif n in rest:
            i = rest.index(n)
            tone = "info" if i == len(rest) - 1 else ("quiet" if i == 0 and not has_off else "warn")
        else:
            tone = "info"
        if tone == "quiet":
            out[n] = (chart_marks.tone("neutral"), f"{STATE_QUIET_OPACITY}", INK)
        else:
            out[n] = (chart_marks.tone(tone), "", "#ffffff")
    return out


def _state_runs(pts: Sequence[tuple[datetime, str | None]]) -> tuple[list[_StateRun], int]:
    """A lane's spans, each held from its reading to the next, and how many interruptions merged.

    An interruption one reading long (a corrupt or missing reading) between two stretches of the
    same state is merged into them: it lasted no longer than the readings are apart, and drawn it
    split the band with a seam nobody could read. A longer gap stays a gap.
    """
    runs: list[_StateRun] = []
    for i, (m, name) in enumerate(pts):
        end = pts[i + 1][0] if i + 1 < len(pts) else m
        if end <= m:
            continue
        if runs and runs[-1].name == name and runs[-1].end == m:
            runs[-1].end, runs[-1].readings = end, runs[-1].readings + 1
        else:
            runs.append(_StateRun(m, end, name))
    steps = sorted((b[0] - a[0]).total_seconds() for a, b in zip(pts, pts[1:], strict=False) if b[0] > a[0])
    step = steps[len(steps) // 2] if steps else 0.0
    merged, i = 0, 1
    while i < len(runs) - 1:
        before, run, after = runs[i - 1], runs[i], runs[i + 1]
        if (run.readings == 1 and before.name is not None and before.name == after.name
                and (run.end - run.start).total_seconds() <= 1.5 * step
                and before.end == run.start and run.end == after.start):
            before.end, before.readings = after.end, before.readings + run.readings + after.readings
            del runs[i:i + 2]
            merged += 1
            continue
        i += 1
    return [r for r in runs if r.name is not None], merged


def _duration(seconds: float) -> str:
    """How long a span lasted, as a person says it: 6 h 5 min, 15 min, 40 s, 2 d 3 h."""
    if seconds < 60:
        return f"{round(seconds)} s"
    hours, minutes = divmod(round(seconds / 60), 60)
    if hours >= 48:
        days, hours = divmod(hours, 24)
        return f"{days} d {hours} h" if hours else f"{days} d"
    if hours and minutes:
        return f"{hours} h {minutes} min"
    return f"{hours} h" if hours else f"{minutes} min"


def _draw_state(ctx: _Ctx) -> str:
    """A categorical channel as a slim band of spans over time, each span named where it fits.

    One lane per series. A span lasts from its reading to the next, so a state reads as how long
    it lasted. The names are the states' own (a series' ``levels``, lowest first, when its values
    are indices). A name is written on its band at the axis's size, centred in the part of the
    band that is drawn, only where it fits with room either side; every span's tooltip says its
    state, its start and end and how long it lasted. A key is drawn only when some state on the
    band is too narrow to name, so colour is never the only way to tell two states apart.

    A page slides and narrows the data with one transform on ``axk-marks``. The names move with
    their bands, so they are in that group, and each is marked ``data-upright`` and anchored at
    its own centre: the page scales it back about that point, as it keeps a lone dot round, so a
    name is never stretched.
    """
    series = [s for s in ctx.series() if _xs(s)]
    if not series:
        return _empty(ctx.geo, "state", ctx.title, "no readings to draw")
    geo = ctx.geo
    enc = ctx.doc.get("encoding") if isinstance(ctx.doc.get("encoding"), Mapping) else {}
    declared_order = [str(n) for n in (enc.get("states") or [])]
    names: list[str] = []
    order: list[str] = []
    lanes: list[tuple[str, list[tuple[datetime, str | None]]]] = []
    for s in series:
        levels = list(s.get("levels") or [])
        if len(levels) > len(order):
            order = [str(n) for n in levels]
        pts = []
        for x, y in zip(_xs(s), s.get("y") or [], strict=False):
            m = _instant(x)
            if m is None:
                continue
            name = None if y is None else _state_name(y, levels)
            pts.append((m, name))
        for n in [*levels, *(n for _, n in pts if n is not None)]:
            if str(n) not in names:
                names.append(str(n))
        lanes.append((str(s.get("name") or ""), pts))
    order = order or declared_order
    tones = _state_tones(names, order, enc.get("colour_by") == "status")
    if tones is None:
        tones = {n: (c, "", "#ffffff") for n, c in zip(names, _category_colours(len(names), ctx.doc), strict=True)}
    moments = [m for _, pts in lanes for m, _ in pts]
    lo, hi = min(moments), max(moments)
    rng = (ctx.doc.get("axes") or {}).get("x", {}).get("range") if isinstance(ctx.doc.get("axes"), Mapping) else None
    if rng:
        lo, hi = _instant(rng[0]) or lo, _instant(rng[1]) or hi
    if hi <= lo:
        hi = datetime.fromtimestamp(lo.timestamp() + 1, UTC)
    # Times are written on the axis's own clock; a band longer than a day dates them.
    clock = lo.tzinfo or UTC
    when = "%H:%M" if (hi - lo).total_seconds() <= 86400 else "%d %b %H:%M"
    # No value axis: the gutter is the floor, and the title begins where the lanes do.
    show_names = len(lanes) > 1
    left = float(GUTTER_FLOOR)
    geo = replace(geo, left=int(left))
    if show_names:
        left = max(left, max(len(n) for n, _ in lanes) * STATE_TEXT * 0.56 + 18)
    right = geo.width - RIGHT_PAD
    xs = _Scale("time", lo, hi, left, right)
    # Each lane's spans, and where each one's name fits, before anything is placed: the key is
    # drawn only when a state on the band could not be named on it.
    laid: list[tuple[str, list[tuple[_StateRun, float, float, float | None]]]] = []
    merged = 0
    named: set[str] = set()
    for lane_name, pts in lanes:
        runs, joined = _state_runs(pts)
        merged += joined
        row = []
        for r in runs:
            xa, xb = xs(r.start) or left, xs(r.end) or right
            a, b = max(xa, left), min(xb, right)
            text = _state_text(r.name or "")
            centre = (a + b) / 2 if b - a >= len(text) * STATE_TEXT * 0.6 + 2 * STATE_LABEL_PAD else None
            if centre is not None:
                named.add(r.name or "")
            row.append((r, xa, xb, centre))
        laid.append((lane_name, row))
    shown = [n for n in names if any(r.name == n for _, row in laid for r, *_ in row)]
    out = _root(geo, ctx.title, f"states over time: {', '.join(shown or names)}", "state")
    top = _heading(out, geo, ctx.title, ctx.subtitle)
    if any(n not in named for n in shown):
        top = _legend(out, geo, [(n, tones[n][0]) for n in shown], top + 4)
    top += 10
    lane_h, gap = STATE_LANE, 8.0
    marks = _Marks(sum(len(row) for _, row in laid))
    y = top
    spans: list[str] = []
    for lane_name, row in laid:
        if show_names:
            out.append(f'<text x="{left - 8:.1f}" y="{y + lane_h / 2 + 4:.1f}" font-size="{STATE_TEXT}" fill="{MUTED}" '
                       f'text-anchor="end" font-family="{LABEL_FONT}">{_esc(lane_name)}</text>')
        out.append(f'<rect x="{left:.1f}" y="{y:.1f}" width="{right - left:.1f}" height="{lane_h}" fill="{TRACK}" rx="2"/>')
        for r, xa, xb, centre in row:
            name = r.name or ""
            fill, opacity, ink = tones[name]
            w = max(0.5, xb - xa)
            a, b = r.start.astimezone(clock), r.end.astimezone(clock)
            tip = f"{name} · {a.strftime(when)}–{b.strftime(when)} · {_duration((r.end - r.start).total_seconds())}"
            spans.append(marks.el("rect", f'x="{xa:.1f}" y="{y:.1f}" width="{w:.1f}" height="{lane_h}" '
                                  f'fill="{fill}"' + (f' fill-opacity="{opacity}"' if opacity else ""), tip))
            if centre is not None:
                spans.append(f'<text class="axk-state-label" x="{centre:.1f}" y="{y + lane_h / 2 + STATE_TEXT * 0.35:.1f}" '
                             f'font-size="{STATE_TEXT}" fill="{ink}" font-family="{LABEL_FONT}" font-weight="600" '
                             f'text-anchor="middle" data-upright="" aria-hidden="true" pointer-events="none">'
                             f'{_esc(_state_text(name))}</text>')
        y += lane_h + gap
    # The spans are the data layer, clipped to the lanes and apart from the tracks, the lane
    # names and the axis, as the marks of a line are: a page slides them and the ticks together.
    clip = f"axk-plot-{_uid(left, top, right - left, y - top, 'state')}"
    out.append(f'<clipPath id="{clip}"><path d="M{left:.1f},{top:.1f} h{right - left:.1f} v{y - gap - top:.1f} '
               f'h-{right - left:.1f} Z"/></clipPath>')
    out.append(f'<g class="axk-marks" clip-path="url(#{clip})">')
    out.extend(spans)
    out.append("</g>")
    out[0] = out[0].replace('font-family="', f'data-plot="{left:.1f} {top:.1f} {right - left:.1f} {y - gap - top:.1f}" '
                            f'data-time="{lo.isoformat()} {hi.isoformat()}" font-family="', 1)
    axis_y = y - gap + 6
    out.append(f'<line x1="{left:.1f}" y1="{axis_y:.1f}" x2="{right:.1f}" y2="{axis_y:.1f}" stroke="{INK}" stroke-width="1.1"/>')
    tick_px = STATE_TEXT
    kept: list[tuple[float, str]] = []
    ticks = [(p, t) for p, t in xs.ticks() if p is not None and left - 1 <= p <= right + 1]
    need = max((len(t) for _, t in ticks), default=4) * tick_px * 0.62 + tick_px * 1.6
    for p, t in ticks:
        if not kept or p - kept[-1][0] >= need:
            kept.append((p, t))
    out.append('<g class="axk-xticks">')
    for p, t in kept:
        anchor = "start" if p <= left + 1 else ("end" if p >= right - 1 else "middle")
        out.append(f'<line x1="{p:.1f}" y1="{axis_y:.1f}" x2="{p:.1f}" y2="{axis_y + 4:.1f}" stroke="{INK}"/>')
        out.append(f'<text x="{p:.1f}" y="{axis_y + 17:.1f}" font-size="{tick_px}" fill="{MUTED}" '
                   f'text-anchor="{anchor}">{_esc(t)}</text>')
    out.append("</g>")
    # What the strip drew, beside it: the stretch and each lane's states at their instants.
    ctx.readout = {"from": lo.isoformat(), "to": hi.isoformat(), "series": [],
                   "plot": [round(left, 1), round(top, 1), round(right - left, 1), round(y - gap - top, 1)],
                   "states": [{"name": n, "points": [[int(m.timestamp() * 1000), v] for m, v in pts]}
                              for n, pts in lanes]}
    if merged:
        ctx.notes.append(f"{merged} interruption{'' if merged == 1 else 's'} of a single reading "
                         "merged into the surrounding state")
    return _finish(out, geo, _footer(out, geo, ctx.notes, axis_y + 36))


def _state_text(name: str) -> str:
    """A state's name as its band writes it: a status word carries its glyph (DC-11)."""
    tone, glyph = _status(name)
    return f"{glyph} {name}" if tone != "neutral" else name



# ---------------------------------------------------------------------------
# Flame and icicle.
# ---------------------------------------------------------------------------

#: Row height and label size of a flame graph, at screen scale.
FLAME_ROW = 18.0


def _flame_colour(frame_name: str, category: str | None, by: str, categories: list[str],
                  doc: Mapping[str, Any]) -> str:
    """Category colour, or a colour fixed by the frame's NAME: never random, so
    the same function is the same colour in every render and every profile."""
    if by == "category" and category is not None and category in categories:
        pal = palettes.categorical(doc.get("palette"))
        return palettes.series_colour(pal[categories.index(category) % len(pal)])
    if by == "category":
        # A frame of no category (the root, a caller above every category) is the neutral track,
        # not a warm hue that would read as one more category.
        return TRACK
    pal = palettes.FLAME
    return pal[zlib.crc32(frame_name.encode("utf-8")) % len(pal)]


def _draw_flame(ctx: _Ctx) -> str:
    from . import flame_data as fd

    doc, geo = ctx.doc, ctx.geo
    tree = ctx.data.get("tree") or {}
    unit = str(tree.get("unit") or "")
    enc = {**(doc.get("encoding") or {}), **ctx.state.encoding}
    direction = enc.get("direction", "flame")
    root = fd.read(tree)
    if enc.get("invert"):
        root = fd.invert(root)
    top, ancestors = fd.subtree(root, ctx.state.zoom)
    total = root.value or 1.0
    controls = doc.get("controls") or []
    zoom_id = next((c["id"] for c in controls if c["bind"]["to"] == "zoom"), None)

    out = _root(geo, ctx.title, f"{'icicle' if direction == 'icicle' else 'flame'} graph of {root.count()} frames, "
                f"{_with_unit(root.value, unit)} in all", "flame")
    y = _heading(out, geo, ctx.title, ctx.subtitle)
    left, width = 12.0, geo.width - 24.0
    # The breadcrumb: where the zoom is, and each step back up is a click.
    chain = [*ancestors, top] if top is not root else [root]
    names = [n.name for n in chain]
    crumbs = [(";".join(names[1:k + 1]), node.name) for k, node in enumerate(chain)]
    x = left
    y += 4
    out.append('<g class="axk-breadcrumb" font-size="12">')
    for i, (path, name) in enumerate(crumbs):
        last = i == len(crumbs) - 1
        label = name if i else (f"{name} (reset zoom)" if len(crumbs) > 1 else name)
        attrs = (f' data-axk-control="{_esc(zoom_id)}" data-axk-value="{_esc(path)}" tabindex="0" role="button" '
                 f'aria-label="{_esc("Zoom to " + name if i else "Reset zoom")}"' if zoom_id and not last else "")
        weight = ' font-weight="600"' if last else ""
        out.append(f'<text x="{x:.1f}" y="{y + 10:.1f}" fill="{INK if last else MUTED}" font-family="{LABEL_FONT}"'
                   f'{weight}{attrs}>{_esc(label)}</text>')
        x += len(label) * 12 * 0.56 + 8
        if not last:
            out.append(f'<text x="{x:.1f}" y="{y + 10:.1f}" fill="{MUTED}" font-family="{LABEL_FONT}">›</text>')
            x += 14
    out.append("</g>")
    y += 18
    hits, match = fd.search(root, ctx.state.search)
    status = []
    if ctx.state.search:
        status.append(f"{match.count} {'frame matches' if match.count == 1 else 'frames match'} \u201c{ctx.state.search}\u201d: "
                      f"{100 * match.value / total:.1f}% of the total")
    if enc.get("invert"):
        status.append("inverted: each frame's callers are above it")
    if status:
        out.append(f'<text x="{left:.1f}" y="{y + 10:.1f}" font-size="11.5" fill="{INK}" font-family="{LABEL_FONT}" '
                   f'role="status">{_esc("  ·  ".join(status))}</text>')
        y += 18
    frames, folded = fd.layout(top, width_px=width, min_px=1.0, ancestors=ancestors)
    depth = max((f.depth for f in frames), default=0) + 1
    plot_top = y + 4
    plot_h = depth * FLAME_ROW

    def row_y(d: int) -> float:
        return plot_top + d * FLAME_ROW if direction == "icicle" else plot_top + plot_h - (d + 1) * FLAME_ROW

    categories = sorted({f.node.category for f in frames if f.node is not None and f.node.category})
    by = enc.get("colour_by", "category" if categories else "name")
    order = sorted(range(len(frames)), key=lambda i: -frames[i].value)
    focusable = set(order[:FOCUSABLE_MAX])
    titled = len(frames) <= TITLED_MAX
    searching = bool(ctx.state.search)
    out.append(f'<g class="axk-marks" font-size="11" font-family="{LABEL_FONT}">')
    n_anc = len(ancestors)
    for i, f in enumerate(frames):
        fx = left + f.x * width
        fw = max(f.w * width, 1.0)
        fy = row_y(f.depth)
        is_anc = f.depth < n_anc
        if f.node is None:
            fill = MUTED
        elif is_anc:
            fill = TRACK
        else:
            fill = _flame_colour(f.name, f.node.category, by, categories, doc)
        hit = f.node is not None and id(f.node) in hits
        opacity = "1" if not searching or hit or is_anc else "0.32"
        pct_total = 100 * f.value / total
        pct_parent = 100 * f.value / (f.parent_value or f.value or 1.0)
        label = (f"{f.name}: {_with_unit(f.value, unit)}, {pct_total:.1f}% of total, {pct_parent:.1f}% of its caller"
                 + (f" ({f.merged} frames too narrow to draw)" if f.merged else ""))
        attrs = 'data-axk-mark=""'
        if i in focusable:
            attrs += f' tabindex="0" aria-label="{_esc(label)}"'
        if zoom_id and f.node is not None and f.node is not top:
            attrs += f' data-axk-control="{_esc(zoom_id)}" data-axk-value="{_esc(";".join(f.path))}"'
        out.append(f'<g {attrs} opacity="{opacity}">')
        stroke = f' stroke="{INK}" stroke-width="1.5"' if hit else f' stroke="{PAPER}" stroke-width="0.5"'
        out.append(f'<rect x="{fx:.2f}" y="{fy:.1f}" width="{fw:.2f}" height="{FLAME_ROW - 1:.1f}" rx="1.5" '
                   f'fill="{fill}"{stroke}/>')
        room = int((fw - 6) / (11 * 0.56))
        if room >= 3:
            text = f.name if len(f.name) <= room else f.name[: room - 1] + "…"
            ink = INK if is_anc or fill == TRACK else "#1a1a1a"
            out.append(f'<text x="{fx + 3:.2f}" y="{fy + FLAME_ROW - 5.5:.1f}" fill="{ink}">{_esc(text)}</text>')
        if titled:
            out.append(f"<title>{_esc(label)}</title>")
        out.append("</g>")
    out.append("</g>")
    notes = ctx.notes
    if folded:
        notes.append(f"{folded} frame{'s' if folded != 1 else ''} narrower than a pixel folded into "
                     f"\u201c{fd.OTHER}\u201d slivers; zoom in to see them")
    bottom = plot_top + plot_h + 10
    return _finish(out, geo, _footer(out, geo, notes, bottom + 6))


# ---------------------------------------------------------------------------
# 3D: chrome and a static projection here; the live scene is vtk.js in the
# browser, drawn into the box this marks, from the payload this resolves.
# ---------------------------------------------------------------------------

SCENE_KINDS = frozenset({"mesh3d", "surface", "scatter3d", "volume"})


def _shade(colour: str, factor: float) -> str:
    c = colour.lstrip("#")
    r, g, b = (int(c[i:i + 2], 16) for i in (0, 2, 4))
    return "#%02x%02x%02x" % (int(r * factor), int(g * factor), int(b * factor))


def _draw_scene(ctx: _Ctx) -> str:
    from . import scene_data as sd

    doc, geo = ctx.doc, ctx.geo
    raw = ctx.data.get("scene") or {}
    enc = {**(doc.get("encoding") or {}), **ctx.state.encoding}
    if doc["kind"] == "volume" and "grid" in raw:
        scene = sd.volume_slice(raw["grid"], axis=enc.get("slice_axis", "z"),
                                at=enc.get("slice_at"), length_unit=str(raw.get("length_unit") or ""))
        if enc.get("iso") is not None:
            ctx.notes.append("isosurfaces are drawn in the 3D view; this static view shows the slice")
    else:
        scene = sd.read(raw)
    # A surface's height is often tiny beside its extent (a shape of 0..1 over
    # tens of centimetres): drawn at true scale it is flat, and its quads read
    # as stacked bands. "auto" (Plotly's default too) scales height to half
    # the larger extent and says by how much; "data" keeps true scale.
    if doc["kind"] == "surface" and enc.get("aspect", "auto") == "auto" and scene.points:
        xs_ = [p[0] for p in scene.points]
        ys_ = [p[1] for p in scene.points]
        zs_ = [p[2] for p in scene.points]
        zspan = max(zs_) - min(zs_)
        extent = max(max(xs_) - min(xs_), max(ys_) - min(ys_))
        if zspan > 0 and extent > 0:
            factor = 0.5 * extent / zspan
            if not 0.67 <= factor <= 1.5:
                z0 = min(zs_)
                scene.points = [(p[0], p[1], z0 + (p[2] - z0) * factor) for p in scene.points]
                ctx.notes.append(f"height drawn at {_num(factor)}x its scale to show the shape")
    names = list(scene.scalars)
    scalar = enc.get("scalar") if enc.get("scalar") in scene.scalars else (names[0] if names else None)
    unit, assoc, values = scene.scalars.get(scalar, ("", "cell", []))
    if doc["kind"] == "volume":
        unit = unit or str((raw.get("scalars") or {}).get(next(iter(raw.get("scalars") or {}), ""), {}).get("unit") or "")
    cmap = palettes.sequential_name(enc.get("colormap"))
    stops_light = palettes.scene_stops(cmap, "light")
    stops_dark = palettes.scene_stops(cmap, "dark")

    def scene_colour(t: float, factor: float = 1.0) -> str:
        """light-dark() of the same value on each theme's part of the scale."""
        a = _shade(palettes.sample(stops_light, t), factor)
        b = _shade(palettes.sample(stops_dark, t), min(1.0, factor + 0.15))
        return a if a == b else f"light-dark({a},{b})"

    finite = [v for v in values if v is not None]
    lo, hi = (min(finite), max(finite)) if finite else (0.0, 1.0)
    span = (hi - lo) or 1.0
    keep = sd.cut(scene, axis=enc.get("slice_axis", "z") if enc.get("cutaway") else None,
                  at=enc.get("slice_at") if enc.get("cutaway") else None, planes=enc.get("clip") or ())
    offsets = sd.explode(scene, float(enc.get("explode") or 0))
    az, el = sd.camera_of(enc.get("camera", "iso"))

    def cell_value(ci: int) -> float | None:
        if not values:
            return None
        if assoc == "cell":
            return values[ci]
        vs = [values[i] for i in scene.cells[ci] if values[i] is not None]
        return sum(vs) / len(vs) if vs else None

    out = _root(geo, ctx.title, f"3D {doc['kind']} of {len(scene.cells)} "
                f"{'points' if scene.markers else 'cells'}" + (f", coloured by {scalar}" if scalar else ""), doc["kind"])
    top = _heading(out, geo, ctx.title, ctx.subtitle) + 8
    bar_room = 86 if scalar else 0
    box = (16.0, top, geo.width - 32.0 - bar_room, max(160.0, geo.height - top - 30))
    bx, by, bw, bh = box

    # Project, fit to the box, paint far to near.
    polys = []
    for ci in keep:
        off = offsets.get(ci, (0.0, 0.0, 0.0))
        pts3 = [tuple(scene.points[i][k] + off[k] for k in range(3)) for i in scene.cells[ci]]
        proj = [sd.project(p, az, el) for p in pts3]
        polys.append((sum(p[2] for p in proj) / len(proj), ci, proj, pts3))
    xs = [p[0] for _, _, pr, _ in polys for p in pr] or [0.0, 1.0]
    ys = [p[1] for _, _, pr, _ in polys for p in pr] or [0.0, 1.0]
    zoom = float((enc.get("camera") or {}).get("zoom", 1.0)) if isinstance(enc.get("camera"), Mapping) else 1.0
    scale = min(bw / ((max(xs) - min(xs)) or 1.0), bh / ((max(ys) - min(ys)) or 1.0)) * 0.92 * zoom
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2

    def to_px(p: tuple[float, float, float]) -> tuple[float, float]:
        return bx + bw / 2 + (p[0] - cx) * scale, by + bh / 2 - (p[1] - cy) * scale

    polys.sort(key=lambda t: t[0])
    opacity = float(enc.get("opacity", 1.0))
    edges = bool(enc.get("edges"))
    els = scene.elements
    focus_by_el = els is not None and len(set(els)) <= FOCUSABLE_MAX
    groups: dict[str, list[str]] = {}
    el_values: dict[str, list[float]] = {}
    out.append(f'<rect class="axk-scene" x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh:.1f}" fill="none" '
               f'data-axk-scene="{bx:.1f} {by:.1f} {bw:.1f} {bh:.1f}"/>')
    out.append(f'<g class="axk-scene-fallback" opacity="{opacity:g}">')
    loose: list[str] = []
    for _, ci, proj, pts3 in polys:
        v = cell_value(ci)
        light = sd.normal_light(pts3, az, el) if not scene.markers else 1.0
        fill = scene_colour((v - lo) / span, light) if v is not None else "#9aa3ad"
        if scene.markers:
            x, y = to_px(proj[0])
            svg = f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3" style="fill:{fill}"/>'
        else:
            d = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in (to_px(p) for p in proj)) + "Z"
            stroke = f' stroke="{RULE}" stroke-width="0.4"' if edges else f' style="stroke:{fill}" stroke-width="0.3"'
            svg = f'<path d="{d}" style="fill:{fill}"{stroke}/>'
        if focus_by_el and els is not None:
            groups.setdefault(els[ci], []).append(svg)
            if v is not None:
                el_values.setdefault(els[ci], []).append(v)
        else:
            loose.append(svg)
    out.extend(loose)
    for el_id, parts in groups.items():
        vs = el_values.get(el_id) or []
        mean = sum(vs) / len(vs) if vs else None
        label = f"{el_id}: {_with_unit(mean, unit, span) if mean is not None else 'no value'}" + (
            f" ({scalar})" if scalar else "")
        out.append(f'<g data-axk-mark="" tabindex="0" aria-label="{_esc(label)}"><title>{_esc(label)}</title>'
                   + "".join(parts) + "</g>")
    out.append("</g>")
    if not focus_by_el:
        summary = (f"{ctx.title}: {len(keep)} of {len(scene.cells)} {'points' if scene.markers else 'cells'} shown"
                   + (f", {scalar} from {_with_unit(lo, unit, span)} to {_with_unit(hi, unit, span)}" if scalar else ""))
        out.append(f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh:.1f}" fill="none" data-axk-mark="" '
                   f'tabindex="0" aria-label="{_esc(summary)}"><title>{_esc(summary)}</title></rect>')
    if scalar:
        cbx = bx + bw + 30
        steps = 48
        for i in range(steps):
            y = by + bh - (i + 1) * bh / steps
            out.append(f'<rect x="{cbx}" y="{y:.2f}" width="14" height="{bh / steps + 0.3:.2f}" '
                       f'style="fill:{scene_colour((i + 0.5) / steps)}"/>')
        for t in _nice_ticks(lo, hi):
            frac = (t - lo) / span
            if -0.001 <= frac <= 1.001:
                py = by + bh - frac * bh
                out.append(f'<line x1="{cbx + 14:.1f}" y1="{py:.1f}" x2="{cbx + 18:.1f}" y2="{py:.1f}" stroke="{INK}"/>')
                out.append(f'<text x="{cbx + 21:.1f}" y="{py + 4:.1f}" font-size="11" fill="{MUTED}">'
                           f'{_esc(_num(t, span))}</text>')
        out.append(f'<text x="{cbx:.1f}" y="{by - 8:.1f}" font-size="11" fill="{MUTED}"{_quiet(unit)} '
                   f'font-family="{LABEL_FONT}" letter-spacing="0.05em">{_esc(unit_label(_pretty(unit), brief=True))}</text>')
    if len(keep) < len(scene.cells):
        ctx.notes.append(f"{len(scene.cells) - len(keep)} of {len(scene.cells)} cells cut away")
    # What the browser's 3D view draws, already cut, exploded and coloured by
    # the same rules, so the live view and this one cannot disagree.
    kept_pts: dict[Any, int] = {}
    pts_out, polys_out, cell_vals, el_out, point_vals = [], [], [], [], []
    for ci in keep:
        off = offsets.get(ci, (0.0, 0.0, 0.0))
        poly = []
        for i in scene.cells[ci]:
            key = (i if not off[0] and not off[1] else (i, ci))
            if key not in kept_pts:
                kept_pts[key] = len(pts_out)
                p = scene.points[i]
                pts_out.append([round(p[0] + off[0], 4), round(p[1] + off[1], 4), round(p[2] + off[2], 4)])
                if assoc == "point" and values:
                    pv = values[i]
                    point_vals.append(None if pv is None else round(pv, 6))
            poly.append(kept_pts[key])
        polys_out.append(poly)
        cv = cell_value(ci)
        cell_vals.append(None if cv is None else round(cv, 6))
        if els is not None:
            el_out.append(els[ci])
    ctx.scene = {
        "box": [round(bx, 1), round(by, 1), round(bw, 1), round(bh, 1)],
        "points": pts_out, "polys": polys_out, "markers": scene.markers,
        "cell_values": cell_vals, "range": [lo, hi], "scalar": scalar, "unit": unit,
        "scalars": names, "stops": stops_light, "stops_dark": stops_dark, "colormap": cmap,
        **({"point_values": point_vals} if point_vals else {}),
        "camera": {"azimuth": az, "elevation": el, "zoom": zoom}, "opacity": opacity, "edges": edges,
        **({"elements": el_out} if els is not None else {}),
        "length_unit": scene.length_unit,
    }
    # The axes named under the scene, in words, so the 3D view (drawn into the box) and this
    # static one both say which way is which.
    named = [(k, str(((ctx.doc.get("axes") or {}).get(k) or {}).get("title") or "")) for k in ("x", "y", "z")]
    named = [(k, t) for k, t in named if t]
    at = by + bh + 16
    if named:
        out.append(f'<text class="axk-scene-axes" x="{bx:.1f}" y="{at:.1f}" font-size="11.5" fill="{MUTED}" '
                   f'font-family="{LABEL_FONT}">{_esc("   ·   ".join(f"{k}: {t}" for k, t in named))}</text>')
        at += 18
    return _finish(out, geo, _footer(out, geo, ctx.notes, at))

#: A table chart's type sizes and spacing, in canvas units.
TABLE_FONT = 12.0
TABLE_ROW = 20.0
TABLE_PAD = 14.0
#: How many significant digits a quantity's uncertainty is quoted to, and its value to the same place.
TABLE_SIGMA_DIGITS = 2


def _minus(text: str) -> str:
    return text.replace("-", "\u2212", 1) if text.startswith("-") else text


def _with_sigma(value: float, sigma: float) -> str:
    """``value ± sigma``, sigma to two significant digits and the value to the same decimal place."""
    if not _is_num(sigma) or sigma <= 0:
        return _minus(format_number(value))
    places = max(0, TABLE_SIGMA_DIGITS - 1 - int(math.floor(math.log10(abs(sigma)))))
    return f"{_minus(f'{value:.{places}f}')} \u00b1 {sigma:.{places}f}"


def _table_cell(row: Mapping[str, Any], col: Mapping[str, Any], decimals: int | None = None) -> str:
    from .numeric_format import ABSENT, column_number, display_number

    v = row.get(col["name"])
    if v is None or v == "":
        return ABSENT
    if isinstance(v, bool):
        return "yes" if v else "no"
    pair = col.get("uncertainty") or {}
    if _is_num(v) and pair.get("sigma") and _is_num(row.get(pair["sigma"])):
        return _with_sigma(float(v), abs(float(row[pair["sigma"]])))
    if _is_num(v) and pair.get("low") and _is_num(row.get(pair["low"])) and _is_num(row.get(pair.get("high"))):
        return f"{_minus(display_number(v))} [{_minus(display_number(row[pair['low']]))}, " \
               f"{_minus(display_number(row[pair['high']]))}]"
    if _is_num(v) and decimals is not None:
        return _minus(column_number(v, decimals))
    return _minus(display_number(v)) if _is_num(v) else str(v)


def _draw_table(ctx: _Ctx) -> str:
    """A served table's rows: one line per row, a header naming each column with its unit.

    ``data.table`` is ``{columns, rows, shown?, emphasis?}``: ``columns`` as the table verb
    answers them (name, label, unit, type, uncertainty pairing), ``rows`` keyed by name. A
    column that is another's uncertainty is not a column of its own: it is quoted beside its
    quantity. ``emphasis`` names a column whose true rows are set in bold and banded.
    """
    geo = ctx.geo
    table = ctx.data.get("table") or {}
    cols = [dict(c) for c in table.get("columns") or [] if isinstance(c, Mapping) and c.get("name")]
    rows = [r for r in table.get("rows") or [] if isinstance(r, Mapping)]
    if not cols or not rows:
        return _empty(geo, "table", ctx.title, "no rows to show")
    names = {c["name"] for c in cols}
    order = [str(n) for n in table.get("shown") or [] if str(n) in names] or [c["name"] for c in cols]
    by = {c["name"]: c for c in cols}
    shown = [by[n] for n in order if by[n].get("uncertainty_of") not in order]
    emphasis = str(table.get("emphasis") or "")

    def head(c: Mapping[str, Any]) -> str:
        name = str(c.get("label") or c["name"])
        numeric = c.get("type") in ("int", "float")
        return qualify_unit(name, _pretty(c.get("unit") or "")) if numeric or declared(c.get("unit")) else name

    heads = [head(c) for c in shown]
    from .numeric_format import column_decimals

    # A column holding a value far below its resolution is read at one precision (no e-notation).
    decimals = [column_decimals([r.get(c["name"]) for r in rows]) for c in shown]
    cells = [[_table_cell(r, c, d) for c, d in zip(shown, decimals, strict=True)] for r in rows]
    right = [c.get("type") in ("int", "float") for c in shown]
    from dataclasses import replace as _with

    from .chart_svg import _GLYPH_EM  # noqa: PLC2701 - the measure the cell fit uses

    char = TABLE_FONT * max(0.58, _GLYPH_EM)
    widths = [max(len(h), *(len(line[i]) for line in cells)) * char + TABLE_PAD * 2 for i, h in enumerate(heads)]
    # A table is drawn at its own width. Every cell is whole: wider than the canvas, the figure
    # widens (the page scrolls it sideways) rather than cutting a date to "202…"; narrower, the
    # canvas closes to the table and its words (title, subtitle, notes), never past the canvas.
    content = geo.left + sum(widths) + 12
    words = geo.left + 8 + max(len(ctx.title or "") * 16.5 * geo.scale * _GLYPH_EM,
                               len(ctx.subtitle or "") * 12.5 * geo.scale * _GLYPH_EM,
                               *(len(str(n)) * 11 * _GLYPH_EM for n in ctx.notes or []))
    width = int(math.ceil(max(content, min(words, geo.width))))
    if width != geo.width:
        geo = _with(geo, width=width)
    out = _root(geo, ctx.title, f"table of {len(rows)} row{'s' if len(rows) != 1 else ''} and "
                f"{len(shown)} column{'s' if len(shown) != 1 else ''}", "table")
    top = _heading(out, geo, ctx.title, ctx.subtitle) + 12
    xs = [geo.left + sum(widths[:i]) for i in range(len(widths))]

    def text(i: int, y: float, value: str, weight: str = "400", fill: str = INK) -> str:
        x = xs[i] + (widths[i] - TABLE_PAD if right[i] else TABLE_PAD)
        anchor = ' text-anchor="end"' if right[i] else ""
        return (f'<text x="{x:.1f}" y="{y:.1f}" font-size="{TABLE_FONT}" fill="{fill}" font-family="{LABEL_FONT}" '
                f'font-weight="{weight}"{anchor}>{_esc(_fit(value, widths[i] - TABLE_PAD, TABLE_FONT))}</text>')

    end = geo.left + sum(widths)
    for i, h in enumerate(heads):
        out.append(text(i, top + 13, h, "600", MUTED))
    y = top + TABLE_ROW + 4
    out.append(f'<line x1="{geo.left}" y1="{y - 3:.1f}" x2="{end:.1f}" y2="{y - 3:.1f}" stroke="{RULE}"/>')
    marks = _Marks(len(rows))
    for r, line in zip(rows, cells, strict=True):
        bold = bool(emphasis) and r.get(emphasis) is True
        # Each row is a mark a pointer or a keyboard reaches, read out as "column: value" pairs.
        said = "; ".join(f"{h}: {v}" for h, v in zip(heads, line, strict=True))
        out.append(f'<g data-axk-row=""{" data-emphasis=" + chr(34) * 2 if bold else ""}{marks.attrs(said)}>')
        if bold:
            out.append(f'<rect x="{geo.left}" y="{y:.1f}" width="{end - geo.left:.1f}" height="{TABLE_ROW}" '
                       f'fill="{TRACK}" opacity="0.6"/>')
        for i, value in enumerate(line):
            out.append(text(i, y + 14, value, "600" if bold else "400"))
        out.append("</g>")
        y += TABLE_ROW
    out.append(f'<line x1="{geo.left}" y1="{y + 2:.1f}" x2="{end:.1f}" y2="{y + 2:.1f}" stroke="{RULE}"/>')
    return _finish(out, geo, _footer(out, geo, ctx.notes, y + 20))


_DRAW: dict[str, Callable[[_Ctx], str]] = {
    "area": _draw_lines, "step": _draw_lines, "bar": _draw_bar, "histogram": _draw_histogram,
    "box": _draw_box, "scatter": _draw_scatter, "heatmap": _draw_heatmap, "pie": _draw_pie,
    "donut": _draw_pie, "progress": _draw_progress, "gauge": _draw_gauge, "kpi": _draw_kpi,
    "sparkline": _draw_sparkline, "bullet": _draw_bullet, "state": _draw_state, "flame": _draw_flame,
    "mesh3d": _draw_scene, "surface": _draw_scene, "scatter3d": _draw_scene, "volume": _draw_scene,
    "table": _draw_table,
}

#: Default canvas per kind, when the caller names no size.
_DEFAULT_SIZE = {
    "kpi": (360, 96), "gauge": (360, 260), "progress": (520, 0), "sparkline": (360, 64),
    "bullet": (560, 0), "state": (560, 180), "pie": (560, 300), "donut": (560, 300), "flame": (920, 120),
    "mesh3d": (920, 560), "surface": (920, 520), "scatter3d": (920, 520), "volume": (920, 520),
    # A table is as tall as its rows: the canvas grows to what it holds.
    "table": (920, 120),
}


#: Kinds drawn at their content's height whatever height the caller offers.
_COMPACT = frozenset({"kpi", "sparkline", "progress", "bullet", "gauge", "flame", "state"})


def _geometry(kind: str, rows: int, width: int | None, height: int | None) -> Geometry:
    dw, dh = _DEFAULT_SIZE.get(kind, (920, 420))
    if kind in ("progress", "bullet") and not dh:
        dh = 60 + rows * (46 if kind == "progress" else 54)
    w = max(240, min(int(width or dw), Geometry.MAX_WIDTH))
    h = max(48, int(height or dh))
    if kind in _COMPACT:
        # A tile is as tall as what it says. Stretched to a panel's height it
        # is a number floating in empty space.
        h = min(h, dh) if dh else dh
    return Geometry(width=w, height=h)


def _draw(ctx: _Ctx) -> str:
    kind = ctx.doc["kind"]
    if kind == "line":
        series = ctx.series()
        if _x_kind(ctx.doc, series) == "time":
            return _draw_time_line(ctx)
        return _draw_lines(ctx)
    return _DRAW[kind](ctx)


def _draw_panels(ctx: _Ctx) -> str:
    """Subplots and small multiples: each panel a full chart, laid in a grid."""
    doc, geo = ctx.doc, ctx.geo
    layout = doc.get("layout") or {}
    panels = layout.get("panels") or []
    cols = int(layout.get("columns") or (2 if len(panels) > 1 else 1))
    rows = (len(panels) + cols - 1) // cols
    out = _root(geo, ctx.title, f"{len(panels)} panels: {', '.join(p.get('title') or p['id'] for p in panels)}", doc["kind"])
    top = _heading(out, geo, ctx.title, ctx.subtitle) + 4
    pw = (geo.width - 8) / cols
    stacked = bool(layout.get("share_x")) and cols == 1
    # Panels stacked on one x axis are read against each other, down the page: each keeps
    # enough height for its values to be told apart.
    ph = max(260.0 if stacked else 200.0, (geo.height - top - 6) / rows)
    row_top = [top]
    row_h = [0.0] * rows
    import re as _re

    # ``share_x``: every panel is drawn over one stretch of x, the one all their series cover,
    # and (one above another) begins at one place, so a point sits above its counterpart.
    shared = _shared_x(doc, ctx.data.get("series") or []) if layout.get("share_x") else None

    read: dict[str, dict[str, Any] | None] = {}

    def panel(p: Mapping[str, Any], gutter: float = 0.0, right: float = 0.0) -> tuple[str, list[str], str]:
        sub = {k: v for k, v in doc.items() if k not in ("layout", "title", "subtitle", "controls")}
        sub["title"] = p.get("title") or p["id"]
        if p.get("axes"):
            sub["axes"] = {**(doc.get("axes") or {}), **p["axes"]}
        if shared:
            now = sub.get("axes") or {}
            x_now = {**(now.get("x") or {}), "range": shared}
            if stacked and p is not panels[-1]:
                x_now.pop("title", None)  # the axis is named once, under the last panel
            sub["axes"] = {**now, "x": x_now}
        child = _Ctx(doc=sub, data=ctx.data, state=ctx.state, notes=[], preferred=ctx.preferred,
                     panel=p["id"], geo=Geometry(width=int(pw), height=int(ph)), gutter=gutter,
                     gutter_right=right)
        svg = _draw(child)
        read[str(p["id"])] = child.readout
        return svg, child.notes, sub["title"]

    def plot_of(svg: str) -> tuple[float, float, float, float] | None:
        got = _re.search(r'data-plot="(\S+) (\S+) (\S+) (\S+)"', svg[: svg.index(">")])
        return tuple(float(g) for g in got.groups()) if got else None  # type: ignore[return-value]

    def plot_left(svg: str) -> float:
        got = plot_of(svg)
        return got[0] if got else 0.0

    def plot_right(svg: str) -> float:
        got = plot_of(svg)
        return int(pw) - got[0] - got[2] if got else 0.0

    pictures = [panel(p) for p in panels]
    if stacked:
        lefts = [plot_left(svg) for svg, _, _ in pictures]
        rights = [plot_right(svg) for svg, _, _ in pictures]
        if len(set(lefts)) > 1 or len(set(rights)) > 1:
            pictures = [panel(p, max(lefts), max(rights)) for p in panels]
    drawn: list[tuple[int, int, str]] = []
    for i, (svg, said, name) in enumerate(pictures):
        c, r = i % cols, i // cols
        ctx.notes.extend(f"{name}: {n}" for n in said)
        got = _re.search(r'height="(\d+(?:\.\d+)?)"', svg)
        row_h[r] = max(row_h[r], float(got.group(1)) if got else ph)
        drawn.append((c, r, svg))
    for r in range(1, rows):
        row_top.append(row_top[-1] + row_h[r - 1] + 6)
    for c, r, svg in drawn:
        out.append(svg.replace("<svg ", f'<svg x="{4 + c * pw:.1f}" y="{row_top[r]:.1f}" ', 1))
    bottom = row_top[-1] + row_h[-1]
    spans = [(plot_of(svg), _re.search(r'data-time="([^"]+)"', svg[: svg.index(">")])) for _, _, svg in drawn]
    if stacked and spans and all(p and t for p, t in spans) and len({t.group(1) for _, t in spans}) == 1:
        # Panels on one time axis are one plot to a page: where it is, and the stretch it spans, so a
        # crosshair, a zoom and a pan read every panel at once.
        (x0, y0, w, _), when = spans[0]
        last = spans[-1][0]
        foot = row_top[-1] + last[1] + last[3]
        # And the clock that axis is on, and where its hours count from, said once for the stack.
        head = drawn[0][2][: drawn[0][2].index(">")]
        clock = "".join(f"{m.group(0)} " for m in (_re.search(rf'{name}="[^"]*"', head)
                                                  for name in ("data-clock", "data-elapsed-from")) if m)
        out[0] = out[0].replace('font-family="', f'data-plot="{4 + x0:.1f} {row_top[0] + y0:.1f} {w:.1f} '
                                f'{foot - row_top[0] - y0:.1f}" data-time="{when.group(1)}" {clock}font-family="', 1)
        said = read.get(str(panels[0]["id"]))
        if said:
            # What a page reads beside the picture: the stretch, and the first panel's readings (every
            # panel is the same channels over the same instants, read another way).
            ctx.readout = {"from": said.get("from", ""), "to": said.get("to", ""),
                           "series": [{k: row[k] for k in ("name", "unit", "points") if k in row}
                                      for row in said.get("series") or []]}
    return _finish(out, geo, _footer(out, geo, ctx.notes, bottom + 4))


def _shared_x(doc: Mapping[str, Any], series: Sequence[Mapping[str, Any]]) -> list[Any] | None:
    """The stretch of x every panel of *doc* is drawn over, or None when the document fixes one."""
    x_axis = (doc.get("axes") or {}).get("x") or {}
    if x_axis.get("range"):
        return None
    xs = [x for s in series for x, y in zip(_xs(s), s.get("y") or [], strict=False) if _is_num(y)]
    pad = SCATTER_PAD if doc.get("kind") == "scatter" else 0.0
    if (x_axis.get("type") or "linear") == "time" or (xs and all(_instant(x) is not None for x in xs)):
        return _padded_span(xs, pad)
    nums = [x for x in xs if _is_num(x)]
    if not nums or x_axis.get("type") in ("category", "log"):
        return None
    lo, hi = min(nums), max(nums)
    room = (hi - lo) * pad
    return [lo - room, hi + room]


#: What a chart says when every one of its series is turned off.
ALL_HIDDEN = "Every series is turned off. Turn one on to draw this chart."


@dataclass(frozen=True)
class SeriesView:
    """Which of a chart's series a reader asked to see: ``hide`` and ``only``, by series id."""

    hide: tuple[str, ...] = ()
    only: tuple[str, ...] = ()

    @classmethod
    def of(cls, hide: Any = None, only: Any = None) -> SeriesView:
        def _ids(raw: Any) -> tuple[str, ...]:
            if raw is None or raw == "":
                return ()
            if isinstance(raw, str):
                raw = [part for part in raw.split(",")]
            return tuple(dict.fromkeys(str(x).strip() for x in raw if str(x).strip()))

        return cls(_ids(hide), _ids(only))

    @property
    def asked(self) -> bool:
        return bool(self.hide or self.only)

    def params(self) -> dict[str, Any]:
        return {k: list(v) for k, v in (("hide", self.hide), ("only", self.only)) if v}

    def shows(self, series_id: str) -> bool:
        if self.only and series_id not in self.only:
            return False
        return series_id not in self.hide

    def unknown(self, known: Sequence[str]) -> list[str]:
        return [i for i in dict.fromkeys((*self.hide, *self.only)) if i not in known]

    def apply(self, data: Mapping[str, Any], notes: list[str]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """(every series listed, the data with only the shown ones).

        Each listed series says ``id``, ``name``, ``label``, ``short``, ``unit``, ``role``,
        ``visible`` and ``order`` (its place among all of them), and what its source said of it
        (``set``, ``set_label``, ``added``). Nothing is listed for data that has no series.
        """
        data = dict(data)
        left_out = [dict(h) for h in data.pop("hidden_series", None) or []]
        handled = bool(data.pop("series_view", False))
        series = data.get("series")
        if not isinstance(series, list) or not all(isinstance(s, Mapping) and "name" in s for s in series):
            return [], data
        rows: list[dict[str, Any]] = []
        kept: list[Any] = []
        for at, s in enumerate(series):
            sid = str(s.get("id") or s["name"])
            shown = handled or self.shows(sid)
            rows.append({**_series_row(s, sid), "visible": shown, "order": s.get("order", at)})
            if shown:
                kept.append(s)
        rows += [{**_series_row(h, str(h.get("id") or h.get("name") or "")), "visible": False,
                  "order": h.get("order", len(series) + at)} for at, h in enumerate(left_out)]
        if not handled:
            missing = self.unknown([r["id"] for r in rows])
            if missing:
                notes.append(f"No series {', '.join(missing)} on this chart; "
                             f"{'it is' if len(missing) == 1 else 'they are'} ignored")
        if not all(r["visible"] for r in rows):
            # A series keeps its colour when another is turned off: its place in the colour
            # order is its place among every series of the chart.
            places = dict(zip((r["id"] for r in rows), _slots([*series, *left_out]), strict=True))
            kept = [{**s, "slot": places[str(s.get("id") or s["name"])]} for s in kept]
            data["series_count"] = max(int(data.get("series_count") or 0), max(places.values()) + 1)
            # A short name is told apart among every series of the chart, shown or not, so
            # turning one off does not rename the others.
            shorts = short_names([r["label"] for r in rows],
                                 [str(s.get("short") or "") for s in (*series, *left_out)])
            for r, short in zip(rows, shorts, strict=True):
                r["short"] = short
            said = {r["id"]: r["short"] for r in rows}
            kept = [{**s, "short": said[str(s.get("id") or s["name"])]} for s in kept]
        data["series"] = kept
        return rows, data


#: Why a chart whose figure source does not read added series takes none.
NO_SOURCE_TO_ADD_FROM = ("This chart's readings are written in the chart, not read from a source: "
                         "there is nowhere to read another series from.")


def _not_added(doc: Mapping[str, Any], data: Any, asked: Sequence[Any], notes: list[str]) -> list[dict[str, Any]]:
    """What was asked to be added and was not, each ``{ref, reason}``.

    A source that reads added series says what it refused (``refused``) and marks what it
    added. One that did neither never saw the request: every one is refused here, with the
    reason, so asking is never answered with silence.
    """
    said = data.get("refused") if isinstance(data, Mapping) else None
    if isinstance(said, list):
        return [dict(r) for r in said if isinstance(r, Mapping)]
    if not asked:
        return []
    series = data.get("series") if isinstance(data, Mapping) else None
    if isinstance(series, list) and any(isinstance(s, Mapping) and s.get("added") for s in series):
        return []
    if isinstance(data, Mapping) and any(isinstance(h, Mapping) and h.get("added") for h in data.get("hidden_series") or []):
        return []
    reason = (NO_SOURCE_TO_ADD_FROM if doc["kind"] in ("line", "step", "area")
              else f"A {doc['kind']} chart has no line over time to lay another series beside.")
    notes.append(f"Not added: {reason}")
    return [{"ref": str(a.get("ref") if isinstance(a, Mapping) else a), "reason": reason} for a in asked]


def _series_row(s: Mapping[str, Any], sid: str) -> dict[str, Any]:
    name = str(s.get("name") or sid)
    simulated = s.get("role") == "simulated" or bool(s.get("counterpart_of")) or bool(s.get("modelled"))
    row: dict[str, Any] = {
        "id": sid, "name": name,
        "label": name + (us.SIMULATED_SUFFIX if s.get("role") == "simulated" or s.get("counterpart_of")
                         else (" (model)" if s.get("modelled") else "")),
        "short": str(s.get("short") or name), "unit": str(s.get("unit") or ""),
        "role": "simulated" if simulated else "measured",
    }
    for key in ("set", "set_label"):
        if s.get(key):
            row[key] = str(s[key])
    if s.get("added"):
        row["added"] = True
    return row


def _listed(readout: dict[str, Any] | None, listing: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The readout with every series of the chart listed: the drawn ones first, as drawn (so a
    label's place in the picture is its row here), then the ones turned off, with no points."""
    out = dict(readout or {})
    drawn = [dict(r) for r in out.get("series") or []]
    by_name = {r["name"]: r for r in listing if r["visible"]}
    for row in drawn:
        said = by_name.get(row.get("name"))
        if said:
            # What the picture settled (the label and the short name it drew) wins over the listing.
            row.update({k: v for k, v in said.items() if k not in ("label", "short") or k not in row})
    named = {r.get("name") for r in drawn}
    rest = [dict(r) for r in listing if r["visible"] and r["name"] not in named]
    off = [{**r, "points": []} for r in listing if not r["visible"]]
    out["series"] = [*drawn, *rest, *off]
    return out


def _apply_window(data: dict[str, Any], window: tuple[Any, Any] | None) -> dict[str, Any]:
    if not window or "series" not in data:
        return data
    a, b = window
    ta, tb = _instant(a), _instant(b)

    def inside(x: Any) -> bool:
        if ta and tb:
            m = _instant(x)
            return m is not None and ta <= m <= tb
        return _is_num(x) and _is_num(a) and _is_num(b) and a <= x <= b

    out = []
    for s in data["series"]:
        xs = _xs(s)
        keep = [i for i, x in enumerate(xs) if inside(x)]
        s2 = dict(s)
        s2["x"] = [xs[i] for i in keep]
        s2["y"] = [s["y"][i] for i in keep]
        out.append(s2)
    return {**data, "series": out}


#: A category read as a status (``encoding.colour_by = "status"``): its tone and its glyph (DC-11).
#: Matched on the category's own word; anything else is neutral and says so with "—".
STATUS = {
    "good": ("ok", "✓"), "ok": ("ok", "✓"), "pass": ("ok", "✓"),
    "suspect": ("warn", "?"), "saturated": ("warn", "?"), "warning": ("warn", "?"), "unproven": ("warn", "?"),
    "bad": ("alarm", "✕"), "failed": ("alarm", "✕"), "missed": ("alarm", "✕"),
}


def _status(name: str) -> tuple[str, str]:
    return STATUS.get(name.strip().lower(), ("neutral", "—"))


#: What a chart drawn from generated values says, in its top-right corner (catalog ``notes``).
SAMPLE = "SAMPLE"


def _sample_tag(svg: str, doc: Mapping[str, Any]) -> str:
    """A neutral SAMPLE tag in the top-right corner of a chart drawn from generated values.

    Text, not colour, carries it (colour is never alone), in the muted ink and the rule's outline:
    a tag, never a status and never the accent. Drawn last, so it sits above the plot.
    """
    if str((doc.get("catalog") or {}).get("notes") or "") != SAMPLE:
        return svg
    import re as _re

    got = _re.match(r'<svg[^>]*\swidth="(\d+(?:\.\d+)?)"', svg)
    if not got:
        return svg
    w = float(got.group(1))
    tw, th = 62.0, 18.0
    x, y = w - tw - 6, 4.0
    tag = (f'<g class="axk-sample-tag" aria-label="Sample data: generated values, not measured">'
           f'<rect x="{x:.1f}" y="{y:.1f}" width="{tw}" height="{th}" rx="3" fill="{PAPER}" stroke="{RULE}"/>'
           f'<text x="{x + tw / 2:.1f}" y="{y + 12.5:.1f}" text-anchor="middle" font-size="11" '
           f'font-weight="600" letter-spacing="0.08em" fill="{MUTED}" font-family="{LABEL_FONT}">{SAMPLE}</text></g>')
    at = svg.rfind("</svg>")
    return svg[:at] + tag + svg[at:]


def render_spec(
    document: Mapping[str, Any],
    *,
    state: Mapping[str, Any] | None = None,
    width: int | None = None,
    height: int | None = None,
    resolve: Resolver | None = None,
    preferred_colours: Mapping[str, str] | None = None,
    hide: Sequence[str] | None = None,
    only: Sequence[str] | None = None,
    add: Sequence[Any] | None = None,
    view: Mapping[str, Any] | None = None,
    value_range: Mapping[str, Any] | None = None,
) -> Rendered:
    """Draw a ChartSpec 2.0 under *state*. Raises :class:`~.unified_spec.UnifiedSpecError`.

    ``hide`` and ``only`` name series by id (a series' ``id``, else its name): a hidden series is
    not drawn, takes no label room and does not widen an axis, and is still listed in the
    readout with ``visible: false``. An id the chart does not have is said in a note. They are
    handed to the figure source too (as parameters), so a source that reads a store does not
    read what will not be drawn; whatever it leaves in is left out here.

    ``add`` asks for more series laid over the chart, each ``{ref, label?, unit?, scale?,
    axis?}``. Only the figure source can read one (it is handed them as the ``add``
    parameter, and reads with its own authority); its series come back marked ``added``.
    What was not added is answered in ``refused``, each with the sentence that says why:
    a chart whose data is written in the document has no source to read another from.

    ``view`` is the box a reader zoomed a scatter to, ``{x: [lo, hi], y: [lo, hi]}`` (either
    axis alone): the chart is drawn again over it, with its own ticks, and the points outside it
    are left out. It is a view of the chart, not another chart, so the spec id does not change.
    A view the chart cannot take is said in a note and the chart is drawn as it is.

    ``value_range`` is the range a reader chose for a unit's value axis, ``{unit: [low, high]}``:
    the axis is drawn at exactly it. A chart whose data a figure source reads hands it to the
    source (as the ``value_range`` parameter); a chart that carries its own points is checked
    here by the same rule (:func:`.figure_facts.value_range_of`). A range that cannot be an axis
    is said in a note and not applied.
    """
    from . import figure_facts as fx

    doc = us.parse(document)
    resolved = us.resolve_state(doc, state)
    shown = SeriesView.of(hide, only)
    if shown.asked:
        resolved.params.update(shown.params())
    asked = [a for a in (add or []) if a]
    if asked:
        resolved.params["add"] = list(asked)
    data = us.select_data(doc, resolved)
    sourced = "query" in data or "verb" in data
    if value_range is not None and sourced:
        resolved.params["value_range"] = value_range
    notes: list[str] = []
    bounds = None
    answered_title, cited = "", ""
    if "query" in data or "verb" in data:
        if resolve is None:
            geo = _geometry(doc["kind"], 1, width, height)
            svg = _empty(geo, doc["kind"], doc["title"],
                         "this chart reads its data from a store; no figure source was given to read it")
            return Rendered(svg=_sample_tag(svg, doc), notes=["no figure source"], state=resolved.values,
                            controls=_controls_now(doc, resolved), spec_id=us.spec_id(doc))
        try:
            data = dict(resolve(doc, data, resolved))
        except (LookupError, ValueError, RuntimeError, OSError) as exc:
            # A store that cannot answer is said in the figure, quietly, not raised at the page.
            geo = _geometry(doc["kind"], 1, width, height)
            return Rendered(svg=_sample_tag(_empty(geo, doc["kind"], doc["title"], str(exc)), doc), notes=[str(exc)],
                            state=resolved.values, controls=_controls_now(doc, resolved), spec_id=us.spec_id(doc))
        if data.get("placeholder"):
            # The source keeps this chart's place and has nothing to draw in it: an empty frame
            # that says what it waits for, with no control and nothing to read out.
            geo = _geometry(doc["kind"], 1, width, height)
            return Rendered(svg=_placeholder(geo, doc["kind"], doc["title"], doc.get("subtitle", ""),
                                             str(data["placeholder"])),
                            state=resolved.values, spec_id=us.spec_id(doc),
                            refused=[{"ref": str(a.get("ref") if isinstance(a, Mapping) else a),
                                      "reason": "This chart has nothing to draw yet, so nothing can be laid over it."}
                                     for a in asked])
        bounds = data.pop("bounds", None)
        # A figure source may answer marks that belong to the data it read (its quality
        # verdicts, drawn as the neutral hatch) and notes about the read (which moment of a
        # replay this is). The document's own marks come first.
        found_marks = data.pop("marks", None)
        notes.extend(str(n) for n in data.pop("notes", None) or [])
        # A source that read a fixed span (one day) may say so, so the time axis covers the
        # whole span however late the readings begin; a range the document fixes wins.
        span = data.pop("x_range", None)
        x_axis = (doc.get("axes") or {}).get("x") or {}
        if span and len(span) == 2 and not x_axis.get("range"):
            doc = {**doc, "axes": {**(doc.get("axes") or {}), "x": {**x_axis, "range": list(span)}}}
        if found_marks and us.lookup_kind(doc["kind"]).cartesian:
            doc = {**doc, "marks": [*(doc.get("marks") or []), *found_marks]}
        # The chart is cited by what it was before these: a title and step words answered for
        # one read are not a different chart.
        cited = us.spec_id(doc)
        # A source that read something other than the document describes says what is true of
        # it: the title (a day's total read over a range) and, per control, the label and the
        # words of each step (a replay that spans several days names each step's day).
        answered_title = str(data.pop("title", None) or "")
        if answered_title:
            doc = {**doc, "title": answered_title}
        # The subtitle likewise: a chart a reader set to other windows than its author wrote
        # must not still say the author's under the picture of the reader's.
        answered_subtitle = str(data.pop("subtitle", None) or "")
        if answered_subtitle:
            doc = {**doc, "subtitle": answered_subtitle}
        said = data.pop("controls", None)
        if isinstance(said, Mapping) and doc.get("controls"):
            doc = {**doc, "controls": [_control_said(c, said.get(c["id"])) for c in doc["controls"]]}
    if resolved.window and doc["kind"] != "line" and us.lookup_kind(doc["kind"]).cartesian:
        # The stretch a reader chose is the axis, as on a line: the readings outside it are left
        # out below, and an axis still spanning the source's whole stretch would hide that.
        a, b = (_instant(v) for v in resolved.window)
        if a and b and a < b:
            cited = cited or us.spec_id(doc)  # a window is a view of the chart, not another chart
            doc = {**doc, "axes": {**(doc.get("axes") or {}),
                                   "x": {**((doc.get("axes") or {}).get("x") or {}), "range": list(resolved.window)}}}
    if view:
        unviewed = doc
        doc, refusal = _with_view(doc, view)
        if refusal:
            notes.append(refusal)
        elif doc is not unviewed:
            cited = cited or us.spec_id(unviewed)  # a view is a view of the chart, not another chart
    data = _apply_window(data, resolved.window if doc["kind"] != "line" else None)
    # Which series are drawn. A source that already left the hidden ones out says which
    # (``hidden_series``); the rest are left out here, and every series is listed.
    refused = _not_added(doc, data, asked, notes)
    account = data.get("prepared") if isinstance(data, Mapping) else None
    reading = fx.reading_said(data.get("reading")) if isinstance(data, Mapping) else None
    data = ({k: v for k, v in data.items() if k not in ("refused", "prepared", "reading")}
            if isinstance(data, Mapping) else data)
    if value_range is not None and not sourced and isinstance(data, Mapping):
        # A chart that carries its own points: the same check a figure source makes of a range.
        asked_range, said_range = fx.value_range_of(
            value_range, [str(s.get("unit") or "") for s in data.get("series") or [] if isinstance(s, Mapping)])
        if asked_range:
            data = {**data, "y_asked": asked_range}
        notes.extend(said_range)
    listing, data = shown.apply(data, notes)
    rows = len(data.get("series") or []) or 1
    geo = _geometry(doc["kind"], rows, width, height)
    # Every note is drawn inside the figure, including what the controls could
    # not take, so a page never has to repeat them under it.
    notes.extend(resolved.notes)
    ctx = _Ctx(doc=doc, data=data, state=resolved, geo=geo, notes=notes, preferred=preferred_colours)
    if listing and not any(row["visible"] for row in listing):
        # Every series is turned off: the chart keeps its place and says so in one line.
        svg = _placeholder(geo, doc["kind"], doc["title"], doc.get("subtitle", ""), ALL_HIDDEN)
    elif doc.get("layout", {}).get("panels"):
        svg = _draw_panels(ctx)
    else:
        svg = _draw(ctx)
    if listing and (ctx.readout is not None or shown.asked or not all(row["visible"] for row in listing)):
        # A chart over time lists its series always; another kind only when one was turned off.
        ctx.readout = _listed(ctx.readout, listing)
    svg = _sample_tag(svg, doc)
    return Rendered(svg=svg, notes=ctx.notes, state=resolved.values,
                    controls=_controls_now(doc, resolved), spec_id=cited or us.spec_id(doc), readout=ctx.readout,
                    bounds=bounds, scene=ctx.scene, title=answered_title, refused=refused,
                    prepared=dict(account) if isinstance(account, Mapping) else None,
                    reading=reading, value_axes=fx.value_axes(svg, data if isinstance(data, Mapping) else None))


def _control_said(control: Mapping[str, Any], said: Any) -> dict[str, Any]:
    """A control with the label and step words its figure source answered; its values never change."""
    out = dict(control)
    if not isinstance(said, Mapping):
        return out
    if said.get("label"):
        out["label"] = str(said["label"])
    words, options = said.get("options"), control.get("options") or []
    if isinstance(words, Sequence) and not isinstance(words, str) and len(words) == len(options):
        out["options"] = [{**o, "label": str(w)} for o, w in zip(options, words, strict=True)]
    return out


def _controls_now(doc: Mapping[str, Any], resolved: us.ResolvedState) -> list[dict[str, Any]]:
    out = []
    for c in doc.get("controls") or []:
        c2 = dict(c)
        c2["value"] = resolved.values.get(c["id"])
        if c["bind"]["to"] == "frame" and not c2.get("options"):
            items = ((doc.get("data") or {}).get("frames") or {}).get("items") or []
            c2["options"] = [{"value": it.get("value"), "label": it.get("label") or str(it.get("value"))}
                             for it in items]
        out.append(c2)
    return out


def normalise_svg(svg: str) -> str:
    """The figure with nothing that may legitimately differ between two draws.

    Today that is nothing: the renderer is deterministic and never reads
    ``source``. Kept as the seam the seamlessness test compares through, so a
    future per-draw attribute is stripped here rather than breaking the test.
    """
    return svg.strip()


__all__ = ["FOCUSABLE_MAX", "Rendered", "Resolver", "normalise_svg", "render_spec"]
