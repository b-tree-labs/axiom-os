# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Tests for cron-cadence next_fire_at computation.

Per spec-axiom-schedule §6.2: only 5-field POSIX form accepted.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.schedule.api import Cadence
from axiom.extensions.builtins.schedule.cadence import compute_next_fire_at
from axiom.extensions.builtins.schedule.manifest import parse_manifest_block


NOW = datetime(2026, 5, 31, 12, 0, 0, tzinfo=UTC)


def test_cron_hourly_next_fire_is_top_of_next_hour():
    pytest.importorskip("croniter")
    cadence = Cadence(kind="cron", cron="0 * * * *")
    nxt = compute_next_fire_at(cadence, last_fire=None, now=NOW)
    assert nxt == datetime(2026, 5, 31, 13, 0, 0, tzinfo=UTC)


def test_cron_six_field_seconds_precision_rejected_at_manifest_parse():
    block = {
        "name": "bad",
        "action": "x.y",
        "cadence": {"kind": "cron", "cron": "*/5 * * * * *"},
    }
    with pytest.raises(ValueError, match="5-field POSIX"):
        parse_manifest_block(block)


def test_cron_missing_expr_raises():
    cadence = Cadence(kind="cron", cron=None)
    with pytest.raises(ValueError, match="cron"):
        compute_next_fire_at(cadence, last_fire=None, now=NOW)


def test_chicago_daily_750_is_1350_utc_in_winter():
    """07:50 America/Chicago in January is 13:50 UTC (CST, UTC-6)."""
    pytest.importorskip("croniter")
    cadence = Cadence(kind="cron", cron="50 7 * * *", tz="America/Chicago")
    nxt = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
    )
    assert nxt == datetime(2026, 1, 15, 13, 50, tzinfo=UTC)


def test_chicago_daily_750_is_1250_utc_in_summer():
    """07:50 America/Chicago in July is 12:50 UTC (CDT, UTC-5)."""
    pytest.importorskip("croniter")
    cadence = Cadence(kind="cron", cron="50 7 * * *", tz="America/Chicago")
    nxt = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 7, 15, 0, 0, tzinfo=UTC)
    )
    assert nxt == datetime(2026, 7, 15, 12, 50, tzinfo=UTC)


def test_chicago_daily_750_across_spring_forward():
    """The morning after the spring-forward is 07:50 CDT, not 07:50 UTC.

    2026-03-08 clocks jump 02:00 CST to 03:00 CDT. 07:50 still exists.
    Saturday 14:00 UTC is 08:00 CST, after that morning's fire, so the next
    fire is Sunday 07:50 CDT = 12:50 UTC. Earlier the same Saturday, 13:00 UTC
    is 07:00 CST, so the next fire is still that morning in CST.
    """
    pytest.importorskip("croniter")
    cadence = Cadence(kind="cron", cron="50 7 * * *", tz="America/Chicago")
    after = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 3, 7, 14, 0, tzinfo=UTC)
    )
    before = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 3, 7, 13, 0, tzinfo=UTC)
    )
    assert after == datetime(2026, 3, 8, 12, 50, tzinfo=UTC)
    assert before == datetime(2026, 3, 7, 13, 50, tzinfo=UTC)


def test_chicago_daily_750_across_fall_back():
    """The morning after the fall-back is 07:50 CST.

    2026-11-01 clocks return 02:00 CDT to 01:00 CST. Saturday 13:00 UTC is
    08:00 CDT, after that morning's fire. The next fire is Sunday 07:50 CST
    = 13:50 UTC.
    """
    pytest.importorskip("croniter")
    cadence = Cadence(kind="cron", cron="50 7 * * *", tz="America/Chicago")
    nxt = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 10, 31, 13, 0, tzinfo=UTC)
    )
    assert nxt == datetime(2026, 11, 1, 13, 50, tzinfo=UTC)


def test_chicago_sunday_evening_weekly_in_winter_and_summer():
    """Sunday 18:00 is the sample evening. It is not a minute already chosen.

    Winter Sunday 18:00 CST is 00:00 UTC Monday. Summer Sunday 18:00 CDT is
    23:00 UTC the same Sunday.
    """
    pytest.importorskip("croniter")
    cadence = Cadence(kind="cron", cron="0 18 * * 0", tz="America/Chicago")
    winter = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 1, 17, 0, 0, tzinfo=UTC)
    )
    summer = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 7, 11, 0, 0, tzinfo=UTC)
    )
    assert winter == datetime(2026, 1, 19, 0, 0, tzinfo=UTC)
    assert summer == datetime(2026, 7, 12, 23, 0, tzinfo=UTC)


def test_ambiguous_hour_fires_both_folds_in_order():
    """Fall-back 01:30 happens twice. The earlier offset comes first."""
    pytest.importorskip("croniter")
    cadence = Cadence(kind="cron", cron="30 1 * * *", tz="America/Chicago")
    first = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 11, 1, 5, 0, tzinfo=UTC)
    )
    second = compute_next_fire_at(cadence, last_fire=first, now=first)
    assert first == datetime(2026, 11, 1, 6, 30, tzinfo=UTC)
    assert second == datetime(2026, 11, 1, 7, 30, tzinfo=UTC)


def test_skipped_spring_forward_hour_is_not_a_nonexistent_local_time():
    """02:30 does not exist on the spring-forward morning. The next fire does."""
    pytest.importorskip("croniter")
    from zoneinfo import ZoneInfo

    cadence = Cadence(kind="cron", cron="30 2 * * *", tz="America/Chicago")
    nxt = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 3, 8, 6, 0, tzinfo=UTC)
    )
    assert nxt == datetime(2026, 3, 8, 8, 0, tzinfo=UTC)
    local = nxt.astimezone(ZoneInfo("America/Chicago"))
    assert (local.hour, local.minute) == (3, 0)


def test_unknown_timezone_is_rejected():
    pytest.importorskip("croniter")
    cadence = Cadence(kind="cron", cron="0 * * * *", tz="Not/AZone")
    with pytest.raises(ValueError, match="timezone"):
        compute_next_fire_at(cadence, last_fire=None, now=NOW)


def test_rrule_byhour_uses_the_schedule_zone():
    """The same stored zone was ignored for rrules. 07:50 Chicago is not 07:50 UTC."""
    cadence = Cadence(
        kind="rrule",
        rrule="FREQ=DAILY;BYHOUR=7;BYMINUTE=50;BYSECOND=0",
        tz="America/Chicago",
        not_before=datetime(2026, 1, 15, 0, 0, tzinfo=UTC),
    )
    winter = compute_next_fire_at(
        cadence, last_fire=None, now=datetime(2026, 1, 15, 0, 0, tzinfo=UTC)
    )
    summer_cadence = Cadence(
        kind="rrule",
        rrule="FREQ=DAILY;BYHOUR=7;BYMINUTE=50;BYSECOND=0",
        tz="America/Chicago",
        not_before=datetime(2026, 7, 15, 0, 0, tzinfo=UTC),
    )
    summer = compute_next_fire_at(
        summer_cadence, last_fire=None, now=datetime(2026, 7, 15, 0, 0, tzinfo=UTC)
    )
    assert winter == datetime(2026, 1, 15, 13, 50, tzinfo=UTC)
    assert summer == datetime(2026, 7, 15, 12, 50, tzinfo=UTC)
