# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Lifecycle: an append-only list of transitions per revision (spec-model-corral section 4).

State is a fact about a revision, never part of it. Automation registers (``candidate``) and may
verify and validate. Only a person reaches ``staged``, on the approval gate: the transition is
planned, the plan's hash is approved (an ADR-142 attestation), and applying it with a matching
``plan_hash`` records the attestation id. A withdrawal needs a reason. Staging a revision moves
the earlier staged revision of the same name and scope to ``superseded``.

Placement on a host (challenger, served) is the twin runtime's fact, not a state here.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from . import refs
from .errors import Refused
from .records import canonical_json

STATES = ("candidate", "verified", "validated", "staged", "superseded", "withdrawn")
SERVABLE = frozenset({"staged"})
REGISTRY_SCOPE = "registry"
_ALLOWED: Mapping[str | None, frozenset[str]] = {
    None: frozenset({"candidate"}),
    "candidate": frozenset({"verified", "withdrawn"}),
    "verified": frozenset({"validated", "withdrawn"}),
    "validated": frozenset({"staged", "withdrawn"}),
    "staged": frozenset({"superseded", "withdrawn"}),
    "superseded": frozenset({"withdrawn"}),
    "withdrawn": frozenset(),
}
#: Principal kinds that are a person (``principal.models.PrincipalKind.HUMAN``).
PERSON_KINDS = frozenset({"human", "person"})


@dataclass(frozen=True)
class Transition:
    ref: str
    from_state: str | None
    to_state: str
    by: str
    at: datetime
    evidence: tuple[str, ...] = ()
    approval: str | None = None
    reason: str | None = None
    #: ``registry``; ``control-path`` for the twin-rung approval; ``node:<id>`` for a node approval.
    scope: str = REGISTRY_SCOPE

    def to_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "from": self.from_state, "to": self.to_state, "by": self.by,
                "at": self.at.isoformat(), "evidence": list(self.evidence), "approval": self.approval,
                "reason": self.reason, "scope": self.scope}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Transition:
        at = d["at"]
        return cls(ref=d["ref"], from_state=d.get("from"), to_state=d["to"], by=d["by"],
                   at=at if isinstance(at, datetime) else datetime.fromisoformat(at),
                   evidence=tuple(d.get("evidence") or ()), approval=d.get("approval"), reason=d.get("reason"),
                   scope=d.get("scope") or REGISTRY_SCOPE)


@dataclass(frozen=True)
class Plan:
    """A transition not yet applied. ``plan_hash`` is what a person approves."""

    ref: str
    from_state: str | None
    to_state: str
    by: str
    actor_kind: str
    evidence: tuple[str, ...]
    reason: str | None
    scope: str
    plan_hash: str


def _hash(**fields: Any) -> str:
    return hashlib.sha256(canonical_json(fields).encode()).hexdigest()


def plan(ref: str, from_state: str | None, to_state: str, *, by: str, actor_kind: str,
         evidence: Iterable[str] = (), reason: str | None = None, scope: str = REGISTRY_SCOPE) -> Plan:
    """Plan one transition; refuses one the lifecycle does not allow."""
    refs.parse(ref)
    if to_state not in STATES or to_state not in _ALLOWED.get(from_state, frozenset()):
        raise Refused("illegal_transition", f"{ref}: {from_state or 'unregistered'} cannot move to {to_state}", "to")
    ev = tuple(str(e) for e in evidence)
    return Plan(ref=ref, from_state=from_state, to_state=to_state, by=by, actor_kind=actor_kind, evidence=ev,
                reason=reason, scope=scope,
                plan_hash=_hash(ref=ref, from_state=from_state, to_state=to_state, by=by, evidence=list(ev),
                                reason=reason, scope=scope))


def apply(p: Plan, *, approval: Mapping[str, Any] | None = None, now: datetime | None = None) -> Transition:
    """Apply a plan, or refuse. Promotion to ``staged`` needs a person and an approval of this plan's hash."""
    attestation = None
    if p.to_state == "staged":
        if p.actor_kind not in PERSON_KINDS:
            raise Refused("person_required", f"{p.ref}: only a person promotes to staged; automation stops at "
                                             "validated", "by")
        if not approval or not approval.get("attestation_id") or approval.get("plan_hash") != p.plan_hash:
            raise Refused("approval_missing", f"{p.ref}: promotion needs an approval of plan {p.plan_hash[:12]} on the "
                                              "gate (attestation id and matching plan_hash)", "approval")
        attestation = str(approval["attestation_id"])
    if p.to_state == "withdrawn" and not (p.reason or "").strip():
        raise Refused("reason_required", f"{p.ref}: a withdrawal records its reason", "reason")
    return Transition(ref=p.ref, from_state=p.from_state, to_state=p.to_state, by=p.by, at=now or datetime.now(UTC),
                      evidence=p.evidence, approval=attestation, reason=p.reason, scope=p.scope)


def registered(ref: str, *, by: str, now: datetime | None = None, evidence: Iterable[str] = ()) -> Transition:
    """The first transition of every revision: registration lands at ``candidate``."""
    return apply(plan(ref, None, "candidate", by=by, actor_kind="agent", evidence=evidence), now=now)


@dataclass(frozen=True)
class History:
    """One revision's transitions, oldest first, for one scope. Append-only: ``append`` returns a longer one."""

    items: tuple[Transition, ...] = ()

    @property
    def state(self) -> str | None:
        return self.items[-1].to_state if self.items else None

    def append(self, t: Transition) -> History:
        if self.items and t.ref != self.items[0].ref:
            raise Refused("illegal_transition", f"a transition of {t.ref} is not part of {self.items[0].ref}'s history")
        if t.from_state != self.state:
            raise Refused("illegal_transition", f"{t.ref} is {self.state or 'unregistered'}, not {t.from_state}", "from")
        return History((*self.items, t))


def supersede(ref: str, *, states: Mapping[str, str | None], by: str, now: datetime | None = None,
              scope: str = REGISTRY_SCOPE) -> list[Transition]:
    """Transitions moving every other staged revision of ``ref``'s name to ``superseded`` (CR-L5).

    ``states`` maps refs to their current state in ``scope``. A kind whose records are keyed (one
    revision per key) passes only the revisions of the same key.
    """
    name = refs.parse(ref).name
    out = []
    for other in sorted(states):
        if other == ref or states[other] != "staged" or refs.parse(other).name != name:
            continue
        p = plan(other, "staged", "superseded", by=by, actor_kind="human", evidence=[ref], scope=scope)
        out.append(apply(p, now=now))
    return out


def state_of(transitions: Iterable[Transition], scope: str = REGISTRY_SCOPE) -> str | None:
    last = None
    for t in transitions:
        if t.scope == scope:
            last = t.to_state
    return last


__all__ = ["PERSON_KINDS", "REGISTRY_SCOPE", "SERVABLE", "STATES", "History", "Plan", "Transition", "apply", "plan",
           "registered", "state_of", "supersede"]
