# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Send less: the urgency rule, and suppression before anything is written (prd-notices §6 SL).

- NT-SL-1: an item is sent immediately only when all three hold: it is actionable now,
  its harm grows with delay, and it needs this recipient (their role owns it and nobody
  else has it in hand). Everything else waits for the digest.
- NT-SL-3: suppression before sending: one entry per cause; a 7-day cool-down unless the
  item worsens; an item healed before the digest counts once as fixed; snoozed and
  expected-quiet items stay silent until their date; a handled item is not emailed again;
  an item owned by another role is not sent; a symptom explained by another cause is not
  sent while the mark holds.

Each row is one test, parametrized over the cases that make up the row.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from axiom.extensions.builtins.notifications.incidents.model import Cause, Unmet
from axiom.extensions.builtins.notifications.incidents.stage import IncidentStage
from axiom.extensions.builtins.notifications.incidents.urgency import NoticeKind, Urgency

KIND = "data.feed_stale"


def _cause(subject: str = "feed-1", *, kind: str = "feed_stale", remedy: str = "") -> Cause:
    return Cause(
        area="data",
        kind=kind,
        action="data.feed",
        subject=subject,
        subject_name=f"Feed {subject[-1]}",
        error_class="FeedQuiet",
        remedy=remedy,
        unmet=(Unmet(id=kind, why="readings stop reaching the shared record", fix="Restart it"),),
    )


class _Harness:
    """A stage over the shared store with declared kinds and a delivery seam that records
    who each message went to."""

    def __init__(self, store, clock, kinds: dict[str, NoticeKind] | None = None) -> None:
        self.store, self.clock, self.sent = store, clock, []
        self.stage = IncidentStage(
            store,
            clock=clock,
            deliver=lambda inc, r: self.sent.append((store.delivery(inc.id)["recipient"], inc, r)),
            kinds=kinds or {},
        )

    def record(self, cause: Cause | None = None, *, priority: str = "high", recipient="@operator"):
        return self.stage.record(
            cause or _cause(),
            summary="Data has stopped arriving from a feed.",
            priority=priority,
            actor="@plinth",
            recipient=recipient,
        )

    def settle(self, **advance):
        self.clock.advance(**(advance or {"minutes": 11}))
        return self.stage.tick()

    def to(self, recipient: str) -> list:
        return [s for s in self.sent if s[0] == recipient]


def _declared(**urgency) -> dict[str, NoticeKind]:
    owner = urgency.pop("owner_role", "operator")
    return {KIND: NoticeKind(kind=KIND, owner_role=owner, urgency=Urgency(**urgency))}


# ── NT-SL-1: the three-part rule ─────────────────────────────────────────────


def _all_three_hold(h: _Harness) -> bool:
    h.record()
    h.settle()
    return True


def _not_actionable_now(h: _Harness) -> bool:
    h.stage = IncidentStage(
        h.store, clock=h.clock, deliver=h.stage._deliver, kinds=_declared(actionable_now=_no)
    )
    h.record()
    report = h.settle()
    assert report["kept_for_digest"] == 1, report
    return False


def _harm_does_not_grow(h: _Harness) -> bool:
    h.stage = IncidentStage(
        h.store, clock=h.clock, deliver=h.stage._deliver, kinds=_declared(harm_grows=_no)
    )
    h.record(priority="urgent")
    h.settle()
    return False


def _harm_grows_once_it_has_held_past_urgent_after(h: _Harness) -> bool:
    h.stage = IncidentStage(
        h.store,
        clock=h.clock,
        deliver=h.stage._deliver,
        kinds=_declared(harm_grows=_no, urgent_after=timedelta(hours=72)),
    )
    h.record(priority="normal")
    h.settle()
    assert not h.sent, "not yet held for 72 hours"
    for _ in range(4):  # the detector keeps reporting it
        h.clock.advance(hours=20)
        h.record(priority="normal")
    h.stage.tick()
    return True


def _never_urgent(h: _Harness) -> bool:
    h.stage = IncidentStage(
        h.store, clock=h.clock, deliver=h.stage._deliver, kinds=_declared(never_urgent=True)
    )
    h.record(priority="urgent")
    h.settle()
    return False


def _another_role_owns_it(h: _Harness) -> bool:
    h.stage = IncidentStage(
        h.store, clock=h.clock, deliver=h.stage._deliver, kinds=_declared(owner_role="data-health")
    )
    h.record()
    h.settle()
    assert h.to("@data-health"), "the role that owns it hears about it"
    return False


def _somebody_else_has_it_in_hand(h: _Harness) -> bool:
    inc_id = h.record()
    h.stage.handle(inc_id, by="@colleague", how="restarting the collector")
    h.settle()
    return False


def _no(_incident) -> bool:
    return False


@pytest.mark.acceptance("NT-SL-1")
@pytest.mark.parametrize(
    "case",
    [
        _all_three_hold,
        _not_actionable_now,
        _harm_does_not_grow,
        _harm_grows_once_it_has_held_past_urgent_after,
        _never_urgent,
        _another_role_owns_it,
        _somebody_else_has_it_in_hand,
    ],
    ids=lambda f: f.__name__.strip("_"),
)
def test_an_item_is_sent_on_its_own_only_when_all_three_parts_hold(store, clock, case):
    h = _Harness(store, clock, kinds=_declared())
    expect_sent = case(h)
    assert bool(h.to("@operator")) is expect_sent, h.sent


# ── NT-SL-3: suppression before sending ──────────────────────────────────────


def _one_entry_per_cause(h: _Harness) -> None:
    for subject in ("feed-1", "feed-2", "feed-1", "feed-2"):
        h.record(_cause(subject))
    h.settle()
    assert len(h.sent) == 1, "one cause is one message"
    assert "Feed 1" in h.sent[0][2].body_text and "Feed 2" in h.sent[0][2].body_text


def _cool_down_unless_worse(h: _Harness) -> None:
    inc_id = h.record()
    h.settle()
    h.stage.resolve(inc_id, by="@operator-person")
    h.clock.advance(days=2)
    h.record()  # the same cause and subject again, inside seven days
    h.settle()
    assert len(h.sent) == 1, "inside the cool-down the same item is not sent again"
    h.record(_cause("feed-2"))  # worse: another subject joined
    h.settle()
    assert len(h.sent) == 2, "worse breaks the cool-down"
    h.stage.resolve(inc_id, by="@operator-person")
    h.clock.advance(days=8)
    h.record()
    h.settle()
    assert len(h.sent) == 3, "after seven days it may be sent again"


def _healed_counts_once_as_fixed(h: _Harness) -> None:
    h.stage = IncidentStage(
        h.store,
        clock=h.clock,
        deliver=h.stage._deliver,
        heal=lambda inc: [_ok_attempt(h)],
    )
    h.record()
    h.settle()
    assert not h.sent, "healed before anyone was told: nothing is sent"
    first = h.stage.digest(window=timedelta(days=1))
    assert len(first.healed) == 1
    h.clock.advance(days=1, minutes=1)
    assert not h.stage.digest(window=timedelta(days=1)).healed, "counted once, not every digest"


def _ok_attempt(h: _Harness):
    from axiom.extensions.builtins.notifications.incidents.model import Attempt

    return Attempt(remedy="data.collector_restart", at=h.clock(), ok=True, outcome="Restarted.")


def _snoozed_stays_silent_until_its_date(h: _Harness, *, expected: bool = False) -> None:
    inc_id = h.record()
    h.stage.snooze(
        inc_id, by="@operator-person", until=h.clock() + timedelta(hours=20), expected=expected
    )
    for _ in range(3):  # still reported while snoozed
        h.settle(hours=6)
        h.record()
    assert not h.sent, "silent until its date"
    assert inc_id not in {i.id for i in h.stage.digest().open_told + h.stage.digest().open_quiet}
    h.settle(hours=3)
    h.settle()
    assert len(h.sent) == 1, "after its date it is evaluated again"


def _expected_quiet_stays_silent_until_its_date(h: _Harness) -> None:
    _snoozed_stays_silent_until_its_date(h, expected=True)


def _handled_is_not_emailed_again(h: _Harness) -> None:
    inc_id = h.record()
    h.settle()
    assert len(h.sent) == 1
    h.stage.handle(inc_id, by="@colleague", how="restarted the collector")
    h.record(priority="urgent")  # reported again, even more urgently
    h.settle()
    assert len(h.sent) == 1, "handled elsewhere: not emailed again"
    d = h.stage.digest()
    assert inc_id not in {i.id for i in d.open_told + d.open_quiet}, "nor in the digest"


def _owned_by_another_role_is_not_sent(h: _Harness) -> None:
    h.stage = IncidentStage(
        h.store, clock=h.clock, deliver=h.stage._deliver, kinds=_declared(owner_role="data-health")
    )
    h.record(recipient="@operator")
    h.settle()
    assert not h.to("@operator"), h.sent
    assert len(h.to("@data-health")) == 1


def _explained_by_another_cause_while_the_mark_holds(h: _Harness) -> None:
    root = h.stage.record(
        Cause(
            area="node",
            kind="link_down",
            action="node.link",
            subject="relay-1",
            subject_name="the relay link",
            error_class="LinkDown",
        ),
        summary="The link to the relay is down.",
        priority="high",
        actor="@keel",
    )
    symptom = h.record()
    h.stage.explain(symptom, by=root)
    h.settle()
    assert [i.kind for _, i, _ in h.sent] == ["link_down"], "only the root cause is sent"
    h.record()
    h.stage.resolve(root, by="@operator-person")
    h.settle()
    assert [i.kind for _, i, _ in h.sent] == ["link_down", "feed_stale"], (
        "the root healed and the symptom persists: the mark lapses and it is its own notice"
    )


@pytest.mark.acceptance("NT-SL-3")
@pytest.mark.parametrize(
    "case",
    [
        _one_entry_per_cause,
        _cool_down_unless_worse,
        _healed_counts_once_as_fixed,
        _snoozed_stays_silent_until_its_date,
        _expected_quiet_stays_silent_until_its_date,
        _handled_is_not_emailed_again,
        _owned_by_another_role_is_not_sent,
        _explained_by_another_cause_while_the_mark_holds,
    ],
    ids=lambda f: f.__name__.strip("_"),
)
def test_suppression_runs_before_anything_is_sent(store, clock, case):
    case(_Harness(store, clock))
