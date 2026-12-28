# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The workload record and its link to a run (ADR-276 rule 5, ADR-297 D1).

A workload is the offer and its accountable history; a run is its execution.
The offer is the a2a vocabulary's ``WorkOffer``, the state is its ``TaskState``
and the people and agents are its ``PrincipalRef``: none is redefined here.
This module adds only the fields rule 5 names that the vocabulary does not
carry, the table of which state may follow which, and the two rules that keep
the record honest: a refused workload never has a run, and
``(origin, idempotency_key)`` identifies an offer.

A record is immutable. Every function returns a new one.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import MappingProxyType
from typing import Any

from axiom.agents.runs.handle import RUN_ID_PREFIX, RunState
from axiom.extensions.builtins.agents.a2a.vocabulary import PrincipalRef, TaskState, WorkOffer
from axiom.infra.identifiers import generate_id

WORKLOAD_ID_PREFIX = "wl_"

#: Why a workload is still ``submitted``. These are reasons, never states
#: (ADR-276 rule 5: "no ninth state is invented").
REASON_HELD = "held"  # waiting for a person to approve the offer
REASON_QUEUED = "queued"  # admitted, and waiting for capacity (ADR-297 D6a)
SUBMITTED_REASONS = frozenset({"", REASON_HELD, REASON_QUEUED})

#: Which state may follow which. A terminal state has no successor.
TRANSITIONS: dict[TaskState, frozenset[TaskState]] = {
    TaskState.SUBMITTED: frozenset(
        {TaskState.WORKING, TaskState.REJECTED, TaskState.CANCELED, TaskState.FAILED}
    ),
    TaskState.WORKING: frozenset(
        {
            TaskState.INPUT_REQUIRED,
            TaskState.AUTH_REQUIRED,
            TaskState.COMPLETED,
            TaskState.FAILED,
            TaskState.CANCELED,
        }
    ),
    TaskState.INPUT_REQUIRED: frozenset({TaskState.WORKING, TaskState.FAILED, TaskState.CANCELED}),
    TaskState.AUTH_REQUIRED: frozenset({TaskState.WORKING, TaskState.FAILED, TaskState.CANCELED}),
    TaskState.COMPLETED: frozenset(),
    TaskState.FAILED: frozenset(),
    TaskState.CANCELED: frozenset(),
    TaskState.REJECTED: frozenset(),
}

#: How a run's state reads on its workload. The run record spells two states
#: differently from A2A (``cancelled``, ``input_needed``); this is the one place
#: the two spellings meet.
RUN_STATE_TO_TASK_STATE: dict[RunState, TaskState] = {
    RunState.SUBMITTED: TaskState.SUBMITTED,
    RunState.WORKING: TaskState.WORKING,
    RunState.INPUT_NEEDED: TaskState.INPUT_REQUIRED,
    RunState.COMPLETED: TaskState.COMPLETED,
    RunState.FAILED: TaskState.FAILED,
    RunState.CANCELLED: TaskState.CANCELED,
}


class IllegalWorkloadTransition(ValueError):
    """A change the workload's state table or its rules do not allow."""


def new_workload_id() -> str:
    """Generated, never supplied by a caller."""
    return WORKLOAD_ID_PREFIX + generate_id()


def _frozen(values: Mapping[str, Any] | None) -> Mapping[str, Any]:
    return MappingProxyType(dict(values or {}))


@dataclass(frozen=True)
class Workload:
    """One unit of delegated work with an accountable owner."""

    id: str
    kind: str
    offer: WorkOffer
    """What was offered, as it arrived: recipient, title, body, tier, scope, context."""
    owner: PrincipalRef
    """The person accountable for the work. Never changes."""
    origin: str
    """The node the offer came from."""
    idempotency_key: str
    root: str
    """The first workload of the tree this one belongs to; its own id when it has no parent."""
    state: TaskState = TaskState.SUBMITTED
    reason: str = ""
    """``held`` or ``queued`` while submitted; otherwise why it was refused, failed or cancelled."""
    steward: PrincipalRef | None = None
    """The agent now responsible. Named at admission."""
    parent: str | None = None
    admission: str | None = None
    """A reference to the receiving node's admission receipt."""
    run_id: str | None = None
    """The run that executes this workload. Set at admission, and never on a refused one."""
    deadline: datetime | None = None
    priority: int = 0
    inputs: Mapping[str, Any] = field(default_factory=lambda: _frozen(None))
    outputs: Mapping[str, Any] = field(default_factory=lambda: _frozen(None))

    @property
    def terminal(self) -> bool:
        return self.state.terminal

    @property
    def admitted(self) -> bool:
        return self.run_id is not None


def new_workload(
    *,
    offer: WorkOffer,
    kind: str,
    owner: PrincipalRef,
    origin: str,
    idempotency_key: str,
    parent: Workload | None = None,
    deadline: datetime | None = None,
    priority: int = 0,
    inputs: Mapping[str, Any] | None = None,
) -> Workload:
    """Record an offer as a workload: ``submitted``, with a generated id and no run.

    This is the moment a workload exists (ADR-297 D0). It binds later, at
    :func:`admit`.
    """
    if not kind:
        raise ValueError("a workload names its kind")
    if not origin:
        raise ValueError("a workload names the node its offer came from")
    if not idempotency_key:
        raise ValueError("an offer carries an idempotency key; (origin, key) identifies it")
    if not isinstance(owner, PrincipalRef):
        raise ValueError("a workload's owner is a principal")
    if deadline is not None and deadline.tzinfo is None:
        raise ValueError("a deadline is a time with a zone")
    wid = new_workload_id()
    return Workload(
        id=wid,
        kind=kind,
        offer=offer,
        owner=owner,
        origin=origin,
        idempotency_key=idempotency_key,
        root=parent.root if parent is not None else wid,
        parent=parent.id if parent is not None else None,
        deadline=deadline,
        priority=int(priority),
        inputs=_frozen(inputs),
    )


def offer_key(workload: Workload) -> tuple[str, str]:
    """What identifies an offer at the receiver: its origin and its idempotency key."""
    return (workload.origin, workload.idempotency_key)


def same_offer(a: Workload, b: Workload) -> bool:
    """True when two records are the same offer, delivered more than once."""
    return offer_key(a) == offer_key(b)


def with_reason(workload: Workload, reason: str) -> Workload:
    """Say why a submitted workload is waiting: ``held``, ``queued``, or nothing."""
    if workload.state is not TaskState.SUBMITTED:
        raise IllegalWorkloadTransition(
            f"only a submitted workload is held or queued; this one is {workload.state.value}"
        )
    if reason not in SUBMITTED_REASONS:
        raise IllegalWorkloadTransition(
            f"{reason!r} is not a reason a submitted workload waits; "
            f"the reasons are {REASON_HELD} and {REASON_QUEUED}"
        )
    return replace(workload, reason=reason)


def admit(
    workload: Workload,
    *,
    steward: PrincipalRef | None,
    admission: str,
    run_id: str,
    queued: bool = False,
) -> Workload:
    """Bind a workload: name its steward, its admission receipt and the run that executes it.

    The run is created by the caller (the run manager generates its id); this
    writes the run's id on the workload. An admitted workload that cannot start
    yet stays ``submitted`` with reason ``queued``.
    """
    if workload.state is not TaskState.SUBMITTED or workload.run_id is not None:
        raise IllegalWorkloadTransition(
            "only a submitted workload with no run is admitted; this one is "
            f"{workload.state.value}" + (" and already has a run" if workload.run_id else "")
        )
    if not isinstance(steward, PrincipalRef):
        raise IllegalWorkloadTransition("admission names the steward now responsible")
    if not admission:
        raise IllegalWorkloadTransition("admission carries the reference of its receipt")
    if not str(run_id).startswith(RUN_ID_PREFIX) or len(run_id) <= len(RUN_ID_PREFIX):
        raise IllegalWorkloadTransition(
            "admission creates a run and writes its generated id here; "
            f"{run_id!r} is not a run id"
        )
    return replace(
        workload,
        steward=steward,
        admission=admission,
        run_id=run_id,
        state=TaskState.SUBMITTED if queued else TaskState.WORKING,
        reason=REASON_QUEUED if queued else "",
    )


def reject(workload: Workload, reason: str) -> Workload:
    """Refuse an offer, with the reason. A refused workload never has a run."""
    return advance(workload, TaskState.REJECTED, reason=reason)


def advance(
    workload: Workload,
    state: TaskState,
    *,
    reason: str = "",
    outputs: Mapping[str, Any] | None = None,
) -> Workload:
    """Move a workload to ``state``, or refuse the move."""
    state = TaskState(state)
    if state not in TRANSITIONS[workload.state]:
        raise IllegalWorkloadTransition(
            f"{workload.state.value} to {state.value} is not allowed"
        )
    if state is TaskState.REJECTED:
        if workload.run_id is not None:
            raise IllegalWorkloadTransition(
                "a refused workload never has a run; this one was admitted, "
                "so cancel it or let it fail"
            )
        if not reason:
            raise IllegalWorkloadTransition("a refusal names its reason")
    elif workload.run_id is None and state is not TaskState.CANCELED:
        raise IllegalWorkloadTransition(
            f"a workload with no run cannot be {state.value}; admit it first"
        )
    changes: dict[str, Any] = {"state": state, "reason": reason}
    if outputs is not None:
        if state is not TaskState.COMPLETED:
            raise IllegalWorkloadTransition("only a completed workload has outputs")
        changes["outputs"] = _frozen(outputs)
    return replace(workload, **changes)


__all__ = [
    "REASON_HELD",
    "REASON_QUEUED",
    "RUN_STATE_TO_TASK_STATE",
    "SUBMITTED_REASONS",
    "TRANSITIONS",
    "WORKLOAD_ID_PREFIX",
    "IllegalWorkloadTransition",
    "Workload",
    "admit",
    "advance",
    "new_workload",
    "new_workload_id",
    "offer_key",
    "reject",
    "same_offer",
    "with_reason",
]
