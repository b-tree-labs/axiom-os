# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The second admission question: can the node afford it now? (ADR-297 D3, D6a)

The answer is one of three: yes; no, with the reason and the fix; or not yet
(the target is full, and about when it will have room). Admission is handed a
function that gives this answer for one workload on one target, so a test needs
no node. This module holds the answer's type and the part of it that is
arithmetic: the cap. The part that reads a node (its maintenance windows and
its vitals) is ``afford_node.py``.

**The cap** bounds the sum of cpu, memory, disk, gpu and compute hours across
the work a target is hosting. Wall clock limits one workload and is not summed.
"Hosting" means admitted and started: a queued workload holds a place in line,
not capacity.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, fields
from datetime import datetime

from axiom.extensions.builtins.workloads.fit import ExecutionTarget, Needs, Refusal, Resources

#: The resource fields a cap sums. Wall clock is a limit on one workload (D6a).
CAPPED: tuple[str, ...] = tuple(f.name for f in fields(Resources) if f.name != "wall_clock_seconds")

YES, NO, LATER = "yes", "no", "later"


@dataclass(frozen=True)
class Hosted:
    """One workload a target is hosting now."""

    id: str
    offerer: str
    resources: Resources
    ends_at: datetime | None
    """When it must be over: its start plus its wall clock limit. ``None`` when it states no limit."""


@dataclass(frozen=True)
class AffordAsk:
    """The question: this workload, on this target, beside what the target hosts, now."""

    needs: Needs
    target: ExecutionTarget
    hosted: tuple[Hosted, ...]
    now: datetime


@dataclass(frozen=True)
class Afford:
    """Yes; no, with a reason and a fix; or not before a time."""

    answer: str
    code: str = ""
    why: str = ""
    fix: str = ""
    not_before: datetime | None = None
    """With ``later``: about when there is room. ``None`` when nothing ahead states an end."""

    @property
    def ok(self) -> bool:
        return self.answer == YES

    @classmethod
    def yes(cls) -> Afford:
        return cls(YES)

    @classmethod
    def no(cls, code: str, why: str, fix: str) -> Afford:
        return cls(NO, code=code, why=why, fix=fix)

    @classmethod
    def later(cls, not_before: datetime | None, why: str = "") -> Afford:
        return cls(
            LATER,
            code="target_full",
            why=why or "the target is hosting as much as its cap allows",
            fix="wait: the workload is queued and starts when there is room",
            not_before=not_before,
        )

    def refusal(self, target_id: str = "") -> Refusal:
        return Refusal(code=self.code, why=self.why, fix=self.fix, target_id=target_id)


#: ``afford(ask) -> Afford``.
AffordFn = Callable[[AffordAsk], Afford]


def used(hosted: Sequence[Hosted]) -> dict[str, float]:
    """The sum of each capped resource across what a target hosts."""
    return {name: sum(getattr(h.resources, name) for h in hosted) for name in CAPPED}


def has_room(resources: Resources, target: ExecutionTarget, hosted: Sequence[Hosted]) -> bool:
    """Whether ``resources`` fits beside ``hosted`` under the target's cap."""
    taken = used(hosted)
    return all(taken[name] + getattr(resources, name) <= getattr(target.cap, name) for name in CAPPED)


def free_fraction(target: ExecutionTarget, hosted: Sequence[Hosted]) -> float:
    """How much of the cap is free, as the tightest capped resource: 1 is empty, 0 is full.

    One number so that "the most free capacity under its cap" (D4) is a
    comparison. A resource the target caps at zero is not one it lends, and is
    left out.
    """
    taken = used(hosted)
    shares = [
        (getattr(target.cap, name) - taken[name]) / getattr(target.cap, name)
        for name in CAPPED
        if getattr(target.cap, name) > 0
    ]
    return max(min(shares), 0.0) if shares else 0.0


def within_cap(ask: AffordAsk) -> Afford:
    """Yes when the workload fits under the cap beside what is hosted; otherwise not yet.

    "Not before" is when enough of what is hosted must have ended, from each
    one's wall clock limit. A workload that could never fit under the cap was
    already refused by ``fits()``.
    """
    if has_room(ask.needs.resources, ask.target, ask.hosted):
        return Afford.yes()
    remaining = list(ask.hosted)
    for ending in sorted((h for h in ask.hosted if h.ends_at is not None), key=lambda h: h.ends_at):
        remaining.remove(ending)
        if has_room(ask.needs.resources, ask.target, remaining):
            return Afford.later(max(ending.ends_at, ask.now))
    return Afford.later(None)


def all_of(*answers: AffordFn) -> AffordFn:
    """Ask each in turn; the first that is not yes is the answer."""

    def ask_all(ask: AffordAsk) -> Afford:
        for answer in answers:
            got = answer(ask)
            if not got.ok:
                return got
        return Afford.yes()

    return ask_all


__all__ = [
    "CAPPED",
    "LATER",
    "NO",
    "YES",
    "Afford",
    "AffordAsk",
    "AffordFn",
    "Hosted",
    "all_of",
    "free_fraction",
    "has_room",
    "used",
    "within_cap",
]
