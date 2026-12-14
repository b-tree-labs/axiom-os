# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The plot has the picture's width: each gutter is what is drawn in it, measured, and no more.

Measured on a group's page: at 720 px the plot was 531 to 573 px, 74 to 80% of the picture. 68 px
went to a left gutter with a fixed floor (the value labels needed about 35), and 108 to 121 px to
end-of-line labels that carried a long name and a value. The left gutter is now the widest value
label and its gap (the unit caption above the axis does not widen it); the right gutter is the
widest end label, its leader and the edge; a label that would take more than 18% of the width
drops its value first and is then cut short; and a chart with no end labels keeps only a small
pad. ``data-plot`` stays exact at every width.
"""

from __future__ import annotations

import math
import re

import pytest

from axiom.extensions.builtins.scidisplay import chart_svg
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

X = [f"2026-09-10T{h:02d}:00:00+00:00" for h in range(24)]


def _spec(names, *, title="Temperatures", unit="degC", top=60.0, kind="line"):
    series = [{"name": n, "unit": unit, "x": X, "y": [20.0 + k * 7 + (top - 30) * math.sin(i / 7) ** 2 for i in range(24)]}
              for k, n in enumerate(names)]
    return {"schema_version": "2.0", "kind": kind, "title": title, "data": {"series": series}}


def _plot(svg: str) -> tuple[float, float, float, float]:
    return tuple(float(v) for v in re.search(r'data-plot="([^"]+)"', svg).group(1).split())


def _value_ticks(svg: str) -> list[tuple[float, str]]:
    """The value axis's labels: right-anchored text left of the plot, as (x, text)."""
    left = _plot(svg)[0]
    found = re.findall(r'<text x="([\d.]+)" y="[\d.]+" font-size="11\.50"[^>]*text-anchor="end">([^<]*)</text>', svg)
    return [(float(x), t) for x, t in found if float(x) < left]


def _end_labels(svg: str) -> list[tuple[str, str]]:
    """Each end-of-line label as drawn: (name, value)."""
    return re.findall(r'<g text-anchor="end" class="axk-label"[^>]*>.*?<text[^>]*>([^<]*)<tspan[^>]*>([^<]*)</tspan>',
                      svg, re.S)


def test_two_short_labels_leave_the_plot_most_of_the_picture():
    out = render_spec(_spec(["T1", "T2"]), width=720)
    x, _y, w, _h = _plot(out.svg)
    assert w >= 0.86 * 720, (x, w)
    assert [name for name, _ in _end_labels(out.svg)] == ["T2", "T1"] or len(_end_labels(out.svg)) == 2
    assert all(value for _, value in _end_labels(out.svg))  # short labels keep their value


@pytest.mark.parametrize("top", [60.0, 950.0, 0.004])
def test_the_left_gutter_is_the_widest_value_label_and_its_gap(top):
    out = render_spec(_spec(["T1", "T2"], top=top, unit="widgets"), width=720)
    left = _plot(out.svg)[0]
    ticks = _value_ticks(out.svg)
    assert ticks
    widest = max(chart_svg._text_width(t, 11.5) for _, t in ticks)
    assert left == max(chart_svg.GUTTER_FLOOR, math.ceil(widest + chart_svg.AXIS_GAP)), (left, widest)
    # Nothing is cut at the canvas edge: the widest label starts inside the picture.
    assert all(x - chart_svg._text_width(t, 11.5) >= 0 for x, t in ticks)


def test_a_long_unit_caption_does_not_widen_the_gutter_and_is_not_cut():
    short = _plot(render_spec(_spec(["T1", "T2"], unit="K"), width=720).svg)[0]
    out = render_spec(_spec(["T1", "T2"], unit="widgets_per_fortnight"), width=720)
    assert _plot(out.svg)[0] == short
    caption = re.search(r'<text x="([\d.]+)"[^>]*text-anchor="(start|end)"[^>]*letter-spacing="0.05em">([^<]+)</text>', out.svg)
    x, anchor, text = float(caption.group(1)), caption.group(2), caption.group(3)
    assert anchor == "start" and x >= 0 and "widgets" in text.lower()


def test_one_line_named_by_the_title_reserves_its_reading_and_nothing_more():
    out = render_spec(_spec(["Level"], title="Level", unit="percent"), width=720)
    x, _y, w, _h = _plot(out.svg)
    ((name, value),) = _end_labels(out.svg)
    assert name == "" and value
    assert 720 - (x + w) == math.ceil(chart_svg.label_width("", value) + chart_svg.LABEL_LEAD + chart_svg.LABEL_EDGE)


def test_a_line_with_nothing_to_label_reaches_the_right_edge():
    assert chart_svg.label_plan(0, 0.0, width=720, plot_h=300)[:2] == (False, chart_svg.RIGHT_PAD)


@pytest.mark.parametrize("kind", ["bar", "state"])
def test_a_kind_with_no_end_labels_reaches_the_right_edge(kind):
    if kind == "bar":
        spec = {"schema_version": "2.0", "kind": "bar", "title": "By pump",
                "data": {"series": [{"name": "Flow", "unit": "kg/s", "x": ["A", "B", "C"], "y": [3.0, 5.0, 4.0]}]}}
    else:
        spec = {"schema_version": "2.0", "kind": "state", "title": "State", "encoding": {"states": ["Off", "On"]},
                "data": {"series": [{"name": "State", "unit": "", "levels": ["Off", "On"], "x": X,
                                     "y": [0] * 8 + [1] * 8 + [0] * 8}]}}
    out = render_spec(spec, width=720)
    x, _y, w, _h = _plot(out.svg)
    assert 0 <= 720 - (x + w) <= 8, (kind, x, w)


def _named(shorts, width):
    spec = _spec([f"Channel {i}" for i in range(len(shorts))])
    for s, short in zip(spec["data"]["series"], shorts, strict=True):
        s["short"] = short
    return render_spec(spec, width=width)


def test_long_labels_drop_the_value_first_and_are_then_cut_short():
    medium = ["Inlet manifold", "Outlet manifold"]
    out = _named(medium, 720)
    labels = _end_labels(out.svg)
    assert sorted(name for name, _ in labels) == sorted(medium)  # the names are whole
    assert all(value == "" for _, value in labels), labels  # the value goes first
    x, _y, w, _h = _plot(out.svg)
    assert 720 - (x + w) <= 0.18 * 720 + 1
    assert out.readout["label_values"] is False
    assert "<title>Channel 0: " in out.svg and "°C</title>" in out.svg  # the tooltip keeps the value
    # Longer than 18% of the picture even without a value: each takes a shorter name of its own.
    long = ["Primary coolant inlet manifold", "Secondary coolant outlet manifold"]
    cut = _named(long, 720)
    names = [name for name, _ in _end_labels(cut.svg)]
    assert sorted(names) == ["Primary coolant", "Secondary"], names
    x, _y, w, _h = _plot(cut.svg)
    assert 720 - (x + w) <= 0.18 * 720 + 1
    assert 'data-full="Channel 0"' in cut.svg  # the series' own name is still there to read
    # With room, the same names keep their value.
    wide = _named(medium, 2400)
    assert all(value for _, value in _end_labels(wide.svg)) and wide.readout["label_values"] is True


@pytest.mark.parametrize("width", [360, 480, 720, 1200, 2400, 4800])
def test_the_same_rules_hold_at_every_width_and_nothing_is_cut(width):
    out = render_spec(_spec(["T1", "T2"]), width=width)
    x, _y, w, _h = _plot(out.svg)
    assert out.readout["plot"][0] == x and out.readout["plot"][2] == w  # data-plot is what the readout says
    ticks = _value_ticks(out.svg)
    assert x == max(chart_svg.GUTTER_FLOOR, math.ceil(max(chart_svg._text_width(t, 11.5) for _, t in ticks) + chart_svg.AXIS_GAP))
    right = width - (x + w)
    widest = max(chart_svg.label_width(n, v) for n, v in _end_labels(out.svg))
    assert right == math.ceil(widest + chart_svg.LABEL_LEAD + chart_svg.LABEL_EDGE), (right, widest)
    assert right <= 0.18 * width + 1
    # The last time label ends at the plot's right edge and the first begins at its left.
    xticks = re.search(r'<g class="axk-xticks">(.*?)</g>', out.svg, re.S).group(1)
    anchors = re.findall(r'<text x="([\d.]+)"[^>]*text-anchor="(\w+)"', xticks)
    assert anchors[0][1] == "start" and anchors[-1][1] == "end" and float(anchors[-1][0]) <= width
