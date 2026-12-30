# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Send less: one weekly digest per person, and a footer that says when the next one comes.

- NT-SL-2: everything not urgent waits for one weekly digest per person, at their cold-start
  time (Tuesday 9:30 in their own time zone); a week with nothing open sends nothing; a
  monthly line confirms the agent is running.
- NT-SL-5: the footer states the next digest's date and time.

Each row is one test, parametrized over the cases that make up the row. The scheduler runs
the digest check often; these tests drive that check at chosen instants.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.notifications.incidents.model import Attempt, Cause, Unmet
from axiom.extensions.builtins.notifications.incidents.stage import IncidentStage
from axiom.extensions.builtins.notifications.incidents.weekly import Cadence, run_weekly

# 2026-11-10 is a Tuesday; 2026-12-01 is the first Tuesday of December.
TUE = datetime(2026, 11, 10, tzinfo=UTC)
FIRST_TUE_OF_MONTH = datetime(2026, 12, 1, tzinfo=UTC)

CHICAGO = Cadence(timezone="America/Chicago")  # 9:30 there is 15:30 UTC in November
UTC_PERSON = Cadence(timezone="UTC")


def _cause(subject: str) -> Cause:
    """One cause per subject here (each its own job), so each person has their own item."""
    return Cause(
        area="data",
        kind="feed_stale",
        action=f"data.feed.{subject}",
        subject=subject,
        subject_name=f"Feed {subject}",
        error_class="FeedQuiet",
        unmet=(Unmet(id="feed_stale", why="readings stop reaching the shared record"),),
    )


class _Week:
    """A stage, the people it serves, and what the digest check sent to whom."""

    def __init__(self, store, clock, people: dict[str, Cadence]) -> None:
        self.clock, self.people = clock, people
        self.stage = IncidentStage(store, clock=clock, deliver=lambda inc, r: None)
        self.consumed: dict = {}
        self.sent: list[tuple[str, str, str]] = []

    def hold_for_digest(self, subject: str, recipient: str) -> None:
        """An item that is not urgent: past its hold, kept for the digest."""
        self.stage.record(
            _cause(subject),
            summary="A feed has sent nothing.",
            priority="normal",
            recipient=recipient,
        )
        self.clock.advance(minutes=11)
        self.stage.tick()

    def check(self, at: datetime) -> list:
        self.clock.t = at
        before = len(self.sent)
        run_weekly(
            self.stage,
            self.people,
            now=at,
            consumed=self.consumed,
            deliver=lambda recipient, subject, body, key: self.sent.append(
                (recipient, subject, body)
            ),
        )
        return self.sent[before:]

    def to(self, recipient: str) -> list:
        return [s for s in self.sent if s[0] == recipient]


# ── NT-SL-2: one weekly digest per person; an empty week sends nothing; a monthly line ──


def _one_per_person_at_their_cold_start(w: _Week) -> None:
    w.clock.t = TUE - timedelta(days=2)
    w.hold_for_digest("north", "@alex")
    w.hold_for_digest("south", "@sam")
    assert w.check(TUE.replace(hour=9, minute=0)) == [], "nobody's 9:30 has come yet"
    sent = w.check(TUE.replace(hour=9, minute=30))
    assert [s[0] for s in sent] == ["@sam"], "9:30 UTC is the UTC person's cold start"
    assert w.check(TUE.replace(hour=9, minute=45)) == [], "one digest a week, not one a check"
    assert w.check(TUE.replace(hour=15, minute=0)) == [], "9:00 in Chicago"
    sent = w.check(TUE.replace(hour=15, minute=30))
    assert [s[0] for s in sent] == ["@alex"], "9:30 in Chicago"
    assert "Feed north" in sent[0][2] and "Feed south" not in sent[0][2], "each person's own"
    for day in range(1, 7):  # the rest of the week: still open, still not sent again
        assert w.check(TUE + timedelta(days=day, hours=16)) == []
    assert len(w.to("@alex")) == 1 and len(w.to("@sam")) == 1
    nxt = w.check(TUE + timedelta(days=7, hours=15, minutes=30))
    assert sorted(s[0] for s in nxt) == ["@alex", "@sam"], "open items reappear the next week"


def _an_empty_week_sends_nothing(w: _Week) -> None:
    for at in (TUE.replace(hour=9, minute=30), TUE.replace(hour=15, minute=30)):
        assert w.check(at) == []
    assert w.sent == []


def _a_week_the_agents_fixed_everything_sends_nothing(w: _Week) -> None:
    w.stage = IncidentStage(
        w.stage.store,
        clock=w.clock,
        deliver=lambda inc, r: None,
        heal=lambda inc: [Attempt(remedy="restart", at=w.clock(), ok=True, outcome="Restarted.")],
    )
    w.clock.t = TUE - timedelta(days=1)
    w.hold_for_digest("south", "@sam")
    assert w.check(TUE.replace(hour=9, minute=30)) == [], "fixed without anyone: nothing open"


def _a_monthly_line_says_the_agent_is_running(w: _Week) -> None:
    sent = w.check(FIRST_TUE_OF_MONTH.replace(hour=9, minute=30))
    assert [s[0] for s in sent] == ["@sam"], "an empty week, but the first digest of the month"
    subject, body = sent[0][1], sent[0][2]
    assert "running" in subject.lower() and "running" in body.lower()
    assert w.check(FIRST_TUE_OF_MONTH + timedelta(days=7, hours=9, minutes=30)) == [], (
        "the line is monthly: the next empty week is silent again"
    )


@pytest.mark.acceptance("NT-SL-2")
@pytest.mark.parametrize(
    "case",
    [
        _one_per_person_at_their_cold_start,
        _an_empty_week_sends_nothing,
        _a_week_the_agents_fixed_everything_sends_nothing,
        _a_monthly_line_says_the_agent_is_running,
    ],
    ids=lambda f: f.__name__.strip("_"),
)
def test_one_weekly_digest_per_person_and_nothing_on_an_empty_week(store, clock, case):
    case(_Week(store, clock, {"@alex": CHICAGO, "@sam": UTC_PERSON}))


# ── NT-SL-5: the footer states the next digest's date and time ───────────────────────


def _utc_person(w: _Week) -> tuple[str, str]:
    w.clock.t = TUE - timedelta(days=1)
    w.hold_for_digest("south", "@sam")
    (sent,) = w.check(TUE.replace(hour=9, minute=30))
    return sent[2], "Next digest: Tue Nov 17, 09:30 UTC."


def _chicago_person(w: _Week) -> tuple[str, str]:
    w.clock.t = TUE - timedelta(days=1)
    w.hold_for_digest("north", "@alex")
    (sent,) = w.check(TUE.replace(hour=15, minute=30))
    return sent[2], "Next digest: Tue Nov 17, 9:30 AM CST (15:30 UTC)."


def _across_a_month_and_the_monthly_line(w: _Week) -> tuple[str, str]:
    (sent,) = w.check(datetime(2026, 12, 29, 9, 30, tzinfo=UTC) - timedelta(days=28))
    return sent[2], "Next digest: Tue Dec 8, 09:30 UTC."


@pytest.mark.acceptance("NT-SL-5")
@pytest.mark.parametrize(
    "case",
    [_utc_person, _chicago_person, _across_a_month_and_the_monthly_line],
    ids=lambda f: f.__name__.strip("_"),
)
def test_the_footer_states_the_next_digests_date_and_time(store, clock, case):
    body, footer = case(_Week(store, clock, {"@alex": CHICAGO, "@sam": UTC_PERSON}))
    assert body.rstrip().splitlines()[-1] == footer
