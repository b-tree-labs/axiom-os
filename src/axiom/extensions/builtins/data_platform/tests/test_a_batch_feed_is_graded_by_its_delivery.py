# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A feed that arrives in batches is graded by how often it is delivered, and a finding is not a failure.

Two alerts a day reached a node's operators for one condition. The daily sweep found a stale
feed and raised ``feed_stale``, then returned ``ok=False``, so PULSE also recorded the sweep
itself as a failed job (``dispatch_dead_letter``), every day for weeks. And the feed it called
stale was healthy: it records a reading every minute and is delivered once a night, so a limit
built from its reading gap (four minutes, floored to an hour) made it stale every morning.

Acceptance rows:

- B1  a daily-batch feed with minute readings is FRESH 33 h after its newest reading and STALE
      once a batch is missed.
- B2  a declared ``expect_hours`` still overrides the delivery cadence.
- B3  a node declares cadences with the ``data.freshness.expect_hours`` setting; a schedule's
      params win over it.
- B4  a sweep that read gold and graded the feeds succeeds (``ok``), with the stale feeds in
      ``value["findings"]``; only a sweep that could not read gold fails.
- B5  a scheduled sweep that finds a stale feed yields one ``feed_stale`` alert and no dispatch
      failure; a sweep whose gold is unreadable still fails the job.
- B6  conform records when rows landed and the typical quiet time between deliveries, and gold
      publishes both per feed, by adding columns only.
- H1  a feed the node names in ``data.freshness.historical`` (``site/feed`` or ``feed``) is graded
      HISTORICAL, listed with its last data time, and raises no feed_stale or feed_dormant alert.
- H2  a historical feed that delivers again is graded FRESH, and the report says it resumed.
- H3  a long-quiet feed nobody named still goes dormant.
"""

from __future__ import annotations

import contextlib
import logging
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from axiom.extensions.builtins.data_platform import _herald
from axiom.extensions.builtins.data_platform import skills as data_skills
from axiom.extensions.builtins.data_platform.conformance import GOLD_SIGNALS_DDL, catalogue
from axiom.extensions.builtins.data_platform.skills import ingest_freshness as mod
from axiom.infra.skills import SkillContext

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
MINUTE = 60.0
DAY = 24 * 3600.0


@pytest.fixture
def ctx(tmp_path):
    return SkillContext(
        registry=data_skills.bind_default(),
        state_dir=tmp_path,
        logger=logging.getLogger("test"),
        user_prompt=None,
    )


@pytest.fixture(autouse=True)
def node_settings(monkeypatch):
    """The settings store this node answers with: empty unless a test fills it."""
    values: dict = {}

    class _Store:
        def all(self):
            return dict(values)

        def get(self, key, default=None):
            return values.get(key, default)

    monkeypatch.setattr("axiom.extensions.builtins.settings.store.SettingsStore", _Store)
    return values


def _feed(feed, *, reading_age_h, typical_gap_s=MINUTE, delivery_gap_s=None, delivered_age_h=None,
          site="site-a"):
    return SimpleNamespace(
        site=site,
        feed=feed,
        n=10_000,
        last_ts=NOW - timedelta(hours=reading_age_h),
        typical_gap_s=typical_gap_s,
        model_ref=None,
        delivery_gap_s=delivery_gap_s,
        last_delivery=(NOW - timedelta(hours=delivered_age_h)) if delivered_age_h is not None else None,
    )


def _gold(monkeypatch, rows):
    class _Conn:
        def execute(self, sql, params=None):
            return SimpleNamespace(fetchall=lambda: rows)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("axiom.infra.db.engine_for", lambda ext: SimpleNamespace(connect=lambda: _Conn()))


def _unreadable_gold(monkeypatch):
    def boom(ext):
        raise RuntimeError("connection refused")

    monkeypatch.setattr("axiom.infra.db.engine_for", boom)


def _grade(ctx, **params):
    return ctx.registry.invoke("data.ingest_freshness", {"now": NOW.isoformat(), **params}, ctx)


# --------------------------------------------------------------------------- B1


def test_b1_a_healthy_daily_batch_is_fresh_33_hours_after_its_newest_reading(ctx, monkeypatch):
    """Minute readings, delivered nightly: the newest reading is a day and more old every morning."""
    _gold(monkeypatch, [_feed("nightly", reading_age_h=33, delivery_gap_s=DAY, delivered_age_h=7)])
    s = _grade(ctx).value["feeds"][0]
    assert s["grade"] == "fresh", s
    assert s["basis"] == "delivery cadence"
    assert s["delivery_gap_s"] == DAY


def test_b1_a_missed_batch_is_stale(ctx, monkeypatch):
    _gold(monkeypatch, [_feed("nightly", reading_age_h=57, delivery_gap_s=DAY, delivered_age_h=31)])
    s = _grade(ctx).value["feeds"][0]
    assert s["grade"] == "stale", s


def test_b1_a_live_feed_is_still_graded_by_its_readings(ctx, monkeypatch):
    """Delivered continuously (a zero quiet gap): the delivery cadence adds no slack."""
    _gold(monkeypatch, [_feed("live", reading_age_h=3, delivery_gap_s=0.0, delivered_age_h=3)])
    s = _grade(ctx).value["feeds"][0]
    assert (s["grade"], s["basis"]) == ("stale", "observed cadence")


def test_b1_a_feed_with_no_delivery_history_keeps_the_reading_rule(ctx, monkeypatch):
    """A gold view from before delivery times were recorded, or a feed delivered once."""
    _gold(monkeypatch, [_feed("older", reading_age_h=3)])
    s = _grade(ctx).value["feeds"][0]
    assert (s["grade"], s["basis"]) == ("stale", "observed cadence")


# --------------------------------------------------------------------------- B2


def test_b2_a_declared_cadence_overrides_the_delivery_cadence(ctx, monkeypatch):
    _gold(monkeypatch, [_feed("nightly", reading_age_h=33, delivery_gap_s=DAY, delivered_age_h=7)])
    s = _grade(ctx, expect_hours={"nightly": 12}).value["feeds"][0]
    assert (s["grade"], s["basis"], s["expect_hours"]) == ("stale", "declared", 12.0)


# --------------------------------------------------------------------------- B3


def test_b3_a_node_setting_declares_a_cadence(ctx, monkeypatch, node_settings):
    """TOML flattens a ``{feed: hours}`` table to one dotted key per feed, and a feed name has dots."""
    node_settings["data.freshness.expect_hours.loop.batch"] = 72
    _gold(monkeypatch, [_feed("loop.batch", reading_age_h=50)])
    s = _grade(ctx).value["feeds"][0]
    assert (s["grade"], s["basis"], s["expect_hours"]) == ("fresh", "declared", 72.0)


def test_b3_the_setting_may_be_one_map(ctx, monkeypatch, node_settings):
    node_settings["data.freshness.expect_hours"] = '{"loop.batch": 72}'
    _gold(monkeypatch, [_feed("loop.batch", reading_age_h=50)])
    assert _grade(ctx).value["feeds"][0]["expect_hours"] == 72.0


def test_b3_the_schedules_params_win_over_the_setting(ctx, monkeypatch, node_settings):
    node_settings["data.freshness.expect_hours.loop.batch"] = 72
    _gold(monkeypatch, [_feed("loop.batch", reading_age_h=50), _feed("other", reading_age_h=50)])
    feeds = {s["feed"]: s for s in _grade(ctx, expect_hours={"loop.batch": 24}).value["feeds"]}
    assert feeds["loop.batch"]["expect_hours"] == 24.0
    assert feeds["other"]["basis"] == "observed cadence", "a per-feed param leaves other feeds alone"


# --------------------------------------------------------------------------- B4


def test_b4_a_sweep_that_finds_a_stale_feed_succeeds_and_names_it(ctx, monkeypatch):
    _gold(monkeypatch, [_feed("nightly", reading_age_h=57, delivery_gap_s=DAY, delivered_age_h=31)])
    r = _grade(ctx)
    assert r.ok, "a check that ran and reported a finding has succeeded"
    assert r.errors == []
    assert r.value["stale"] == 1
    (finding,) = r.value["findings"]
    assert "site-a/nightly" in finding and "expected within 2 days" in finding


def test_b4_an_unreadable_gold_is_a_failed_check(ctx, monkeypatch):
    _unreadable_gold(monkeypatch)
    r = _grade(ctx)
    assert not r.ok
    assert "could not read gold.ingest_freshness" in " ".join(r.errors)


# --------------------------------------------------------------------------- B5


@pytest.fixture
def pulse(tmp_path):
    from axiom.extensions.builtins.schedule import hooks, store
    from axiom.extensions.builtins.schedule.db_models import Base

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
                           future=True)
    Base.metadata.create_all(engine)
    maker = sessionmaker(engine, future=True)

    @contextlib.contextmanager
    def provider():
        session = maker()
        try:
            yield session
        finally:
            session.close()

    hooks.clear()
    store.set_provider(provider)
    try:
        yield store
    finally:
        store.reset_provider()
        hooks.clear()
        engine.dispose()


def _sweep(tmp_path, monkeypatch):
    """Run the daily sweep the way a node does: registered on PULSE, fired by a tick at 09:00."""
    from axiom.extensions.builtins.data_platform.orchestration.service import (
        FRESHNESS_ACTION,
        OrchestratorService,
    )
    from axiom.extensions.builtins.schedule.db_models import ScheduleFireLog
    from axiom.infra.skills import SkillRegistry

    published: list[tuple[str, object]] = []
    monkeypatch.setattr(
        _herald, "publish_event",
        lambda intent, summary, **kw: published.append((intent, kw.get("cause"))) or "rcpt",
    )
    registry = SkillRegistry()
    registry.register(FRESHNESS_ACTION, mod.run)
    clock = SimpleNamespace(t=datetime(2026, 12, 7, 8, 0, tzinfo=UTC))
    svc = OrchestratorService(registry=registry, state_dir=tmp_path, clock=lambda: clock.t)
    svc.attach_alerts()
    svc.ensure_freshness_cadence()
    clock.t += timedelta(hours=1, minutes=1)
    svc.tick()
    from axiom.extensions.builtins.schedule import store

    with store.session_scope() as s:
        outcomes = [r.outcome for r in s.query(ScheduleFireLog).all()]
    return published, outcomes


def test_b5_a_scheduled_sweep_that_finds_a_stale_feed_alerts_once_and_succeeds(pulse, tmp_path, monkeypatch):
    now = datetime.now(UTC)
    row = _feed("nightly", reading_age_h=57, delivery_gap_s=DAY, delivered_age_h=31)
    row.last_ts = now - timedelta(hours=57)
    _gold(monkeypatch, [row])
    published, outcomes = _sweep(tmp_path, monkeypatch)
    kinds = [getattr(cause, "kind", None) for _, cause in published]
    assert kinds == ["feed_stale"], published
    assert outcomes == ["success"]


def test_b5_a_scheduled_sweep_that_cannot_read_gold_fails_the_job(pulse, tmp_path, monkeypatch):
    _unreadable_gold(monkeypatch)
    published, outcomes = _sweep(tmp_path, monkeypatch)
    assert "dead_letter" in outcomes
    assert [getattr(cause, "kind", None) for _, cause in published] == ["dispatch_dead_letter"]


# --------------------------------------------------------------------------- B6


class _Cursor:
    def __init__(self):
        self.sql: list[str] = []

    def execute(self, sql, params=None):
        self.sql.append(" ".join(str(sql).split()))


def test_b6_the_catalogue_gains_delivery_columns_by_adding_only():
    for column in ("delivered_at", "delivery_started_at", "delivery_gap"):
        assert re.search(
            rf"ALTER TABLE {re.escape(catalogue.CATALOGUE_TABLE)} ADD COLUMN IF NOT EXISTS {column} ",
            catalogue.TABLE_DDL,
        ), column


def test_b6_conform_stamps_a_delivery_only_when_rows_landed():
    cur = _Cursor()
    catalogue.record(cur, "s", [{"feed": "f", "channel": "c", "rows": 3, "first": "2026-12-06T00:00:00Z",
                                 "last": "2026-12-06T23:59:00Z"}])
    sql = cur.sql[0]
    assert "delivered_at = CASE WHEN EXCLUDED.rows > 0" in sql
    assert "delivery_gap = CASE" in sql


def test_b6_gold_publishes_delivery_per_feed_after_its_frozen_columns():
    view = next(s for s in GOLD_SIGNALS_DDL if "VIEW gold.ingest_freshness AS" in s)
    named = re.findall(r"\bAS\s+([a-z_]+)\s*(?:,|\s+FROM)", view)
    assert named == ["points", "channels", "first_ts", "last_ts", "lag", "typical_gap", "model_ref",
                     "last_delivery", "delivery_gap"]
    stale = next(s for s in GOLD_SIGNALS_DDL if "VIEW gold.ingest_stale AS" in s)
    assert "delivery_gap" in stale, "gold's own stale list grades a batch feed the same way"


def test_b6_a_gold_not_yet_brought_up_to_this_code_is_graded_by_readings_not_failed(ctx, monkeypatch):
    """The skill can ship before a node's gold views are recreated; an older view lacks the columns."""
    asked: list[str] = []

    class _Conn:
        def execute(self, sql, params=None):
            asked.append(str(sql))
            if "delivery_gap" in str(sql):
                raise RuntimeError('column "last_delivery" does not exist')
            return SimpleNamespace(fetchall=lambda: [_feed("older", reading_age_h=0.5)])

        def rollback(self):
            asked.append("ROLLBACK")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("axiom.infra.db.engine_for", lambda ext: SimpleNamespace(connect=lambda: _Conn()))
    r = _grade(ctx)
    assert r.ok
    assert r.value["feeds"][0]["grade"] == "fresh"
    assert asked[1] == "ROLLBACK" and "delivery_gap" not in asked[2]


# --------------------------------------------------------------------------- H


def _alerts(monkeypatch):
    sent: list[tuple[str, object]] = []
    monkeypatch.setattr(
        _herald, "publish_event", lambda intent, summary, **kw: sent.append((intent, kw.get("cause"))) or "rcpt"
    )
    return sent


def test_h1_a_named_historical_feed_raises_no_alert_and_is_listed(ctx, monkeypatch, node_settings):
    node_settings["data.freshness.historical"] = ["site-a/finished", "paused"]
    sent = _alerts(monkeypatch)
    _gold(monkeypatch, [
        _feed("finished", reading_age_h=24 * 200),
        _feed("paused", reading_age_h=24 * 3, site="site-b"),
    ])
    r = _grade(ctx, alert=True)
    grades = {s["feed"]: s["grade"] for s in r.value["feeds"]}
    assert grades == {"finished": "historical", "paused": "historical"}
    assert sent == [], "a feed kept on purpose is not an outage"
    assert r.value["stale"] == 0 and r.value["dormant"] == 0 and r.value["historical"] == 2
    listed = " ".join(r.actions_taken)
    assert "HISTORICAL" in listed and "site-a/finished" in listed and "last data" in listed
    assert r.ok


def test_h1_the_setting_may_be_comma_separated_text(ctx, monkeypatch, node_settings):
    node_settings["data.freshness.historical"] = "site-a/finished, other"
    _gold(monkeypatch, [_feed("finished", reading_age_h=24 * 200)])
    assert _grade(ctx).value["feeds"][0]["grade"] == "historical"


def test_h1_a_site_qualified_name_names_only_that_site(ctx, monkeypatch, node_settings):
    node_settings["data.freshness.historical"] = ["site-a/finished"]
    _gold(monkeypatch, [_feed("finished", reading_age_h=24 * 200, site="site-b")])
    assert _grade(ctx).value["feeds"][0]["grade"] == "stale"


def test_h2_a_historical_feed_that_delivers_again_is_fresh_and_said_to_have_resumed(ctx, monkeypatch, node_settings):
    node_settings["data.freshness.historical"] = ["paused"]
    sent = _alerts(monkeypatch)
    _gold(monkeypatch, [_feed("paused", reading_age_h=0.2)])
    r = _grade(ctx, alert=True)
    s = r.value["feeds"][0]
    assert s["grade"] == "fresh" and s["resumed"] is True
    assert any("resumed" in a and "site-a/paused" in a for a in r.actions_taken)
    assert sent == []


def test_h3_an_unnamed_long_quiet_feed_still_goes_dormant(ctx, monkeypatch, node_settings):
    node_settings["data.freshness.historical"] = ["something-else"]
    sent = _alerts(monkeypatch)
    _gold(monkeypatch, [_feed("quiet", reading_age_h=24 * 200)])
    r = _grade(ctx, alert=True)
    assert r.value["dormant"] == 1
    assert [intent for intent, _ in sent] == ["data.ingest.dormant"]
