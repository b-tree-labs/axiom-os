# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A feed gone silent is an open event on the chart and a finding on the heartbeat.

A source stopped sending for three weeks and nothing said so: from inside the
data, silence is nothing at all. A site now declares how long each feed may be
quiet, and the clock finds the rest. Against a real TimescaleDB.
"""

from __future__ import annotations

import psycopg

from axiom.extensions.builtins.data_platform.derive import silence, store

from .test_transforms_derive_from_the_change_feed import (
    D1,
    DAY,
    FEED,
    HOUR,
    SITE,
    _day,
    _line,
)

LAST = D1 + 23 * HOUR  # the newest reading of a day of hourly readings


def _declare(env, seconds: float = 7200, *, approved: bool = True, feed: str = FEED) -> None:
    path = env.state / "transforms" / "site-a-cadence.toml"
    path.write_text(
        f'site = "{SITE}"\ntransform = "feed_silent"\nid = "site-a/cadence"\nversion = 2\n'
        + ('approved_by = "the site lead"\n' if approved else "")
        + f'[params.feeds]\n"{feed}" = {seconds}\n'
    )


def _silences(env):
    with psycopg.connect(env.dsn) as c:
        if c.execute("SELECT to_regclass(%s)", (store.EVENTS_TABLE,)).fetchone()[0] is None:
            return []  # no pass has run: nothing has been written
        return c.execute(
            f"SELECT start_at, end_at, open, provisional, kind, family, event_id "
            f"FROM {store.EVENTS_TABLE} WHERE transform = 'feed_silent' AND retired_at IS NULL "
            "ORDER BY start_at"
        ).fetchall()


def _findings(env, now):
    return silence.check_feed_silent(
        state_dir=env.state, now=now, connect=lambda: psycopg.connect(env.dsn)
    )


def test_a_feed_quiet_for_longer_than_its_site_allows_is_an_open_event(env):
    _declare(env)
    env.land(_day(D1, []))
    report = env.derive(now=LAST + 5 * HOUR)
    assert report["silence"] == [
        {
            "site": SITE,
            "feed": FEED,
            "state": "silent",
            "since": LAST.isoformat(),
            "quiet_s": 18000.0,
        }
    ]
    ((start, end, is_open, provisional, kind, family, _),) = _silences(env)
    assert (start, end, is_open, provisional, kind, family) == (
        LAST, None, True, False, "silent", "data_quality",
    )  # fmt: skip


def test_a_feed_within_its_cadence_is_not_silent(env):
    _declare(env)
    env.land(_day(D1, []))
    report = env.derive(now=LAST + HOUR)
    assert report["silence"] == [{"site": SITE, "feed": FEED, "state": "sending"}]
    assert _silences(env) == [] and _findings(env, LAST + HOUR) == []


def test_the_same_silence_seen_again_is_the_same_event(env):
    _declare(env)
    env.land(_day(D1, []))
    env.derive(now=LAST + 5 * HOUR)
    env.derive(now=LAST + 9 * HOUR)
    assert len(_silences(env)) == 1


def test_when_readings_resume_the_event_closes_where_they_resumed(env):
    _declare(env)
    env.land(_day(D1, []))
    env.derive(now=LAST + 5 * HOUR)
    ((_, _, _, _, _, _, opened),) = _silences(env)
    back = D1 + 3 * DAY
    env.land([_line(back + n * HOUR, 1.0) for n in range(3)])
    report = env.derive(now=back + 3 * HOUR)
    assert report["silence"][0]["state"] == "sending"
    ((start, end, is_open, _, _, _, closed),) = _silences(env)
    assert closed == opened and (start, end, is_open) == (LAST, back, False)


def test_a_feed_nobody_declared_is_never_silent(env):
    env.land(_day(D1, []))
    report = env.derive(now=LAST + 30 * DAY)
    assert report["silence"] == [] and _silences(env) == []
    assert _findings(env, LAST + 30 * DAY) == []


def test_a_cadence_the_site_has_not_approved_gives_a_provisional_event(env):
    _declare(env, approved=False)
    env.land(_day(D1, []))
    env.derive(now=LAST + 5 * HOUR)
    assert _silences(env)[0][3] is True


def test_the_heartbeat_reports_a_silent_feed_without_the_derive_pass(env):
    _declare(env)
    env.land(_day(D1, []))
    (finding,) = _findings(env, LAST + 3 * DAY)
    assert finding.check_name == "data_platform.feed_silent" and finding.severity == "warning"
    assert finding.title == f"{FEED} at {SITE} has been silent for 3 days"
    assert LAST.isoformat() in finding.detail and "2 hours of quiet" in finding.detail
    assert _silences(env) == [], "the check reads; only the pass writes"


def test_a_declared_feed_with_no_readings_yet_is_said_not_alarmed(env):
    _declare(env, feed="loop.other")
    env.land(_day(D1, []))
    report = env.derive(now=LAST + 30 * DAY)
    assert report["silence"] == [{"site": SITE, "feed": "loop.other", "state": "no readings yet"}]
    assert _findings(env, LAST + 30 * DAY) == []


def test_the_heartbeat_check_never_raises_without_a_database(tmp_path):
    (tmp_path / "transforms").mkdir()
    (tmp_path / "transforms" / "c.toml").write_text(
        'site = "s"\ntransform = "feed_silent"\nid = "s/c"\nversion = 1\n[params.feeds]\n"f" = 60\n'
    )

    def no_database():
        raise OSError("connection refused")

    assert silence.check_feed_silent(state_dir=tmp_path, connect=no_database) == []
