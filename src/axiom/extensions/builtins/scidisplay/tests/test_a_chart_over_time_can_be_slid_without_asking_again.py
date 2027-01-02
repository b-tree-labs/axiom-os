# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Every kind with a time x axis gives a page what it needs to slide the picture itself.

The root says where the plot is (``data-plot``) and the stretch of time it spans
(``data-time``). The data is one group (``axk-marks``), the time ticks another
(``axk-xticks``), the end-of-line labels a third (``axk-end-labels``), so a page moves the
first two and leaves the title, the value axis and the labels where they are. The readout says
each series' readings, its value scale and how its reading is written, so the page writes a
label's value at any instant. No playhead is drawn into the picture. A source that draws a
stretch in steps says the whole stretch's value range, so the scale is the same at every step.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.scidisplay import unified_spec as us
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
from axiom.extensions.builtins.scidisplay.chart_marks import HATCH_LABEL_GAP
from axiom.extensions.builtins.scidisplay.chart_svg import Series, render_svg

from .test_one_chart_spec_for_every_chart import EXAMPLES

START = datetime(2026, 3, 4, 6, tzinfo=UTC)
XS = [(START + timedelta(minutes=10 * i)).isoformat() for i in range(24)]
OVER_TIME = ["line", "area", "step", "sparkline", "state"]


def _doc(kind: str, n: int = 24, **more) -> dict:  # noqa: ANN003
    series = [{"name": "Inlet", "unit": "V", "x": XS[:n], "y": [float(i % 7) + 1 for i in range(n)]},
              {"name": "Outlet", "unit": "V", "x": XS[:n], "y": [float(i % 5) + 9 for i in range(n)]}]
    if kind == "state":
        series = [{"name": "Mode", "unit": "", "levels": ["off", "on"], "x": XS[:n], "y": [i // 6 % 2 for i in range(n)]}]
    return {"schema_version": us.SCHEMA_VERSION, "id": f"t-{kind}", "kind": kind, "title": "Loop",
            "data": {"series": series}, **more}


def _root(svg: str) -> str:
    return svg[: svg.index(">")]


@pytest.mark.parametrize("kind", OVER_TIME)
def test_the_root_says_the_plot_box_and_the_stretch_of_time(kind: str) -> None:
    drawn = render_spec(_doc(kind), width=600)
    root = _root(drawn.svg)
    box = re.search(r'data-plot="([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+)"', root)
    assert box and float(box.group(3)) > 100 and float(box.group(4)) > 10
    span = re.search(r'data-time="(\S+) (\S+)"', root)
    assert span and datetime.fromisoformat(span.group(1)) == START
    assert datetime.fromisoformat(span.group(2)) == START + timedelta(minutes=230)
    assert drawn.readout["from"] == XS[0] and drawn.readout["to"] == XS[-1]
    assert drawn.readout["plot"] == [float(box.group(i)) for i in range(1, 5)]


@pytest.mark.parametrize("kind", OVER_TIME)
def test_the_data_the_ticks_and_the_labels_are_each_their_own_group(kind: str) -> None:
    svg = render_spec(_doc(kind), width=600).svg
    assert svg.count('<g class="axk-marks"') == 1
    marks = svg[svg.index('<g class="axk-marks"'):]
    if kind != "sparkline":  # a sparkline draws no axis
        assert svg.count('<g class="axk-xticks">') == 1
        ticks = svg[svg.index('<g class="axk-xticks">'):]
        assert "axk-title" not in ticks[: ticks.index("</g>")]
    if kind != "state":  # a state strip names its spans, not a line's end
        assert svg.count('<g class="axk-end-labels">') == 1
        labels = svg[svg.index('<g class="axk-end-labels">'):]
        assert 'class="axk-label"' in labels
        assert 'class="axk-label"' not in marks[: marks.index('<g class="axk-end-labels">')]
    # Nothing in the picture marks "now": the page draws its own seam or playhead.
    assert "playhead" not in svg and "axk-replay" not in svg


@pytest.mark.parametrize("kind", ["line", "area", "step", "sparkline"])
def test_the_readout_says_each_series_scale_name_and_how_its_reading_is_written(kind: str) -> None:
    readout = render_spec(_doc(kind), width=600).readout
    for row, name in zip(readout["series"], ["Inlet", "Outlet"], strict=True):
        assert row["name"] == row["label"] == name and row["short"]
        assert row["scale"]["lo"] <= min(v for _, v in row["points"])
        assert row["scale"]["hi"] >= max(v for _, v in row["points"]) and row["scale"]["type"] == "linear"
        assert row["format"]["unit"] == "V" and row["format"]["divisor"] == 1.0 and row["format"]["places"] >= 0
        assert len(row["points"]) == 24


def test_a_state_strip_says_its_states_at_their_instants() -> None:
    readout = render_spec(_doc("state"), width=600).readout
    (lane,) = readout["states"]
    assert lane["points"][0] == [int(START.timestamp() * 1000), "off"] and len(lane["points"]) == 24


def _stepped(n: int):  # noqa: ANN202
    """A source that draws the first *n* readings and says the whole stretch's range."""
    def read(doc, data, state):  # noqa: ANN001, ANN202
        full = _doc(doc["kind"])["data"]["series"]
        return {"series": [{**s, "x": s["x"][:n], "y": s["y"][:n]} for s in full],
                "x_range": [XS[0], XS[-1]], "y_range": {"V": [1.0, 13.0]}}
    return read


@pytest.mark.parametrize("kind", ["line", "area", "step"])
def test_the_value_scale_is_the_same_at_every_step_of_a_stretch_drawn_in_steps(kind: str) -> None:
    doc = {**_doc(kind), "data": {"verb": {"name": "v", "params": {}}}}
    seen = set()
    for n in (2, 5, 11, 24):
        drawn = render_spec(doc, width=600, resolve=_stepped(n))
        scales = {(r["scale"]["lo"], r["scale"]["hi"]) for r in drawn.readout["series"]}
        ticks = tuple(re.findall(r'text-anchor="end">([^<]+)</text>', drawn.svg))
        seen.add((frozenset(scales), ticks, drawn.readout["plot"][1], drawn.readout["plot"][3]))
    assert len(seen) == 1, seen
    lo, hi = next(iter(next(iter(seen))[0]))
    assert lo <= 1.0 and hi >= 13.0


@pytest.mark.parametrize("kind", ["line", "area", "step"])
def test_a_picture_may_be_drawn_wider_than_a_card_for_a_stretch(kind: str) -> None:
    """A wider picture of a stretch, on the same value scale, whose marks and ticks a page lifts."""
    doc = {**_doc(kind), "data": {"verb": {"name": "v", "params": {}}}}
    card = render_spec(doc, width=600, resolve=_stepped(24))
    wide = render_spec(doc, width=4200, resolve=_stepped(24))
    assert 'width="4200"' in _root(wide.svg)
    assert wide.readout["series"][0]["scale"] == card.readout["series"][0]["scale"]
    assert wide.readout["plot"][2] > 3900


def test_a_reading_on_a_log_axis_is_never_rounded_to_nothing() -> None:
    points = [(START + timedelta(minutes=i), v) for i, v in enumerate([2000.0, 40.0, 0.6, 0.0042])]
    svg = render_svg([Series(name="Rate", unit="W", points=points)], title="Decay", log_units=("W",))
    reading = re.search(r'<g text-anchor="end" class="axk-label"[^>]*><title>Rate: ([^<]*)</title>', svg).group(1)
    assert reading.startswith("0.0042") or reading.startswith("4.2"), reading


def test_gaps_that_sit_together_share_one_label() -> None:
    marks = [{"type": "hatch", "from": XS[i], "to": XS[i], "axis": "x"} for i in range(2, 16)]
    svg = render_spec(_doc("line", marks=marks), width=600).svg
    at = sorted(float(x) for x in re.findall(r'<text class="axk-hatch-label" x="([\d.]+)"', svg))
    assert svg.count('class="axk-hatch"') == 14 and 1 <= len(at) < 14
    assert all(b - a >= HATCH_LABEL_GAP for a, b in zip(at, at[1:], strict=False))


@pytest.mark.parametrize("name", sorted(EXAMPLES))
@pytest.mark.parametrize("width", [372, 720])
def test_no_type_in_a_picture_is_under_eleven_pixels(name: str, width: int) -> None:
    svg = render_spec(EXAMPLES[name], width=width).svg
    sizes = [float(v) for v in re.findall(r'font-size="([\d.]+)"', svg)]
    assert sizes and min(sizes) >= 11, sorted(set(sizes))[:3]
