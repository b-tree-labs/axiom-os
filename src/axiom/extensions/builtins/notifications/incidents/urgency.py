# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""When a notice goes out on its own, and when it is suppressed (prd-notices NT-SL-1, NT-SL-3).

The default is not to send (ADR-20261208-1913 D12). An item goes out on its own
only when all three hold:

1. **It is actionable now.** The kind's ``actionable_now`` predicate, if declared.
2. **Its harm grows with delay.** The kind's ``harm_grows`` predicate, or the
   condition has held for at least ``urgent_after``. A ``never_urgent`` kind never
   qualifies.
3. **It needs this recipient.** Their role owns the kind and nobody else has it in
   hand (handled, snoozed, marked expected, explained by another cause).

Suppression runs first, before anything is written: a snoozed or expected-quiet
item stays silent until its date, a handled item is not sent again, an item owned
by another role is not sent to this recipient, a symptom explained by another open
cause is not sent while the mark holds, and an item already sent is not sent again
within the cool-down unless it is worse. One entry per cause is the incident
itself (one fingerprint, one incident), and an item healed before anyone was told
is never sent (the stage closes it first).

A kind not declared here keeps the producer's word: ``urgent`` and ``high`` stand
for parts 1 and 2, lower priorities wait for the digest. Kinds are declared by the
extension that raises them; the manifest schema and its expression grammar land
with the authoring contract (prd-notices P2.3, P2.5), which compiles each
predicate into the callable taken here.

Everything here is a pure function of the incident, the declaration, the
recipient and the home's clock, so any process over the same store decides the
same way.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Literal

from axiom.extensions.builtins.notifications.preferences import role_name
from axiom.extensions.builtins.notifications.times import say_duration

from .model import Incident, grown_subjects, held_since

#: How long an item already sent stays quiet unless it is worse (prd-notices §10).
DEFAULT_COOL_DOWN = timedelta(days=7)
#: Axiom's hard cap on ``urgent_after``, whatever a kind or a site declares (prd-notices §12 #7).
URGENT_AFTER_CAP = timedelta(days=7)
#: The longest a person may silence an item by snoozing or marking it expected (NT-AC-8).
MAX_QUIET = timedelta(days=30)

_RANK = {"low": 0, "normal": 1, "high": 2, "urgent": 3}
_PRODUCER_URGENT = ("urgent", "high")

Predicate = Callable[[Incident], bool]
Verdict = Literal["send", "hold", "suppress"]


@dataclass(frozen=True)
class Urgency:
    """A kind's urgency declaration (NT-OC-5): predicates with a hard maximum, or ``never_urgent``."""

    never_urgent: bool = False
    actionable_now: Predicate | None = None
    harm_grows: Predicate | None = None
    urgent_after: timedelta | None = None
    """Harm is taken to grow once the condition has held this long."""
    max_urgent_after: timedelta | None = None
    """The bound a tenant's threshold may not exceed (NT-OC-6)."""

    def __post_init__(self) -> None:
        if (
            self.urgent_after is not None
            and self.max_urgent_after is not None
            and self.urgent_after > self.max_urgent_after
        ):
            raise ValueError("urgent_after exceeds the kind's max_urgent_after")


@dataclass(frozen=True)
class NoticeKind:
    """What HERALD needs from a kind's declaration to decide whether and to whom to send."""

    kind: str  # "<area>.<kind>", as on the cause
    owner_role: str = ""  # "" = whichever role the producer addressed
    urgency: Urgency = field(default_factory=Urgency)


@dataclass(frozen=True)
class Decision:
    """One send decision for one incident and one recipient: what and by which rule.

    ``rule`` is a stable id an agent or the decision record (NT-AU-1, P6.15) can
    quote: ``urgent``, ``digest.not_actionable``, ``digest.harm_not_growing``,
    ``digest.never_urgent``, ``suppress.snoozed``, ``suppress.expected``,
    ``suppress.handled``, ``suppress.other_role``, ``suppress.explained_by``,
    ``suppress.cool_down``."""

    verdict: Verdict
    rule: str
    recipient: str
    tenant: str = ""

    def as_record(self, at: datetime) -> dict[str, str]:
        return {
            "verdict": self.verdict,
            "rule": self.rule,
            "recipient": self.recipient,
            "tenant": self.tenant,
            "at": at.isoformat(),
        }


def kind_key(incident: Incident) -> str:
    return f"{incident.area}.{incident.kind}"


def owner_recipient(declared: NoticeKind | None, recipient: str) -> str:
    """Who the item is for: the role that owns the kind, else the recipient the producer named."""
    if declared is not None and declared.owner_role:
        return f"@{declared.owner_role}"
    return recipient


def is_worse(incident: Incident) -> bool:
    """Worse than when a person was last told: a subject joined or began again, or the
    priority rose (NT-SL-10 without a declared measure; P6.17 adds the declared measure)."""
    if grown_subjects(incident):
        return True
    sent = incident.sent_priority
    return bool(sent) and _RANK.get(incident.priority, 1) > _RANK.get(sent, 1)


def suppressed(
    incident: Incident,
    recipient: str,
    *,
    declared: NoticeKind | None,
    now: datetime,
    root_open: Callable[[str], bool],
    cool_down: timedelta = DEFAULT_COOL_DOWN,
) -> str:
    """The suppression rule that silences ``incident`` for ``recipient``, or ``""``."""
    if incident.snoozed_until is not None and incident.snoozed_until > now:
        return "suppress.expected" if incident.quiet_reason == "expected" else "suppress.snoozed"
    if incident.explained_by and root_open(incident.explained_by):
        return "suppress.explained_by"
    if declared is not None and declared.owner_role:
        if role_name(recipient) != declared.owner_role:
            return "suppress.other_role"
    if incident.handled_by and not is_worse(incident):
        return "suppress.handled"
    if (
        incident.last_sent_at is not None
        and now - incident.last_sent_at < cool_down
        and not is_worse(incident)
    ):
        return "suppress.cool_down"
    return ""


def urgent(incident: Incident, declared: NoticeKind | None, *, now: datetime) -> str:
    """``"urgent"`` when parts 1 and 2 hold, else the ``digest.*`` rule that failed."""
    if declared is None:
        return "urgent" if incident.priority in _PRODUCER_URGENT else "digest.harm_not_growing"
    u = declared.urgency
    if u.never_urgent:
        return "digest.never_urgent"
    if u.actionable_now is not None and not u.actionable_now(incident):
        return "digest.not_actionable"
    if u.harm_grows is not None:
        grows = bool(u.harm_grows(incident))
    else:
        grows = incident.priority in _PRODUCER_URGENT
    if not grows and u.urgent_after is not None:
        began = held_since(incident)
        grows = began is not None and now - began >= u.urgent_after
    return "urgent" if grows else "digest.harm_not_growing"


def decide(
    incident: Incident,
    recipient: str,
    *,
    declared: NoticeKind | None,
    now: datetime,
    root_open: Callable[[str], bool],
    tenant: str = "",
    cool_down: timedelta = DEFAULT_COOL_DOWN,
) -> Decision:
    """Suppression first, then the urgency rule, for one recipient in one tenant."""
    rule = suppressed(
        incident, recipient, declared=declared, now=now, root_open=root_open, cool_down=cool_down
    )
    if rule:
        return Decision("suppress", rule, recipient, tenant)
    rule = urgent(incident, declared, now=now)
    return Decision("send" if rule == "urgent" else "hold", rule, recipient, tenant)


def with_threshold(kind: NoticeKind, urgent_after: timedelta | None) -> tuple[NoticeKind, str]:
    """*kind* with a site's ``urgent_after``, if it is within the kind's bounds (NT-CF-5,
    NT-OC-6), and ``""``; else the kind unchanged and why the site's value was refused.

    A site may raise or lower the threshold, but not past the kind's ``max_urgent_after``
    (nor Axiom's cap), and it cannot make a ``never_urgent`` kind urgent."""
    if urgent_after is None:
        return kind, ""
    u = kind.urgency
    if u.never_urgent:
        return kind, f"{kind.kind} is never urgent; a site cannot give it a threshold"
    if urgent_after <= timedelta(0):
        return kind, f"{kind.kind}: urgent_after must be positive"
    bound = min(u.max_urgent_after or URGENT_AFTER_CAP, URGENT_AFTER_CAP)
    if urgent_after > bound:
        return kind, (
            f"{kind.kind}: urgent_after {say_duration(urgent_after)} is past the kind's maximum "
            f"{say_duration(bound)}; the default {say_duration(u.urgent_after) if u.urgent_after else '(none)'} stands"
        )
    return replace(kind, urgency=replace(u, urgent_after=urgent_after)), ""


def lookup(kinds: Mapping[str, NoticeKind] | None, incident: Incident) -> NoticeKind | None:
    return (kinds or {}).get(kind_key(incident))


_DECLARED: dict[str, NoticeKind] = {}


def declare_kind(kind: NoticeKind) -> None:
    """Register a kind's declaration for this process (the authoring contract calls this)."""
    _DECLARED[kind.kind] = kind


def declared_kinds() -> Mapping[str, NoticeKind]:
    return dict(_DECLARED)


__all__ = [
    "DEFAULT_COOL_DOWN",
    "MAX_QUIET",
    "URGENT_AFTER_CAP",
    "Decision",
    "NoticeKind",
    "Urgency",
    "decide",
    "declare_kind",
    "declared_kinds",
    "is_worse",
    "kind_key",
    "lookup",
    "owner_recipient",
    "suppressed",
    "urgent",
    "with_threshold",
]
