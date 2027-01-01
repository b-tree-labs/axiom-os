# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""How a fan-out joins, and when a child ends with its parent (ADR-297 D6a, ADR-276 rule 5).

A fan-out declares its join: all of its children, any one, or a count, and what
happens to the rest once the join is decided (cancel them, or leave them to
finish). :func:`join` is a pure function over the children's states.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState

RESTS = ("cancel", "leave")
WAITING, MET, FAILED = "waiting", "met", "failed"

#: The endings of a parent that end its children (ADR-276 rule 5).
ENDS_CHILDREN = {TaskState.CANCELED: "parent_canceled", TaskState.FAILED: "parent_failed"}
PARENT_ORPHANED = "parent_orphaned"


@dataclass(frozen=True)
class Join:
    """How many children must complete; ``None`` means all of them."""

    needed: int | None = None
    rest: str = "cancel"

    def __post_init__(self) -> None:
        if self.needed is not None and self.needed < 1:
            raise ValueError("a join waits for at least one child")
        if self.rest not in RESTS:
            raise ValueError(f"the rest is one of: {', '.join(RESTS)}")

    @classmethod
    def all(cls, rest: str = "cancel") -> Join:
        return cls(None, rest)

    @classmethod
    def any(cls, rest: str = "cancel") -> Join:
        return cls(1, rest)

    @classmethod
    def count(cls, needed: int, rest: str = "cancel") -> Join:
        return cls(needed, rest)


@dataclass(frozen=True)
class JoinOutcome:
    status: str
    """``waiting``, ``met`` or ``failed``."""
    cancel: tuple[str, ...] = ()
    """The children still going that the declared join says to cancel."""


def join(children: Sequence[tuple[str, TaskState]], rule: Join) -> JoinOutcome:
    """Whether a fan-out's join is met, has failed, or is still waiting."""
    total = len(children)
    needed = total if rule.needed is None else rule.needed
    if needed > total:
        raise ValueError(f"the join asks for {needed} of {total} children")
    completed = sum(1 for _, state in children if state is TaskState.COMPLETED)
    lost = sum(1 for _, state in children if state.terminal and state is not TaskState.COMPLETED)
    going = tuple(cid for cid, state in children if not state.terminal)
    if completed >= needed:
        status = MET
    elif total - lost < needed:
        status = FAILED
    else:
        return JoinOutcome(WAITING)
    return JoinOutcome(status, going if rule.rest == "cancel" else ())


def parent_ending(parent_known: bool, parent_state: TaskState | None) -> str:
    """Why a child ends with its parent, or "" when the parent is still going or completed."""
    if not parent_known or parent_state is None:
        return PARENT_ORPHANED
    return ENDS_CHILDREN.get(parent_state, "")


__all__ = ["FAILED", "MET", "WAITING", "Join", "JoinOutcome", "join", "parent_ending"]
