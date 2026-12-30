# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""HERALD quality, phase 0 (the HERALD quality PRD §7.1, §7.4, §7.6).

HQ-01: priority is not ``high`` by default, and a condition that worsens (a new subject
joins after the message went out) is sent once more saying what changed.
HQ-06: the stage finds its writer, so a message carries the link to the record.
HQ-04: the digest reads in words, not ids and field names.
"""

from __future__ import annotations

from axiom.extensions.builtins.notifications.incidents import stage as stage_mod
from axiom.extensions.builtins.notifications.incidents.model import Cause
from axiom.extensions.builtins.notifications.incidents.stage import IncidentStage, send_dedup_key


def _cause(subject: str, kind: str = "feed_stale") -> Cause:
    return Cause(
        area="data", kind=kind, action="feed.arrival", subject=subject, error_class="FeedQuiet"
    )


def _stage(store, clock, sent) -> IncidentStage:
    return IncidentStage(store, clock=clock, deliver=lambda inc, r: sent.append((inc, r)))


def test_hq01_a_notification_with_no_priority_is_normal_not_high(store, clock, sent):
    stage = _stage(store, clock, sent)
    inc_id = stage.record(_cause("a"), summary="A feed went quiet.")
    assert store.get(inc_id).priority == "normal"
    clock.advance(minutes=11)
    stage.tick()
    assert sent == [], "normal waits for the digest"


def test_hq01_a_new_subject_after_the_message_is_sent_once_more(store, clock, sent):
    stage = _stage(store, clock, sent)
    inc_id = stage.record(_cause("a"), summary="A feed went quiet.", priority="high")
    clock.advance(minutes=11)
    stage.tick()
    assert len(sent) == 1

    # The same subject again: nothing. A day of repeats is still one message.
    for _ in range(3):
        clock.advance(hours=24)
        stage.record(_cause("a"), summary="A feed went quiet.", priority="high")
        stage.tick()
    assert len(sent) == 1

    # A new subject is the condition getting worse: once more, after one hold.
    stage.record(_cause("b"), summary="A feed went quiet.", priority="high")
    stage.record(_cause("c"), summary="A feed went quiet.", priority="high")
    stage.tick()
    assert len(sent) == 1, "it waits one hold window so b and c travel together"
    clock.advance(minutes=11)
    stage.tick()
    assert len(sent) == 2
    incident, rendered = sent[1]
    assert incident.id == inc_id
    assert (
        "now also" in rendered.body_text and "b" in rendered.body_text and "c" in rendered.body_text
    )

    stage.record(_cause("b"), summary="A feed went quiet.", priority="high")
    clock.advance(minutes=11)
    stage.tick()
    assert len(sent) == 2, "the same three subjects again say nothing"


def test_hq01_the_second_message_is_not_swallowed_by_the_first_ones_dedup_key(store, clock, sent):
    stage = _stage(store, clock, sent)
    stage.record(_cause("a"), summary="s", priority="high")
    clock.advance(minutes=11)
    stage.tick()
    first = send_dedup_key(sent[0][0])
    stage.record(_cause("b"), summary="s", priority="high")
    clock.advance(minutes=11)
    stage.tick()
    assert send_dedup_key(sent[1][0]) != first


def test_hq06_the_stage_uses_the_writer_so_the_message_points_at_the_record(
    store, clock, sent, monkeypatch
):
    from axiom.extensions.builtins.notifications.alerts import render as writer

    monkeypatch.setattr(writer, "_writer_enabled", lambda: False)
    stage = _stage(store, clock, sent)
    stage.record(_cause("a"), summary="A feed went quiet.", priority="high")
    clock.advance(minutes=11)
    stage.tick()
    _, rendered = sent[0]
    assert "Full record" in rendered.body_text
    assert rendered.body_html.startswith("<!doctype html>")
    assert "seen 1 time(s)" not in rendered.body_text, "that line is the fallback template's"


def test_hq04_the_digest_reads_in_words(store, clock, sent):
    stage = _stage(store, clock, sent)
    stage.record(_cause("site / feed-a"), summary="1 data feed stopped arriving.", priority="high")
    stage.record(
        _cause("site / feed-old", kind="feed_dormant"),
        summary="1 data feed has been quiet for over 14 days.",
        priority="low",
    )
    clock.advance(minutes=11)
    stage.tick()
    text = stage.digest_text(stage.digest())
    assert "Still open" in text and "Held for this digest" in text
    assert "1 data feed stopped arriving." in text
    assert "site / feed-old" in text
    assert "failing: feed.arrival" not in text
    assert not any(line.startswith("- inc-") for line in text.splitlines()), (
        "a line leads with words, not an id"
    )
    subject = stage_mod.digest_subject(stage.digest())
    assert "open told" not in subject and "open_quiet" not in subject
    assert subject.startswith("1 needs you"), subject  # prd-notices NT-AN-2
