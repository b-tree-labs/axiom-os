# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The freshness alert is a message a person can read and act on, and it comes once.

A feed that arrives in bursts has a measured gap of seconds, so "four times the gap"
called it stale between bursts; feeds silent for months were listed in every email beside
live ones; and the body printed raw float hours. Each of those made the alert unusable.
"""

from __future__ import annotations

import logging
from datetime import datetime
from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.data_platform import skills as data_skills
from axiom.extensions.builtins.data_platform.skills import ingest_freshness as mod
from axiom.infra.skills import SkillContext

NOW = "2026-11-30T09:00:00+00:00"


@pytest.fixture
def ctx(tmp_path):
    return SkillContext(
        registry=data_skills.bind_default(),
        state_dir=tmp_path,
        logger=logging.getLogger("test"),
        user_prompt=None,
    )


def _rows(monkeypatch, rows):
    class _Conn:
        def execute(self, sql, params=None):
            return SimpleNamespace(fetchall=lambda: rows)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(
        "axiom.infra.db.engine_for", lambda ext: SimpleNamespace(connect=lambda: _Conn())
    )


def _row(site, feed, last, gap_s):
    return SimpleNamespace(
        site=site,
        feed=feed,
        n=100,
        last_ts=datetime.fromisoformat(last),
        typical_gap_s=gap_s,
        model_ref=None,
    )


@pytest.fixture
def sent(monkeypatch):
    got = []

    def publish(intent, summary, **kw):
        got.append(SimpleNamespace(intent=intent, summary=summary, **kw))
        return "receipt"

    monkeypatch.setattr("axiom.extensions.builtins.data_platform._herald.publish_event", publish)
    return got


def _run(ctx, **extra):
    return ctx.registry.invoke("data.ingest_freshness", {"now": NOW, "alert": True, **extra}, ctx)


def test_a_bursty_feed_is_not_stale_a_few_minutes_after_its_last_burst(ctx, monkeypatch, sent):
    """A measured gap of 0.3 s must not make 20 minutes of quiet an incident."""
    _rows(monkeypatch, [_row("s", "burst", "2026-11-30T08:40:00+00:00", 0.3)])
    r = _run(ctx)
    assert r.ok and r.value["stale"] == 0 and not sent


def test_the_floor_does_not_hide_a_feed_that_really_stopped(ctx, monkeypatch, sent):
    _rows(monkeypatch, [_row("s", "burst", "2026-11-29T09:00:00+00:00", 0.3)])
    assert _run(ctx).value["stale"] == 1


def test_what_a_person_reads_has_no_float_hours_or_iso_stamps(ctx, monkeypatch, sent):
    _rows(monkeypatch, [_row("ut", "console", "2026-11-29T00:00:00+00:00", 300)])
    r = _run(ctx)
    e = sent[0]
    text = " ".join([e.summary, e.cause.subject, *(u.why + u.fix for u in e.cause.unmet), *r.value["findings"]])
    assert e.cause.subject == "ut / console", "a stable key, no date in it (prd-notices NT-NM-2)"
    assert e.cause.subject_name == "console at ut" and e.cause.since.day == 29
    assert "1 day 9 hours ago" in text
    assert "T00:00" not in text and "e-0" not in text and "0000" not in text


def test_the_subject_is_the_same_tomorrow_so_the_repeat_folds(ctx, monkeypatch, sent):
    _rows(monkeypatch, [_row("ut", "console", "2026-11-29T00:00:00+00:00", 300)])
    _run(ctx)
    _run(ctx, now="2026-12-01T09:00:00+00:00")
    assert sent[0].cause.subject == sent[1].cause.subject
    assert sent[0].cause.fingerprint == sent[1].cause.fingerprint


def test_through_the_real_stage_a_standing_outage_is_one_message_and_a_new_feed_is_one_more(
    ctx, monkeypatch
):
    """The defect this closes: the same stale feeds mailed every day. End to end through
    HERALD's incident stage: three daily runs are one message; a feed that stops later is
    one more; feeds silent for weeks never interrupt and are in the digest."""
    from datetime import UTC, timedelta

    from sqlalchemy import create_engine
    from sqlalchemy.pool import StaticPool

    from axiom.extensions.builtins.notifications.alerts import render as writer
    from axiom.extensions.builtins.notifications.db_models import Base
    from axiom.extensions.builtins.notifications.incidents.stage import IncidentStage
    from axiom.extensions.builtins.notifications.incidents.store import IncidentStore

    monkeypatch.setattr(writer, "_writer_enabled", lambda: False)
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(eng)
    clock = [datetime(2026, 11, 30, 9, 0, tzinfo=UTC)]
    told = []
    stage = IncidentStage(IncidentStore(engine=eng), clock=lambda: clock[0], deliver=lambda i, r: told.append(r))

    def publish(intent, summary, *, priority, cause, **kw):
        return stage.record(cause, summary=summary, priority=priority, actor="@plinth")

    monkeypatch.setattr("axiom.extensions.builtins.data_platform._herald.publish_event", publish)

    console = _row("ut", "console", "2026-11-29T00:00:00+00:00", 300)
    old = _row("ut", "shadow", "2026-04-12T00:00:00+00:00", 600)
    for _day in range(3):
        _rows(monkeypatch, [console, old])
        _run(ctx, now=clock[0].isoformat())
        clock[0] += timedelta(minutes=11)
        stage.tick()
        clock[0] += timedelta(hours=24) - timedelta(minutes=11)
    assert len(told) == 1, "three daily runs of the same outage are one message"
    assert "console at ut" in told[0].body_text and "shadow" not in told[0].body_text

    other = _row("site-b", "loop", (clock[0] - timedelta(hours=5)).isoformat(), 300)
    _rows(monkeypatch, [console, old, other])
    _run(ctx, now=clock[0].isoformat())
    clock[0] += timedelta(minutes=11)
    stage.tick()
    assert len(told) == 2
    assert told[1].body_text.startswith("It now also affects loop at site-b")

    digest = stage.digest_text(stage.digest())
    assert "shadow at ut" in digest and "Held for this digest" in digest


@pytest.mark.parametrize(
    "hours,text",
    [
        (0.2, "12 minutes"),
        (1, "1 hour"),
        (5.5, "5 hours"),
        (33, "1 day 9 hours"),
        (72, "3 days"),
        (24 * 40, "40 days"),
        (24 * 200, "6 months"),
    ],
)
def test_durations_are_plain_words(hours, text):
    assert mod.plain_duration(hours) == text
