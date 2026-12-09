# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Time ticks are round on the clock the axis is labelled in, not on UTC's.

A tick was placed at a round multiple of the step counted from the UTC epoch and then labelled in
the instant's own offset. Six-hour ticks on a day five hours behind UTC landed on 01:00, 07:00,
13:00 and 19:00: round nowhere a reader could see. They are now round on the labelled clock, and a
window that is exactly one calendar day ends at 24:00, not at the next day's 00:00.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from axiom.extensions.builtins.scidisplay import unified_spec as us
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
from axiom.extensions.builtins.scidisplay.chart_svg import _time_labels, _time_ticks


def _clock(offset_h: float, hours: float = 24.0, start_h: float = 0.0) -> list[str]:
    tz = timezone(timedelta(hours=offset_h))
    start = datetime(2026, 9, 10, tzinfo=tz) + timedelta(hours=start_h)
    ticks, step = _time_ticks(start, start + timedelta(hours=hours))
    return [label for label, _ in _time_labels(ticks, step)]


@pytest.mark.parametrize("offset_h", [0, -5, -6, 1, 5.5, 9])
def test_a_calendar_day_is_ticked_every_six_hours_of_its_own_clock(offset_h: float) -> None:
    assert _clock(offset_h) == ["00:00", "06:00", "12:00", "18:00", "24:00"]


def test_a_window_that_starts_off_the_hour_keeps_its_edge_and_round_ticks_between() -> None:
    assert _clock(-5, hours=24, start_h=2.5) == ["02:30", "06:00", "12:00", "18:00", "00:00", "02:30"]
    assert _clock(-5, hours=3, start_h=9) == ["09:00", "10:00", "11:00", "12:00"]


def test_utc_axes_are_as_they_were() -> None:
    start = datetime(2026, 9, 10, 14, 6, tzinfo=UTC)
    ticks, step = _time_ticks(start, start + timedelta(hours=4))
    assert [t.strftime("%H:%M") for t in ticks] == ["14:06", "15:00", "16:00", "17:00", "18:00", "18:06"]


def test_only_a_whole_calendar_day_ends_at_24() -> None:
    tz = timezone(timedelta(hours=-5))
    start = datetime(2026, 9, 10, tzinfo=tz)
    day, _ = _time_ticks(start, start + timedelta(days=1))
    labels = _time_labels(day, 6 * 3600.0)
    assert labels[0] == ("00:00", "10 Sep") and labels[-1] == ("24:00", ""), "24:00 is still the 10th"
    late, step = _time_ticks(start + timedelta(hours=12), start + timedelta(days=1))
    assert _time_labels(late, step)[-1] == ("24:00", "")
    two, step = _time_ticks(start, start + timedelta(days=2))
    assert _time_labels(two, step)[-1] == ("00:00", "12 Sep"), "two days end on a named midnight"


@pytest.mark.parametrize("kind", ["line", "area", "step"])
def test_a_day_chart_in_a_site_s_offset_reads_00_06_12_18_24(kind: str) -> None:
    import re

    tz = timezone(timedelta(hours=-5))
    start = datetime(2026, 9, 10, tzinfo=tz)
    xs = [(start + timedelta(minutes=30 * i)).isoformat() for i in range(16, 40)]
    doc = {"schema_version": us.SCHEMA_VERSION, "id": f"d-{kind}", "kind": kind, "title": "Level",
           "axes": {"x": {"range": [start.isoformat(), (start + timedelta(days=1)).isoformat()]}},
           "data": {"series": [{"name": "A", "unit": "V", "x": xs, "y": [float(i % 7) for i in range(24)]}]}}
    svg = render_spec(doc, width=900).svg
    assert re.findall(r">(\d\d:\d\d)(?: \d\d \w{3})?<", svg) == ["00:00", "06:00", "12:00", "18:00", "24:00"]
