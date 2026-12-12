# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Notices name things the way people do, and say each cause once (prd-notices §8).

A digest listed a quiet feed once for every day it stayed quiet, named a scheduled job
by its row id, and closed every line with an incident id. People read names, not keys,
and a condition that has held for a week is one thing that has held for a week.

- NT-NM-1: no identifier (incident id, schedule row id, fingerprint) appears in a title
  or body; a subject is shown by the name its owner gave it.
- NT-NM-2: one entry per cause: a subject appears once, with how long the condition has
  held, and repeats fold into a count.
- NT-NM-3: each item's "why it matters" states the consequence of doing nothing and,
  where declared, whether it may be expected.
- NT-AN-2: the digest's subject names how many items need the recipient and the most
  urgent one's title.
- NT-AN-3: the digest's lead is one sentence: how many need you, how many are worth a
  look, how many the agents fixed.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest

from axiom.extensions.builtins.notifications.incidents.model import Cause, Unmet
from axiom.extensions.builtins.notifications.incidents.stage import (
    IncidentStage,
    digest_subject,
)

ROW_ID = "b5701aab93e14fabb679ebdead2d981e"
_IDENTIFIERS = re.compile(r"\binc-[0-9a-f]{6,}\b|\b[0-9a-f]{32}\b|\|")


def _stage(store, clock, sent) -> IncidentStage:
    return IncidentStage(store, clock=clock, deliver=lambda inc, r: sent.append((inc, r)))


def _quiet(subject: str, name: str, since, **kw) -> Cause:
    return Cause(
        area="data",
        kind="feed_stale",
        action="data.feed",
        subject=subject,
        subject_name=name,
        since=since,
        error_class="FeedQuiet",
        unmet=(
            Unmet(
                id="feed_stale",
                why="readings stop reaching the shared record, and charts and checks go blank",
                fix="Check that the source and its collector are running",
                expected=kw.pop("expected", ""),
            ),
        ),
        **kw,
    )


def _told(stage, clock, *causes, priority="high"):
    for c in causes:
        stage.record(
            c,
            summary="Data has stopped arriving from one or more feeds.",
            priority=priority,
            actor="@plinth",
        )
    clock.advance(hours=2)
    stage.tick()


@pytest.mark.acceptance("NT-NM-1")
def test_no_identifier_reaches_a_title_or_a_body(store, clock, sent):
    stage = _stage(store, clock, sent)
    _told(
        stage,
        clock,
        Cause(
            area="schedule",
            kind="dispatch_dead_letter",
            action="data.ingest_freshness",
            subject=ROW_ID,
            subject_name="the data freshness check",
            error_class="SkillFailed",
            unmet=(Unmet(id="x", why="the freshness grades go stale", fix=""),),
        ),
    )
    assert sent, "the incident should have been delivered"
    inc, rendered = sent[-1]
    digest = IncidentStage.digest_text(stage.digest())
    for text in (rendered.subject, rendered.body_text, digest, digest_subject(stage.digest())):
        assert not _IDENTIFIERS.search(text), text
        assert inc.id not in text and inc.fingerprint not in text
    assert "the data freshness check" in rendered.body_text and "the data freshness check" in digest


# A dead-lettered job without a connector is named by its job, never its row id.
@pytest.mark.acceptance("NT-NM-1")
def test_a_dead_letter_with_no_connector_names_the_job_not_the_row():
    from axiom.extensions.builtins.data_platform.services.orchestrator import (
        dead_letter_cause,
        dead_letter_summary,
    )

    cause = dead_letter_cause({"action": "data.ingest_freshness", "schedule_id": ROW_ID})
    assert ROW_ID not in cause.subject_name and ROW_ID not in dead_letter_summary(cause)
    assert cause.detail["schedule_id"] == ROW_ID  # kept for the record, never shown


@pytest.mark.acceptance("NT-NM-2")
def test_a_subject_appears_once_with_how_long_it_has_held(store, clock, sent):
    stage = _stage(store, clock, sent)
    start = clock() - timedelta(days=6)
    for _day in range(3):  # the detector reports the same quiet feed every day
        stage.record(
            _quiet("site-a / feed.one", "Feed one at Site A", start),
            summary="Data has stopped arriving from one or more feeds.",
            priority="low",
            actor="@plinth",
        )
        clock.advance(days=1)
    stage.tick()
    digest = IncidentStage.digest_text(stage.digest())
    assert digest.count("Feed one at Site A") == 1, digest
    assert "9 days" in digest, digest  # six days before the first report, plus three
    assert "reported 3 times" in digest, digest


# A subject recorded the old way, with its date in it, folds into its key.
@pytest.mark.acceptance("NT-NM-2")
def test_an_old_dated_subject_folds_into_the_same_subject(store, clock, sent):
    stage = _stage(store, clock, sent)
    stage.record(
        _quiet("site-a / feed.one quiet since Dec 1", "", None),
        summary="Data has stopped arriving from one or more feeds.",
        priority="low",
        actor="@plinth",
    )
    stage.record(
        _quiet("site-a / feed.one", "Feed one at Site A", clock() - timedelta(days=2)),
        summary="Data has stopped arriving from one or more feeds.",
        priority="low",
        actor="@plinth",
    )
    inc = stage.store.in_states(("holding",))[0]
    assert inc.subjects == ["site-a / feed.one"], inc.subjects
    assert not any(n.startswith("@herald: now also affects") for n in inc.notes)


@pytest.mark.acceptance("NT-NM-3")
def test_why_it_matters_states_the_consequence_and_whether_it_may_be_expected(store, clock, sent):
    stage = _stage(store, clock, sent)
    _told(
        stage,
        clock,
        _quiet(
            "site-a / feed.one",
            "Feed one at Site A",
            clock(),
            expected="it may be expected while the source is shut down for the night",
        ),
    )
    _, rendered = sent[-1]
    assert "readings stop reaching the shared record" in rendered.body_text
    assert "may be expected while the source is shut down for the night" in rendered.body_text
    digest = IncidentStage.digest_text(stage.digest())
    assert "readings stop reaching the shared record" in digest


@pytest.mark.acceptance("NT-AN-2")
def test_the_digest_subject_counts_what_needs_you_and_names_the_most_urgent(store, clock, sent):
    stage = _stage(store, clock, sent)
    _told(
        stage, clock, _quiet("site-a / feed.one", "Feed one at Site A", clock()), priority="normal"
    )
    _told(
        stage,
        clock,
        Cause(
            area="data",
            kind="backup_failed",
            action="data.backup",
            subject="nightly",
            subject_name="the nightly backup",
            error_class="BackupFailed",
        ),
        priority="urgent",
    )
    subject = digest_subject(stage.digest())
    assert subject.startswith("2 need you"), subject
    assert "the nightly backup" in subject, subject


@pytest.mark.acceptance("NT-AN-3")
def test_the_digest_lead_is_one_sentence_of_counts(store, clock, sent):
    stage = _stage(store, clock, sent)
    _told(stage, clock, _quiet("site-a / feed.one", "Feed one at Site A", clock()))
    stage.record(
        Cause(
            area="data",
            kind="feed_dormant",
            action="data.feed",
            subject="site-b / feed.two",
            subject_name="Feed two at Site B",
            error_class="FeedDormant",
        ),
        summary="Feeds have been quiet for a long time.",
        priority="low",
        actor="@plinth",
    )
    clock.advance(hours=2)
    stage.tick()
    lead = IncidentStage.digest_text(stage.digest()).splitlines()[0]
    assert lead == "1 needs you, 1 is worth a look, and the agents fixed 0.", lead


# The other half of one key per subject: a subject that recovered and failed again is new news.
@pytest.mark.acceptance("NT-NM-2")
def test_a_subject_that_recovers_and_fails_again_is_told_again(store, clock, sent):
    stage = _stage(store, clock, sent)
    _told(stage, clock, _quiet("site-a / feed.one", "Feed one at Site A", clock()))
    assert len(sent) == 1
    _told(
        stage, clock, _quiet("site-a / feed.one", "Feed one at Site A", clock() - timedelta(days=1))
    )
    assert len(sent) == 1, "the same outage reported again says nothing"
    _told(stage, clock, _quiet("site-a / feed.one", "Feed one at Site A", clock()))
    assert len(sent) == 2, "it came back and stopped again: that is new"
    assert "Feed one at Site A" in sent[-1][1].body_text
