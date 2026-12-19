# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""On a log axis, a reading at or below zero is shown along the floor, not drawn as a gap.

Owner, 2026-12-04: a mostly-off day on a log axis had 158 readings at or below zero, each drawn
as a gap, so the line shattered into many short pieces and lone dots ("bubbles"). A logarithm
cannot place zero, and a point on the line at the floor would claim a value nobody read. So the
reading is a thin tick band along the bottom of the plot, a different mark from the line, and two
runs of the line separated only by such readings are joined by a dotted segment at the floor.
A missing reading is still a gap: nothing was read there.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from axiom.extensions.builtins.scidisplay.chart_svg import Series, render_svg

T0 = datetime(2026, 9, 30, tzinfo=UTC)


def _svg(values: list[float | None]) -> str:
    points = [(T0 + timedelta(minutes=i), v) for i, v in enumerate(values)]
    return render_svg([Series(name="P", points=points, unit="W")], title="t", log_units=("W",))


def _floor(svg: str) -> list[str]:
    return re.findall(r'<rect class="axk-floor"[^>]*/>', svg)


def _joins(svg: str) -> list[str]:
    return re.findall(r'<path class="axk-floor-join"[^>]*/>', svg)


def _solid(svg: str) -> int:
    return svg.count("<polyline")


def _lone(svg: str) -> list[str]:
    return re.findall(r"<circle cx=\"[\d.]+\" cy=\"[\d.]+\" r=\"[\d.]+\"[^>]*/>", svg)


def _plot_bottom(svg: str) -> float:
    x, y, w, h = (float(v) for v in re.search(r'data-plot="([\d. ]+)"', svg).group(1).split())
    return y + h


def _notes(svg: str) -> list[str]:
    return re.findall(r'font-style="italic">([^<]+)<', svg)


def test_zeros_are_a_floor_band_not_a_gap():
    svg = _svg([5.0, 6.0, 0.0, 0.0, 7.0, 8.0, None, 9.0, 10.0, -1.0, 11.0, 12.0])
    assert len(_floor(svg)) == 2, "one band per stretch of readings at or below zero"
    bottom = _plot_bottom(svg)
    for band in _floor(svg):
        y = float(re.search(r' y="([\d.]+)"', band).group(1))
        h = float(re.search(r' height="([\d.]+)"', band).group(1))
        assert h <= 4 and abs((y + h) - bottom) < 0.6, "thin, along the bottom of the plot"


def test_two_runs_separated_only_by_zeros_are_joined_at_the_floor_and_a_real_gap_stays():
    svg = _svg([5.0, 6.0, 0.0, 0.0, 7.0, 8.0, None, 9.0, 10.0, -1.0, 11.0, 12.0])
    assert _solid(svg) == 4, "the line itself still breaks: a zero is not a reading on the line"
    joins = _joins(svg)
    assert len(joins) == 2, "across the zeros, never across the missing reading"
    bottom = _plot_bottom(svg)
    for j in joins:
        assert "stroke-dasharray" in j
        ys = [float(v) for v in re.findall(r"[ML ]?[\d.]+,([\d.]+)", re.search(r' d="([^"]+)"', j).group(1))]
        assert any(abs(y - bottom) < 3 for y in ys), "the join runs along the floor"


def test_a_lone_reading_between_zeros_is_not_a_bubble():
    svg = _svg([0.0, 2.0, 0.0, 3.0, 0.0, 4.0, 0.0])
    assert _lone(svg) == [], "the joins pass through it; a dot there read as a bubble"
    assert len(_joins(svg)) == 2


def test_the_note_says_plainly_where_they_are():
    svg = _svg([1.0, 0.0, 0.0, 100.0])
    assert "2 readings at or below zero are shown along the bottom" in _notes(svg)
    one = _svg([1.0, 0.0, 100.0])
    assert "1 reading at or below zero is shown along the bottom" in _notes(one)


def test_a_linear_axis_is_unchanged():
    points = [(T0 + timedelta(minutes=i), v) for i, v in enumerate([1.0, 0.0, 3.0])]
    svg = render_svg([Series(name="P", points=points, unit="W")], title="t")
    assert _floor(svg) == [] and _joins(svg) == [] and _solid(svg) == 1
