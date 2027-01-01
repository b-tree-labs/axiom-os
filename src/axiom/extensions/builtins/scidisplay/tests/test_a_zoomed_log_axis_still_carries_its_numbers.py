# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A log axis zoomed to less than a decade still says its numbers.

A log axis is ticked at its decades. A reader who zooms it to a range between two decades
(2 to 8, say) used to get an axis with no number on it at all: every decade fell outside the
plot. Such an axis is now ticked at 1, 2 and 5 within the decade, and at ordinary round
numbers when the range is narrower than that, so a zoomed axis always carries at least two
numbers inside the plot.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.scidisplay.chart_svg import Series, _log_ticks, render_svg

T0 = datetime(2026, 9, 25, tzinfo=UTC)


def _inside(low: float, high: float) -> list[float]:
    return [t for t in _log_ticks(low, high) if low <= t <= high]


def test_a_range_over_several_decades_is_ticked_at_its_decades() -> None:
    assert _inside(0.5, 2000.0) == [1.0, 10.0, 100.0, 1000.0]


def test_a_range_between_two_decades_is_ticked_at_one_two_and_five() -> None:
    assert _inside(150.0, 800.0) == [200.0, 500.0]
    assert _inside(1.5e5, 9.0e5) == [2.0e5, 5.0e5]


def test_a_range_holding_one_decade_gets_its_neighbours_too() -> None:
    assert _inside(30.0, 300.0) == [50.0, 100.0, 200.0]


def test_a_range_narrower_than_a_step_gets_round_numbers() -> None:
    ticks = _inside(250.0, 290.0)
    assert len(ticks) >= 2
    assert all(t == round(t, 6) and t % 5 == 0 for t in ticks)


@pytest.mark.parametrize(("low", "high"), [
    (2.0, 8.0), (2.1, 4.9), (5.1, 9.9), (0.00021, 0.00049), (3.0e5, 3.2e5),
    (9.0e5, 1.1e6), (1.0, 10.0), (0.6, 1.2), (7.3, 7.4), (1e-9, 3e-9),
])
def test_any_zoomed_range_has_at_least_two_ticks_inside_it(low: float, high: float) -> None:
    ticks = _inside(low, high)
    assert len(ticks) >= 2, f"{low}..{high} is ticked at {ticks}"
    assert all(t > 0 for t in ticks)
    assert ticks == sorted(set(ticks))


def test_the_drawn_axis_of_a_zoomed_log_chart_has_labelled_ticks() -> None:
    points = [(T0 + timedelta(minutes=i), 1000.0 * (i + 1)) for i in range(60)]
    svg = render_svg(
        [Series(name="Level", unit="W", points=points)],
        log_units=("W",), asked_extent={"W": (150_000.0, 800_000.0)},
    )
    labels = re.findall(r'text-anchor="end">([^<]+)</text>', svg)
    assert "200k" in labels and "500k" in labels
