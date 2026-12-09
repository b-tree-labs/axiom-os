# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A scatter is zoomed by drawing it again over a box of both axes, never by stretching the picture.

A reader drags a box over a scatter and both axes zoom to it; with the modifier the box is moved
(a pan); the wheel zooms about the pointer. The page asks; the renderer draws. So the ticks under a
zoomed scatter are the renderer's own, true for the numbers they name, and the page learns where
each axis now is from the figure itself (``data-x-domain``, ``data-y-domain``), as it learns where
the plot is from ``data-plot``.

- SZ-1  a scatter says the numbers each axis spans, as it says where its plot is
- SZ-2  a view draws both axes over the box asked for, with ticks inside it
- SZ-3  a point outside the view is left out of the picture, not merely hidden under the frame
- SZ-4  a view is a view of the chart, not another chart: the spec id does not change
- SZ-5  a view a scatter cannot take is said in a note and not applied
- SZ-6  a log axis says so, and is zoomed in its own terms
- SZ-7  a scatter over categories says no x span: there is nothing on it to zoom
- SZ-8  a view on a kind that does not take one is said in a note
"""

from __future__ import annotations

import re

from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec


def _spec(**over):
    doc = {
        "schema_version": "2.0", "kind": "scatter", "title": "Change against load",
        "data": {"series": [
            {"name": "2026-03-02", "unit": "cents", "x": [10.0, 200.0, 400.0], "y": [-3.0, -60.0, -120.0]},
            {"name": "2026-03-03", "unit": "cents", "x": [20.0, 300.0, 900.0], "y": [-6.0, -90.0, -270.0]},
        ]},
        "axes": {"x": {"type": "linear", "title": "Load kw", "unit": "kW"}, "y": {"title": "change", "unit": "cents"}},
    }
    doc.update(over)
    return doc


def _domain(svg: str, axis: str) -> tuple[str, float, float] | None:
    root = svg[: svg.index(">")]
    m = re.search(rf'data-{axis}-domain="(\w+) (\S+) (\S+)"', root)
    return (m.group(1), float(m.group(2)), float(m.group(3))) if m else None


def _box(svg: str) -> tuple[float, float, float, float]:
    m = re.search(r'data-plot="([\d.]+) ([\d.]+) ([\d.]+) ([\d.]+)"', svg)
    assert m, "no plot box"
    return tuple(float(g) for g in m.groups())  # type: ignore[return-value]


def _circles(svg: str) -> list[tuple[float, float]]:
    return [(float(a), float(b)) for a, b in re.findall(r'<circle[^>]*cx="([\d.]+)" cy="([\d.]+)"', svg)]


def _x_ticks(svg: str) -> list[str]:
    group = re.search(r'<g class="axk-xticks">(.*?)</g>', svg, re.S)
    assert group
    return re.findall(r">([^<]+)</text>", group.group(1))


def test_sz1_a_scatter_says_the_numbers_each_axis_spans():
    svg = render_spec(_spec(), width=720).svg
    x, y = _domain(svg, "x"), _domain(svg, "y")
    assert x and y, "the root names both spans"
    assert x[0] == "linear" and x[1] < 10.0 and x[2] > 900.0  # padded past the outermost points
    assert y[0] == "linear" and y[1] < -270.0 and y[2] > -3.0


def test_sz2_a_view_draws_both_axes_over_the_box_asked_for():
    svg = render_spec(_spec(), width=720, view={"x": [100, 400], "y": [-130, -50]}).svg
    assert _domain(svg, "x") == ("linear", 100.0, 400.0)
    assert _domain(svg, "y") == ("linear", -130.0, -50.0)
    ticks = [float(t.replace(",", "")) for t in _x_ticks(svg)]
    assert ticks and all(100 <= t <= 400 for t in ticks), ticks  # the renderer's own ticks, inside the box


def test_sz3_a_point_outside_the_view_is_left_out():
    whole = render_spec(_spec(), width=720).svg
    zoomed = render_spec(_spec(), width=720, view={"x": [100, 400], "y": [-130, -50]}).svg
    assert len(_circles(whole)) == 6
    # In the box: (200, -60), (300, -90), (400, -120). Not focusable, not said: absent.
    assert len(_circles(zoomed)) == 3
    left, top, width, height = _box(zoomed)
    for cx, cy in _circles(zoomed):
        assert left - 0.5 <= cx <= left + width + 0.5 and top - 0.5 <= cy <= top + height + 0.5


def test_sz4_a_view_is_a_view_of_the_chart_not_another_chart():
    whole = render_spec(_spec(), width=720)
    zoomed = render_spec(_spec(), width=720, view={"x": [100, 400], "y": [-130, -50]})
    assert zoomed.spec_id == whole.spec_id


def test_sz5_a_view_a_scatter_cannot_take_is_said_and_not_applied():
    whole = render_spec(_spec(), width=720).svg
    for bad in ({"x": [400, 100]}, {"y": ["low", "high"]}, {"x": [1, float("nan")]}, {"x": [5]}):
        got = render_spec(_spec(), width=720, view=bad)
        assert _domain(got.svg, "x") == _domain(whole, "x"), bad
        assert _domain(got.svg, "y") == _domain(whole, "y"), bad
        assert any("view" in n for n in got.notes), (bad, got.notes)


def test_sz6_a_log_axis_says_so_and_is_zoomed_in_its_own_terms():
    doc = _spec()
    doc["data"]["series"] = [{"name": "a", "x": [1, 2, 3, 4], "y": [1.0, 10.0, 100.0, 1000.0]}]
    doc["axes"] = {"x": {"type": "linear"}, "y": {"type": "log"}}
    svg = render_spec(doc, width=720).svg
    assert _domain(svg, "y") == ("log", 1.0, 1000.0)
    zoomed = render_spec(doc, width=720, view={"y": [5, 500]}).svg
    assert _domain(zoomed, "y") == ("log", 5.0, 500.0)
    refused = render_spec(doc, width=720, view={"y": [-5, 500]})  # nothing at or below zero on a log axis
    assert _domain(refused.svg, "y") == ("log", 1.0, 1000.0)
    assert any("view" in n for n in refused.notes)


def test_sz7_a_scatter_over_categories_says_no_x_span():
    doc = _spec()
    doc["axes"]["x"] = {"type": "category"}
    doc["data"]["series"] = [{"name": "a", "x": ["north", "south"], "y": [1.0, 2.0]}]
    svg = render_spec(doc, width=720).svg
    assert _domain(svg, "x") is None
    assert _domain(svg, "y") is not None


def test_sz8_a_view_on_a_kind_that_does_not_take_one_is_said():
    doc = {"schema_version": "2.0", "kind": "pie", "title": "Share",
           "data": {"series": [{"name": "s", "x": ["a", "b"], "y": [1, 2]}]}}
    got = render_spec(doc, width=480, view={"x": [0, 1], "y": [0, 1]})
    assert any("view" in n for n in got.notes)
