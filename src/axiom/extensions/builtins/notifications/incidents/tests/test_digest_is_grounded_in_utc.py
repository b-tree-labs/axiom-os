# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Every instant is UTC; local time is only configured and shown.

A person configures a wall-clock slot in their own zone ("Tue 09:30", America/Chicago). The
slot is turned into a UTC instant where it is used; what is stored, compared and keyed (the
dedup key that marks a slot used) is that UTC instant. What a person reads shows local time
with the zone's abbreviation, then the UTC time in parentheses (one shared formatter,
:func:`axiom.extensions.builtins.notifications.times.say_instant`). Across a daylight-saving change the local time stays 9:30 and
the UTC instant moves by an hour, and each week's slot is used exactly once.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest

from axiom.extensions.builtins.notifications.incidents.weekly import (
    Cadence,
    footer,
    slot_key,
)
from axiom.extensions.builtins.notifications.times import say_instant

CHICAGO = Cadence(timezone="America/Chicago", weekday=1, at=time(9, 30))


@pytest.mark.parametrize(
    ("before", "after", "said_before", "said_after"),
    [
        # US spring change, Sunday 2027-03-14: CST (UTC-6) to CDT (UTC-5).
        (
            datetime(2027, 3, 9, 15, 30, tzinfo=UTC),
            datetime(2027, 3, 16, 14, 30, tzinfo=UTC),
            "Tue Mar 9, 9:30 AM CST (15:30 UTC)",
            "Tue Mar 16, 9:30 AM CDT (14:30 UTC)",
        ),
        # US autumn change, Sunday 2026-11-01: CDT to CST.
        (
            datetime(2026, 10, 27, 14, 30, tzinfo=UTC),
            datetime(2026, 11, 3, 15, 30, tzinfo=UTC),
            "Tue Oct 27, 9:30 AM CDT (14:30 UTC)",
            "Tue Nov 3, 9:30 AM CST (15:30 UTC)",
        ),
    ],
)
def test_slots_are_utc_instants_across_a_daylight_saving_change(
    before: datetime, after: datetime, said_before: str, said_after: str
) -> None:
    # The slot is the UTC instant of 9:30 local, on each side of the change.
    assert CHICAGO.latest_slot(before + timedelta(minutes=1)) == before
    assert CHICAGO.next_slot(before) == after
    assert CHICAGO.latest_slot(after + timedelta(hours=2)) == after
    for slot in (before, after):
        assert slot.tzinfo is UTC
        # The key that marks a slot used is the UTC instant, never the local time.
        assert slot_key("@a:site", slot).endswith(slot.strftime("%Y-%m-%dT%H:%MZ"))
    assert slot_key("@a:site", before) != slot_key("@a:site", after)
    # What a person reads is local, with the zone's abbreviation.
    assert CHICAGO.say(before) == said_before
    assert footer(CHICAGO, before) == f"Next digest: {said_after}."


def test_each_week_across_a_change_is_one_slot() -> None:
    """Checked every 15 minutes for three weeks over the spring change, the slots found are
    exactly one per week, each 9:30 local."""
    now = datetime(2027, 3, 4, tzinfo=UTC)
    seen = set()
    while now < datetime(2027, 3, 25, tzinfo=UTC):
        seen.add(CHICAGO.latest_slot(now))
        now += timedelta(minutes=15)
    slots = sorted(seen)
    assert [s.astimezone(CHICAGO.zone).strftime("%a %H:%M") for s in slots] == ["Tue 09:30"] * 4
    assert [s.strftime("%H:%M") for s in slots] == ["15:30", "15:30", "14:30", "14:30"]


def test_a_naive_instant_is_refused() -> None:
    """A naive datetime has no zone, so it cannot be an instant: refuse it rather than read
    it as the machine's local time."""
    with pytest.raises(ValueError, match="UTC"):
        CHICAGO.latest_slot(datetime(2027, 3, 9, 15, 30))
    with pytest.raises(ValueError, match="UTC"):
        CHICAGO.next_slot(datetime(2027, 3, 9, 15, 30))


@pytest.mark.parametrize(
    ("at", "zone", "said"),
    [
        # Local first, UTC in parentheses.
        (
            datetime(2026, 12, 15, 15, 30, tzinfo=UTC),
            "America/Chicago",
            "Tue Dec 15, 9:30 AM CST (15:30 UTC)",
        ),
        # The UTC date differs: name its day.
        (
            datetime(2026, 12, 15, 2, 0, tzinfo=UTC),
            "America/Chicago",
            "Mon Dec 14, 8:00 PM CST (Tue 02:00 UTC)",
        ),
        # The reader's zone is UTC: said once, no parentheses.
        (datetime(2026, 12, 15, 9, 30, tzinfo=UTC), "UTC", "Tue Dec 15, 09:30 UTC"),
        # A daylight-saving date.
        (
            datetime(2027, 7, 6, 14, 30, tzinfo=UTC),
            "America/Chicago",
            "Tue Jul 6, 9:30 AM CDT (14:30 UTC)",
        ),
    ],
)
def test_one_formatter_says_local_time_then_utc(at: datetime, zone: str, said: str) -> None:
    assert say_instant(at, zone) == said
    with pytest.raises(ValueError, match="UTC"):
        say_instant(at.replace(tzinfo=None), zone)
