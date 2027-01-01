# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D6a: when capacity is full the order is priority, then deadline, then arrival,
with a limit per offerer; a deadline that cannot be met is refused at admission."""

from __future__ import annotations

from datetime import timedelta

from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState
from axiom.extensions.builtins.workloads import (
    FallbackAction,
    FallbackPlan,
    Hosted,
    QueuePolicy,
    Queued,
    Resources,
    next_to_start,
    order,
    plan_starts,
)

from .a1_support import NOW, Bench, envelope, needs, target

TWO = Resources(cpu_cores=2, memory_mb=4096, disk_mb=10_000, wall_clock_seconds=600)


def q(id, *, priority=0, deadline=None, arrived=NOW, offerer="example-org/app", resources=TWO):
    return Queued(id=id, offerer=offerer, priority=priority, deadline=deadline, arrived_at=arrived, resources=resources)


def test_d6a_the_order_is_priority_then_deadline_then_arrival():
    late = q("late", arrived=NOW + timedelta(seconds=5))
    early = q("early", arrived=NOW)
    due = q("due", deadline=NOW + timedelta(hours=1), arrived=NOW + timedelta(seconds=9))
    due_sooner = q("due-sooner", deadline=NOW + timedelta(minutes=5), arrived=NOW + timedelta(seconds=9))
    urgent = q("urgent", priority=2, arrived=NOW + timedelta(seconds=30))
    assert [x.id for x in order([late, early, due, due_sooner, urgent])] == [
        "urgent", "due-sooner", "due", "early", "late",
    ]
    assert order([late, early]) == order([early, late])  # the same inputs, the same order


def test_d6a_one_offerer_cannot_take_a_whole_pool():
    t = target(cap=Resources(cpu_cores=8, memory_mb=32_000, disk_mb=90_000))
    hosted = [Hosted(id="h1", offerer="example-org/app", resources=TWO, ends_at=NOW + timedelta(seconds=300))]
    queue = [q("mine-1"), q("mine-2"), q("theirs", offerer="example-org/site", arrived=NOW + timedelta(seconds=1))]
    limited = next_to_start(t, hosted, queue, policy=QueuePolicy(per_offerer_limit=2))
    assert limited == ["mine-1", "theirs"]
    # The negative control: with a limit that does not bind, arrival order alone decides.
    assert next_to_start(t, hosted, queue, policy=QueuePolicy(per_offerer_limit=9)) == ["mine-1", "mine-2", "theirs"]


def test_d6a_the_line_waits_for_room_and_never_skips_ahead_on_size():
    t = target()  # cap: 4 cores
    hosted = [Hosted(id="h1", offerer="x", resources=TWO, ends_at=NOW + timedelta(seconds=100))]
    big = q("big", resources=Resources(cpu_cores=4, memory_mb=4096, disk_mb=10_000, wall_clock_seconds=600))
    small = q("small", arrived=NOW + timedelta(seconds=1), offerer="y")
    assert next_to_start(t, hosted, [big, small], policy=QueuePolicy()) == []
    assert next_to_start(t, [], [big, small], policy=QueuePolicy()) == ["big"]


def test_d6a_the_plan_says_about_when_each_queued_workload_starts():
    t = target()
    hosted = [
        Hosted(id="h1", offerer="x", resources=TWO, ends_at=NOW + timedelta(seconds=100)),
        Hosted(id="h2", offerer="y", resources=TWO, ends_at=NOW + timedelta(seconds=400)),
    ]
    starts = plan_starts(t, hosted, [q("a", offerer="p"), q("b", offerer="r", arrived=NOW + timedelta(seconds=1))], now=NOW, policy=QueuePolicy())
    assert starts == {"a": NOW + timedelta(seconds=100), "b": NOW + timedelta(seconds=400)}
    # Work ahead with no stated end gives no promise.
    open_ended = [Hosted(id="h", offerer="x", resources=Resources(cpu_cores=4), ends_at=None)]
    assert plan_starts(t, open_ended, [q("a")], now=NOW, policy=QueuePolicy()) == {"a": None}


def test_d6a_a_deadline_that_cannot_be_met_is_refused_at_admission_and_names_the_fallback():
    plans = [FallbackPlan(pool="example-org", repositories={"example-org/app": FallbackAction.NONE})]
    bench = Bench(fallbacks=plans)
    bench.admit(envelope("k1"))
    bench.admit(envelope("k2"))  # the target is now full for 600 seconds
    tight = bench.admit(envelope("k3", deadline=NOW + timedelta(seconds=900)))
    assert tight.status == "rejected" and tight.workload.state is TaskState.REJECTED
    assert tight.workload.run_id is None
    unmet = tight.unmet()[0]
    assert unmet["id"] == "deadline_cannot_be_met" and unmet["fix"]
    assert tight.fallback.action is FallbackAction.NONE and tight.fallback.source == "repository"
    assert tight.receipt.evidence[-1]["fallback"]["action"] == "none"
    # The negative control: a deadline the queue can meet is admitted and queued.
    loose = bench.admit(envelope("k4", deadline=NOW + timedelta(seconds=1300)))
    assert loose.status == "queued" and loose.queued_until == NOW + timedelta(seconds=600)


def test_d6a_a_deadline_already_too_close_to_run_at_all_is_refused_even_with_room():
    result = Bench().admit(envelope(deadline=NOW + timedelta(seconds=60)))
    assert result.status == "rejected" and result.unmet()[0]["id"] == "deadline_cannot_be_met"
    assert Bench().admit(envelope(deadline=NOW + timedelta(seconds=601))).status == "working"


def test_d6a_an_offerer_at_its_limit_is_queued_even_when_there_is_room():
    bench = Bench(target(cap=Resources(cpu_cores=8, memory_mb=32_000, disk_mb=90_000)), policy=QueuePolicy(per_offerer_limit=1))
    assert bench.admit(envelope("k1")).status == "working"
    assert bench.admit(envelope("k2")).status == "queued"
    assert bench.admit(envelope("k3", offerer="example-org/site")).status == "working"


def test_d6a_a_higher_priority_arrival_goes_ahead_of_a_queued_one():
    bench = Bench()
    bench.admit(envelope("k1"))
    bench.admit(envelope("k2"))
    waiting = bench.admit(envelope("k3"))
    bench.later(5)
    urgent = bench.admit(envelope("k4", priority="high"))
    assert urgent.status == "queued"
    queue = bench.store.queued("node-a")
    assert [x.id for x in order(queue)] == [urgent.workload.id, waiting.workload.id]
    assert needs().resources == TWO
