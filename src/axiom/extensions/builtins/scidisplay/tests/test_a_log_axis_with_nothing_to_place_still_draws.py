# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A line over time on a log axis whose every reading is zero or below is still a figure.

No reading can be placed, so no unit had a scale and the renderer raised ``KeyError('')``: a
day spent at zero, or the first moments of a replay before a level rises, took the chart down
with it. It now draws the axis, shows the readings along its floor and says how many there are.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from axiom.extensions.builtins.scidisplay import unified_spec as us
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

T0 = datetime(2026, 9, 9, tzinfo=UTC)
XS = [(T0 + timedelta(minutes=i)).isoformat() for i in range(30)]


def _doc(ys: list[float | None]) -> dict:
    return {"schema_version": us.SCHEMA_VERSION, "id": "p", "kind": "line", "title": "Level",
            "axes": {"y": {"type": "log"}},
            "data": {"series": [{"name": "A", "unit": "percent", "x": XS, "y": ys}]}}


def test_a_log_line_of_zeros_draws_the_axis_and_says_where_the_readings_are() -> None:
    drawn = render_spec(_doc([0.0] * 30), width=600)
    assert "<svg" in drawn.svg and "30 readings at or below zero are shown along the bottom" in drawn.svg
    assert len(drawn.readout["series"][0]["points"]) == 30, "the readings are still handed over"


def test_a_log_line_with_one_reading_above_zero_is_scaled_to_it() -> None:
    drawn = render_spec(_doc([0.0] * 29 + [40.0]), width=600)
    assert "29 readings at or below zero" in drawn.svg
