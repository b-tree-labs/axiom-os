# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A reader turns one series of a chart off, and on again, without the chart being rebuilt.

The picture names every mark of a series (its line, its band, its end label and dot), so a page
can hide one where it stands. Asked with ``hide`` or ``only`` the server draws the chart without
the hidden series: no label room, no share of the value range. The readout lists every series
either way, each with a stable id and whether it is shown.
"""

from __future__ import annotations

import re

from axiom.extensions.builtins.scidisplay.chart_kinds import ALL_HIDDEN, render_spec

X = [f"2026-03-01T0{h}:00:00+00:00" for h in range(6)]


def _doc(kind: str = "line") -> dict:
    return {
        "schema_version": "2.0", "id": "two-flows", "kind": kind, "title": "Two flows",
        "data": {"series": [
            {"id": "plant:flow_a", "name": "Flow A", "unit": "L/min", "x": X, "y": [1, 2, 3, 4, 5, 6],
             "low": [0.5, 1.5, 2.5, 3.5, 4.5, 5.5], "high": [1.5, 2.5, 3.5, 4.5, 5.5, 6.5], "band_label": "±1σ"},
            {"id": "plant:flow_b", "name": "Flow B with a long name", "unit": "L/min", "x": X,
             "y": [100, 200, 300, 400, 500, 900]},
        ]},
    }


def _marks(svg: str) -> str:
    return svg[svg.index('<g class="axk-marks"'):svg.index('<g class="axk-end-labels"')]


def _plot(svg: str) -> list[float]:
    return [float(v) for v in re.search(r'data-plot="([^"]+)"', svg).group(1).split()]


def test_each_series_marks_are_in_a_group_that_names_it() -> None:
    svg = render_spec(_doc(), width=700).svg
    marks = _marks(svg)
    # The line of each series is inside a group of that series, inside the marks.
    for sid in ("plant:flow_a", "plant:flow_b"):
        group = re.search(rf'<g class="axk-series" data-series="{sid}"[^>]*>(?:(?!</g>).)*<polyline', marks, re.S)
        assert group, f"{sid}: its line is not in its own group"
    # Its band is in a group of the same series, under the lines.
    band = re.search(r'<g class="axk-series" data-series="plant:flow_a"[^>]*data-layer="band"><polygon class="axk-band"', marks)
    assert band and marks.index(band.group(0)) < marks.index("<polyline")
    # No line is loose among the marks: every one has a series group for a parent.
    assert not re.search(r'</g>\s*<polyline', marks)
    # The end label says whose it is too.
    assert re.search(r'class="axk-end-label" data-series="plant:flow_a"><g text-anchor="end" class="axk-label" data-full="Flow A"', svg)


def test_a_step_chart_groups_each_series_too() -> None:
    svg = render_spec(_doc("step"), width=700).svg
    assert re.search(r'<g class="axk-series" data-series="plant:flow_b"[^>]*>\s*<path', svg)
    assert 'class="axk-end-label" data-series="plant:flow_a"><g text-anchor="end" class="axk-label" data-full="Flow A"' in svg


def test_the_readout_lists_every_series_with_an_id_and_whether_it_is_shown() -> None:
    rows = render_spec(_doc(), width=700).readout["series"]
    assert [(r["id"], r["visible"], r["role"], r["unit"]) for r in rows] == [
        ("plant:flow_a", True, "measured", "L/min"), ("plant:flow_b", True, "measured", "L/min")]
    assert all(r["label"] and r["short"] and r["name"] for r in rows)
    # A series with no id is called by its name.
    doc = _doc()
    for s in doc["data"]["series"]:
        del s["id"]
    assert [r["id"] for r in render_spec(doc, width=700).readout["series"]] == ["Flow A", "Flow B with a long name"]


def test_a_hidden_series_is_not_drawn_takes_no_room_and_is_still_listed() -> None:
    whole = render_spec(_doc(), width=700)
    less = render_spec(_doc(), width=700, hide=["plant:flow_b"])
    assert 'data-series="plant:flow_b"' not in less.svg and "Flow B" not in less.svg
    rows = {r["id"]: r for r in less.readout["series"]}
    assert rows["plant:flow_b"]["visible"] is False and rows["plant:flow_b"]["points"] == []
    assert rows["plant:flow_a"]["visible"] is True and rows["plant:flow_a"]["points"]
    # The value axis is the shown series' own: it no longer reaches the hidden one's 900.
    assert rows["plant:flow_a"]["scale"]["hi"] < 10 < {r["id"]: r for r in whole.readout["series"]}["plant:flow_a"]["scale"]["hi"]
    # The plot takes the room the longer label no longer needs.
    assert _plot(less.svg)[2] > _plot(whole.svg)[2]
    # The drawn ones come first, as drawn; the place each had among all of them is said.
    assert [(r["id"], r["order"]) for r in less.readout["series"]] == [("plant:flow_a", 0), ("plant:flow_b", 1)]


def test_only_draws_the_series_it_names() -> None:
    got = render_spec(_doc(), width=700, only=["plant:flow_b"])
    assert [(r["id"], r["visible"]) for r in got.readout["series"]] == [("plant:flow_b", True), ("plant:flow_a", False)]
    assert 'data-series="plant:flow_a"' not in got.svg


def test_an_id_the_chart_does_not_have_is_said_not_refused() -> None:
    got = render_spec(_doc(), width=700, hide=["plant:nothing"])
    assert any("plant:nothing" in n and "ignored" in n for n in got.notes)
    assert all(r["visible"] for r in got.readout["series"])


def test_a_chart_with_every_series_hidden_keeps_its_place_and_says_so() -> None:
    got = render_spec(_doc(), width=700, hide=["plant:flow_a", "plant:flow_b"])
    assert ALL_HIDDEN in got.svg and "<polyline" not in got.svg
    assert [r["visible"] for r in got.readout["series"]] == [False, False]
