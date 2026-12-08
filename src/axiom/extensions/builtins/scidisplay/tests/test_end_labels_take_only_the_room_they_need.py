# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The end-of-line labels take the room they need and no more, at every size.

The right margin of a line, an area and a step is the widest label as drawn (a short name and
its reading), the leader and the edge: no floor, no budget for a reading nobody measured, no
band that grows with the canvas. The label says a short name and carries the full one for a
tooltip. Labels never overlap: they close up to a floor, and past it become a key under the
title, as they do when they would take more than a third of the width.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.scidisplay import unified_spec as us
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
from axiom.extensions.builtins.scidisplay.chart_svg import (
    LABEL_EDGE,
    LABEL_LEAD,
    LABEL_SHARE,
    label_width,
    short_names,
)

START = datetime(2026, 3, 4, 6, tzinfo=UTC)
XS = [(START + timedelta(minutes=10 * i)).isoformat() for i in range(12)]
NAMES = ["Inlet temperature 1", "Inlet temperature 2", "Outlet temperature", "Model outlet temperature (simulated)",
         "Tank level", "Pump speed", "Valve position", "Flow average"]
KINDS = ["line", "area", "step"]
WIDTHS = [400, 720, 1600, 2400]


def _doc(kind: str, names: list[str], *, title: str = "Loop", spread: float = 7.0, **more) -> dict:  # noqa: ANN003
    series = [{"name": n, "unit": "degC", "x": XS, "y": [20.0 + spread * k + 0.13 * i for i in range(12)]}
              for k, n in enumerate(names)]
    return {"schema_version": us.SCHEMA_VERSION, "id": f"t-{kind}", "kind": kind, "title": title,
            "data": {"series": series}, **more}


def _labels(svg: str) -> list[dict]:
    """Each direct label: its full name, what it says, its reading, its right edge and baseline."""
    found = re.findall(
        r'<g text-anchor="end" class="axk-label" data-full="([^"]*)"><title>([^<]*)</title>'
        r'<text x="([\d.]+)" y="([\d.]+)"[^>]*>([^<]*)<tspan[^>]*>([^<]*)</tspan>', svg)
    return [{"full": f, "title": t, "x": float(x), "y": float(y), "name": n, "reading": r}
            for f, t, x, y, n, r in found]


def _plot_right(svg: str, kind: str) -> float:
    """Where the plot ends: the root's plot box for a line, the clip path for the other kinds."""
    box = re.search(r'data-plot="([\d.]+) [\d.]+ ([\d.]+) ', svg)
    if box:
        return float(box.group(1)) + float(box.group(2))
    clip = re.search(r'<clipPath id="axk-plot-[^"]*"><path d="M([\d.]+),[\d.]+ h([\d.]+) ', svg)
    assert clip, f"no plot box in a {kind}"
    return float(clip.group(1)) + float(clip.group(2))


def _canvas(svg: str) -> float:
    return float(re.search(r'<svg[^>]* width="(\d+)"', svg).group(1))


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("width", WIDTHS)
def test_the_right_margin_is_the_widest_label_the_leader_and_the_edge(kind: str, width: int) -> None:
    svg = render_spec(_doc(kind, NAMES[:4]), width=width).svg
    labels = _labels(svg)
    assert len(labels) == 4
    widest = max(label_width(lb["name"], lb["reading"]) for lb in labels)
    margin = _canvas(svg) - _plot_right(svg, kind)
    need = widest + LABEL_LEAD + LABEL_EDGE
    assert need - 0.06 <= margin < need + 1.01  # the plot box is written to a tenth of a pixel


@pytest.mark.parametrize("kind", KINDS)
def test_the_margin_does_not_grow_with_the_canvas(kind: str) -> None:
    margins = {w: _canvas(svg) - _plot_right(svg, kind)
               for w in WIDTHS for svg in [render_spec(_doc(kind, NAMES[:4]), width=w).svg]}
    roomy = [m for w, m in margins.items() if w >= 720]
    assert max(roomy) - min(roomy) < 1.01, margins
    assert margins[400] <= 400 * LABEL_SHARE + 1, margins  # a narrow picture: the labels are cut to their share


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("width", [400, 2400])
def test_one_line_named_by_the_title_reserves_only_its_reading(kind: str, width: int) -> None:
    svg = render_spec(_doc(kind, ["Tank level"], title="Tank level"), width=width).svg
    (label,) = _labels(svg)
    assert label["name"] == "" and label["full"] == "Tank level"
    margin = _canvas(svg) - _plot_right(svg, kind)
    need = label_width("", label["reading"]) + LABEL_LEAD + LABEL_EDGE
    assert need - 0.06 <= margin < need + 1.01


def test_short_names_keep_the_word_that_tells_series_apart() -> None:
    assert short_names(["Inlet temperature 1", "Inlet temperature 2"]) == ["Inlet 1", "Inlet 2"]
    assert short_names(["Model outlet temperature (simulated)"]) == ["Model"]
    assert short_names(["Inlet temperature 1", "Model outlet temperature (simulated)"]) == ["Inlet 1", "Model"]
    assert short_names(["Loop inlet temperature", "Loop outlet temperature"]) == ["Inlet", "Outlet"]
    assert short_names(["Tank level"]) == ["Tank"]


def test_short_names_abbreviate_and_never_repeat() -> None:
    assert short_names(["Outlet temperature", "Outlet position"]) == ["Temp", "Pos"]
    assert short_names(["Flow", "Flow (simulated)"]) == ["Flow", "Flow (sim)"]
    assert short_names(["Model flow (simulated)", "Model level (simulated)"]) == ["Flow", "Level"]
    assert short_names(["Valve maximum", "Valve minimum", "Valve average", "Valve estimate"]) == [
        "Max", "Min", "Avg", "Est"]
    for group in (NAMES, NAMES[:4], ["a b c", "a b d", "a x c"], ["Rate 1", "Rate 1 (modelled)", "Rate 2"]):
        got = short_names(group)
        assert len({g.lower() for g in got}) == len(group), got
    assert short_names(["A long name", "B"], ["Given", ""]) == ["Given", "B"]
    cut = short_names(["Extraordinarily-long-single-word"])[0]
    assert cut.endswith("…") and len(cut) <= 12


@pytest.mark.parametrize("kind", KINDS)
def test_a_label_says_the_short_name_and_carries_the_full_one(kind: str) -> None:
    doc = _doc(kind, NAMES[:4])
    doc["data"]["series"][2]["short"] = "Out"
    rendered = render_spec(doc, width=720)
    by_full = {lb["full"]: lb for lb in _labels(rendered.svg)}
    assert set(by_full) == set(NAMES[:4])
    assert by_full["Inlet temperature 1"]["name"] == "Inlet 1"
    assert by_full["Outlet temperature"]["name"] == "Out"
    for full, label in by_full.items():
        assert label["title"] == f"{full}: {label['reading']}"
    # The description and the readout keep the full names.
    assert all(n in rendered.svg.split("</desc>")[0] for n in NAMES[:4])
    if rendered.readout:
        assert [s["name"] for s in rendered.readout["series"]] == NAMES[:4]


def _boxes(svg: str) -> list[tuple[float, float, float, float]]:
    """(left, top, right, bottom) of each direct label, from the same measure the renderer uses."""
    return [(lb["x"] - label_width(lb["name"], lb["reading"]), lb["y"] - 12.0, lb["x"], lb["y"] + 3.0)
            for lb in _labels(svg)]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("count", [2, 4, 8])
@pytest.mark.parametrize("width", [400, 720, 2400])
@pytest.mark.parametrize("spread", [0.0, 7.0])
def test_no_label_overlaps_another_or_the_plot(kind: str, count: int, width: int, spread: float) -> None:
    svg = render_spec(_doc(kind, NAMES[:count], spread=spread), width=width).svg
    boxes = _boxes(svg)
    keyed = svg.count('class="axk-label axk-key"')
    assert len(boxes) + keyed == count and (not boxes or not keyed)
    edge = _plot_right(svg, kind)
    for i, a in enumerate(boxes):
        assert a[0] >= edge + LABEL_LEAD - 0.6 and a[2] <= _canvas(svg)
        for b in boxes[i + 1:]:
            assert a[3] <= b[1] or b[3] <= a[1], (a, b)


@pytest.mark.parametrize("kind", KINDS)
def test_more_labels_than_the_plot_can_hold_apart_become_a_key_under_the_title(kind: str) -> None:
    svg = render_spec(_doc(kind, NAMES), width=720, height=160).svg
    assert not _labels(svg)
    keys = re.findall(r'<g class="axk-label axk-key" data-full="([^"]*)"><title>([^<]*)</title>', svg)
    assert [k[0] for k in keys] == NAMES and all(t.startswith(f"{f}: ") for f, t in keys)
    assert _canvas(svg) - _plot_right(svg, kind) <= 24


@pytest.mark.parametrize("kind", KINDS)
def test_a_narrow_card_gives_the_labels_their_share_of_the_width_at_most(kind: str) -> None:
    # 336 px: a label that would take more than its share loses its value, and then takes a
    # shorter name that is still its own (never two labels cut to the same text).
    wide = render_spec(_doc(kind, ["Extended outlet 1", "Extended outlet 2"]), width=336).svg
    assert len(_labels(wide)) == 2 and all(lb["reading"] == "" for lb in _labels(wide))
    assert sorted(lb["name"] for lb in _labels(wide)) == ["E 1", "E 2"]
    assert {lb["full"] for lb in _labels(wide)} == {"Extended outlet 1", "Extended outlet 2"}
    assert _canvas(wide) - _plot_right(wide, kind) <= 336 * LABEL_SHARE + 1
    fits = render_spec(_doc(kind, ["Up", "Down"]), width=336).svg
    assert sorted(lb["name"] for lb in _labels(fits)) == ["Down", "Up"]
    assert _canvas(fits) - _plot_right(fits, kind) <= 336 * LABEL_SHARE + 1
