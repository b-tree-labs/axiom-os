# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The queue on a full target (ADR-297 D6a). Pure: the same inputs give the same order.

The order is priority, then deadline, then arrival. One offerer (a repository,
a peer) may have only so many workloads hosted on a target at once, so it
cannot take a whole pool: a workload whose offerer is at its limit is passed
over and the next in line is considered. Size is different: the line waits for
room for its head and never lets a smaller workload behind it go first, so a
large workload is not starved by small ones.

:func:`plan_starts` plays the queue forward from what is hosted and each
workload's wall clock limit, and says about when each queued workload starts.
Admission uses it to refuse a deadline that cannot be met, and to tell the
offerer "queued until about when".
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from axiom.extensions.builtins.workloads.afford import Hosted, has_room
from axiom.extensions.builtins.workloads.fit import ExecutionTarget, Resources

#: How many workloads one offerer may have hosted on one target at a time, unless a pool says otherwise.
DEFAULT_PER_OFFERER_LIMIT = 4


@dataclass(frozen=True)
class QueuePolicy:
    per_offerer_limit: int = DEFAULT_PER_OFFERER_LIMIT

    def __post_init__(self) -> None:
        if self.per_offerer_limit < 1:
            raise ValueError("an offerer may host at least one workload at a time")


@dataclass(frozen=True)
class Queued:
    """One admitted workload waiting for capacity on a target."""

    id: str
    offerer: str
    priority: int
    """Larger runs first."""
    deadline: datetime | None
    arrived_at: datetime
    resources: Resources


def order(queue: Sequence[Queued]) -> list[Queued]:
    """Priority, then deadline (one with a deadline before one without), then arrival."""
    return sorted(
        queue,
        key=lambda q: (
            -q.priority,
            q.deadline is None,
            q.deadline.timestamp() if q.deadline is not None else 0.0,
            q.arrived_at.timestamp(),
            q.id,
        ),
    )


def _ends(q: Queued, start: datetime) -> datetime | None:
    seconds = q.resources.wall_clock_seconds
    return start + timedelta(seconds=seconds) if seconds > 0 else None


def _startable(
    target: ExecutionTarget, hosted: list[Hosted], waiting: list[Queued], policy: QueuePolicy
) -> list[Queued]:
    """Who starts now, in order, given what is hosted. Does not change its arguments."""
    hosting = list(hosted)
    starting: list[Queued] = []
    for q in waiting:
        held = sum(1 for h in hosting if h.offerer == q.offerer)
        if held >= policy.per_offerer_limit:
            continue  # at its limit: passed over, and the next in line is considered
        if not has_room(q.resources, target, hosting):
            break  # the line waits for room for its head
        hosting.append(Hosted(id=q.id, offerer=q.offerer, resources=q.resources, ends_at=None))
        starting.append(q)
    return starting


def next_to_start(
    target: ExecutionTarget,
    hosted: Sequence[Hosted],
    queue: Sequence[Queued],
    *,
    policy: QueuePolicy,
) -> list[str]:
    """The queued workloads that start now, in order. Call it when a run has finished."""
    return [q.id for q in _startable(target, list(hosted), order(queue), policy)]


def plan_starts(
    target: ExecutionTarget,
    hosted: Sequence[Hosted],
    queue: Sequence[Queued],
    *,
    now: datetime,
    policy: QueuePolicy,
) -> dict[str, datetime | None]:
    """About when each queued workload starts; ``None`` when nothing ahead of it states an end."""
    hosting = list(hosted)
    waiting = order(queue)
    starts: dict[str, datetime | None] = {q.id: None for q in waiting}
    moment = now
    while waiting:
        for q in _startable(target, hosting, waiting, policy):
            starts[q.id] = moment
            hosting.append(
                Hosted(id=q.id, offerer=q.offerer, resources=q.resources, ends_at=_ends(q, moment))
            )
            waiting.remove(q)
        ending = [h for h in hosting if h.ends_at is not None]
        if not waiting or not ending:
            break
        first = min(ending, key=lambda h: h.ends_at)
        hosting.remove(first)
        moment = max(moment, first.ends_at)
    return starts


__all__ = [
    "DEFAULT_PER_OFFERER_LIMIT",
    "QueuePolicy",
    "Queued",
    "next_to_start",
    "order",
    "plan_starts",
]
