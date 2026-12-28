# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A state band reads like a professional instrument, not a row of coloured tiles.

Owner, 2026-12-04, on a day's state band zoomed to part of the day: the labels were stretched
sideways when the window was narrowed, cut short at the plot's edge ("wn" for "Shut down") and
larger than the axis text; the colours were the categorical palette, which says nothing about
off and on; a legend repeated the labels inside the bands; the band was tall; one corrupt
reading split a band with a thin seam; and the footer said "a state is held from one reading
to the next", which nobody outside the renderer can read.

So: a label is the axis's size, sits centred in the part of its band that is drawn, is drawn
only where it fits with room either side (the tooltip says the rest), and is marked upright so a
page that stretches the data along time keeps it unstretched. An ordered set of states, or a
chart coloured by status, takes the status tones: a quiet neutral for the lowest (off) state, a
strong tone for the highest (active) one and a distinct tone between. No legend when every
state on the band is named on it. One reading's interruption is merged into the state around it,
and a note says so only when that happened.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.scidisplay import chart_marks
from axiom.extensions.builtins.scidisplay import unified_spec as us
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

T0 = datetime(2026, 9, 30, tzinfo=UTC)
LEVELS = ["Off", "Starting", "On"]


def _minute(h: int, m: int) -> int:
    return h * 60 + m


def _day(spans: list[tuple[int, int, int | None]]) -> tuple[list[str], list[int | None]]:
    """One reading a minute over a day; ``spans`` are (from minute, to minute, level)."""
    xs, ys = [], []
    for i in range(24 * 60 + 1):
        xs.append((T0 + timedelta(minutes=i)).isoformat())
        level: int | None = 0
        for a, b, lv in spans:
            if a <= i < b:
                level = lv
        ys.append(level)
    return xs, ys


def _doc(spans, *, levels=("Off", "On"), encoding=None, axes=None, title="State") -> dict:
    xs, ys = _day(spans)
    series = {"name": "State", "unit": "", "x": xs, "y": ys}
    if levels is not None:
        series["levels"] = list(levels)
    doc = {"schema_version": us.SCHEMA_VERSION, "id": "s", "kind": "state", "title": title,
           "data": {"series": [series]}}
    if encoding:
        doc["encoding"] = encoding
    if axes:
        doc["axes"] = axes
    return doc


#: Off, on from 08:45 to 14:50, off again.
ON_DAY = [(_minute(8, 45), _minute(14, 50), 1)]


def _marks(svg: str) -> str:
    start = svg.index('<g class="axk-marks"')
    return svg[start: svg.index("</g>", start)]


def _spans(svg: str) -> list[dict]:
    out = []
    for m in re.finditer(r'<rect x="([\d.]+)" y="([\d.]+)" width="([\d.]+)" height="([\d.]+)" ([^>]*)>'
                         r'(?:<title>([^<]*)</title>)?', _marks(svg)):
        out.append({"x": float(m.group(1)), "y": float(m.group(2)), "w": float(m.group(3)),
                    "h": float(m.group(4)), "attrs": m.group(5), "title": m.group(6) or ""})
    return out


def _labels(svg: str) -> list[dict]:
    return [{"x": float(m.group(1)), "size": float(m.group(2)), "attrs": m.group(0), "text": m.group(3)}
            for m in re.finditer(r'<text class="axk-state-label" x="([\d.]+)" [^>]*font-size="([\d.]+)"[^>]*>([^<]*)</text>',
                                 svg)]


def _tick_size(svg: str) -> float:
    ticks = svg[svg.index('<g class="axk-xticks">'):]
    return float(re.search(r'<text [^>]*font-size="([\d.]+)"', ticks).group(1))


def _notes(svg: str) -> list[str]:
    return re.findall(r'font-style="italic">([^<]+)<', svg)


def _legend_swatches(svg: str) -> int:
    return len(re.findall(r'<rect [^>]*width="11" height="11" rx="2"', svg))


def test_a_label_is_the_axis_size():
    svg = render_spec(_doc(ON_DAY), width=720).svg
    labels = _labels(svg)
    assert {lab["text"] for lab in labels} == {"Off", "On"}
    assert all(lab["size"] == _tick_size(svg) for lab in labels), (labels, _tick_size(svg))


@pytest.mark.parametrize("width", [360, 480, 720, 1200])
def test_no_label_is_wider_than_its_band(width):
    spans = [(_minute(8, 30), _minute(8, 45), 1), (_minute(8, 45), _minute(14, 50), 2)]
    svg = render_spec(_doc(spans, levels=LEVELS), width=width).svg
    plot = [float(v) for v in re.search(r'data-plot="([\d. ]+)"', svg).group(1).split()]
    left, right = plot[0], plot[0] + plot[2]
    spans_drawn = _spans(svg)
    for lab in _labels(svg):
        # The band it names: the one whose drawn part it is centred in.
        band = next(s for s in spans_drawn if max(s["x"], left) <= lab["x"] <= min(s["x"] + s["w"], right))
        a, b = max(band["x"], left), min(band["x"] + band["w"], right)
        assert abs(lab["x"] - (a + b) / 2) < 0.6, "centred in the drawn part of its band"
        wide = len(lab["text"]) * lab["size"] * 0.6
        assert wide + 2 * 6 <= b - a, (lab["text"], wide, b - a)


def test_a_narrow_band_has_no_label_and_its_tooltip_says_what_it_was():
    spans = [(_minute(8, 30), _minute(8, 45), 1), (_minute(8, 45), _minute(14, 50), 2)]
    svg = render_spec(_doc(spans, levels=LEVELS), width=720).svg
    assert "Starting" not in {lab["text"] for lab in _labels(svg)}
    titles = [s["title"] for s in _spans(svg)]
    assert "Starting · 08:30–08:45 · 15 min" in titles, titles
    assert "On · 08:45–14:50 · 6 h 5 min" in titles, titles


def test_a_label_is_cut_by_nothing_when_its_band_starts_before_the_window():
    # The window opens at 06:33, inside the first off span: the label sits in what is drawn.
    axes = {"x": {"range": [(T0 + timedelta(minutes=_minute(6, 33))).isoformat(),
                            (T0 + timedelta(minutes=_minute(23, 13))).isoformat()]}}
    svg = render_spec(_doc(ON_DAY, axes=axes), width=720).svg
    plot = [float(v) for v in re.search(r'data-plot="([\d. ]+)"', svg).group(1).split()]
    for lab in _labels(svg):
        wide = len(lab["text"]) * lab["size"] * 0.6
        assert plot[0] <= lab["x"] - wide / 2 and lab["x"] + wide / 2 <= plot[0] + plot[2]


def test_a_label_is_drawn_upright_with_the_data_so_a_stretch_along_time_does_not_distort_it():
    """A page slides and narrows the data with one transform on ``axk-marks``. A label must move
    with its band, so it lives in that group, and it is marked ``data-upright`` and anchored at
    its own centre, so the page scales it back about that point (as it keeps a lone dot round):
    it stays centred on its band and drawn at the size the platform gave it."""
    svg = render_spec(_doc(ON_DAY), width=720).svg
    marks = _marks(svg)
    labels = _labels(svg)
    assert labels
    for lab in labels:
        assert lab["attrs"] in marks, "the label moves with its band"
        assert 'data-upright=""' in lab["attrs"] and 'text-anchor="middle"' in lab["attrs"]
        assert "transform" not in lab["attrs"] and "textLength" not in lab["attrs"]
    # Under a stretch about the band, the anchor (its centre) maps to the stretched band's centre,
    # so a counter-scale about the anchor leaves the label centred and unstretched.
    band = next(s for s in _spans(svg) if s["title"].startswith("On "))
    on = next(lab for lab in labels if lab["text"] == "On")
    for sx in (0.5, 2.0, 3.0):
        a, b = band["x"] * sx, (band["x"] + band["w"]) * sx
        assert abs(on["x"] * sx - (a + b) / 2) < 0.6 * sx


def test_an_ordered_set_of_states_takes_the_status_tones():
    spans = [(_minute(8, 30), _minute(8, 45), 1), (_minute(8, 45), _minute(14, 50), 2)]
    svg = render_spec(_doc(spans, levels=LEVELS), width=720).svg
    fill = {s["title"].split(" · ")[0]: s["attrs"] for s in _spans(svg)}
    assert f'fill="{chart_marks.tone("neutral")}"' in fill["Off"] and "fill-opacity" in fill["Off"]
    assert f'fill="{chart_marks.tone("info")}"' in fill["On"]
    assert f'fill="{chart_marks.tone("warn")}"' in fill["Starting"]


def test_an_off_word_is_quiet_wherever_it_sits_in_the_set():
    svg = render_spec(_doc(ON_DAY, levels=("running", "idle"), encoding={"colour_by": "status"}), width=720).svg
    fill = {s["title"].split(" · ")[0]: s["attrs"] for s in _spans(svg)}
    assert f'fill="{chart_marks.tone("info")}"' in fill["running"]
    assert f'fill="{chart_marks.tone("neutral")}"' in fill["idle"] and "fill-opacity" in fill["idle"]


def test_unordered_categories_keep_the_categorical_palette():
    xs, ys = _day(ON_DAY)
    doc = {"schema_version": us.SCHEMA_VERSION, "id": "s", "kind": "state", "title": "State",
           "data": {"series": [{"name": "State", "unit": "", "x": xs, "y": [y + 3 for y in ys]}]}}
    svg = render_spec(doc, width=720).svg
    assert chart_marks.tone("info") not in _marks(svg) and chart_marks.tone("neutral") not in _marks(svg)


def test_no_legend_when_every_state_is_named_on_the_band():
    svg = render_spec(_doc(ON_DAY), width=720).svg
    assert _legend_swatches(svg) == 0


def test_a_legend_when_a_state_is_too_narrow_to_name():
    spans = [(_minute(8, 30), _minute(8, 45), 1), (_minute(8, 45), _minute(14, 50), 2)]
    svg = render_spec(_doc(spans, levels=LEVELS), width=720).svg
    assert _legend_swatches(svg) == 3


def test_the_band_is_slim():
    svg = render_spec(_doc(ON_DAY), width=720).svg
    assert all(s["h"] <= 20 for s in _spans(svg))


def test_one_readings_interruption_is_merged_and_said():
    spans = [*ON_DAY, (_minute(11, 0), _minute(11, 1), 0)]  # one corrupt reading inside "On"
    svg = render_spec(_doc(spans), width=720).svg
    on = [s for s in _spans(svg) if s["title"].startswith("On ")]
    assert len(on) == 1 and on[0]["title"] == "On · 08:45–14:50 · 6 h 5 min"
    assert any("merged" in n and "1 " in n for n in _notes(svg)), _notes(svg)


def test_a_missing_reading_inside_a_state_is_merged_too():
    xs, ys = _day(ON_DAY)
    ys[_minute(11, 0)] = None
    doc = {"schema_version": us.SCHEMA_VERSION, "id": "s", "kind": "state", "title": "State",
           "data": {"series": [{"name": "State", "unit": "", "levels": ["Off", "On"], "x": xs, "y": ys}]}}
    svg = render_spec(doc, width=720).svg
    assert len([s for s in _spans(svg) if s["title"].startswith("On ")]) == 1


def test_a_real_gap_stays_a_gap_and_nothing_is_said_when_nothing_merged():
    xs, ys = _day(ON_DAY)
    for i in range(_minute(11, 0), _minute(11, 30)):
        ys[i] = None
    doc = {"schema_version": us.SCHEMA_VERSION, "id": "s", "kind": "state", "title": "State",
           "data": {"series": [{"name": "State", "unit": "", "levels": ["Off", "On"], "x": xs, "y": ys}]}}
    svg = render_spec(doc, width=720).svg
    assert len([s for s in _spans(svg) if s["title"].startswith("On ")]) == 2
    assert not any("merged" in n for n in _notes(svg))


def test_the_footer_carries_no_jargon():
    svg = render_spec(_doc(ON_DAY), width=720).svg
    assert "held from one reading to the next" not in svg
    assert _notes(svg) == []
