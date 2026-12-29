# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-276 rule 5 and ADR-297 D6a: cancelling a workload cancels its run through the backend,
an ended parent cancels its children at their next step, and a fan-out declares how it joins."""

from __future__ import annotations

import pytest

from axiom.agents.runs import RunState
from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState
from axiom.extensions.builtins.workloads import (
    BackendState,
    FakeBackend,
    Host,
    Join,
    Resources,
    join,
    verify_chain,
)

from .a1_support import HERE, Bench, envelope, permit, target, within_cap

C, F, X, W, S = (
    TaskState.COMPLETED, TaskState.FAILED, TaskState.CANCELED, TaskState.WORKING, TaskState.SUBMITTED,
)


def _host(bench, backend=None, **kw):
    return Host(bench.store, backend or FakeBackend([BackendState.RUNNING]), bench.runs, here=HERE, **kw)


def _offer(host, bench, env):
    return host.offer(env, guard=permit, afford=within_cap, now=bench.now)


def test_rule5_cancelling_a_workload_cancels_its_run_through_the_backend():
    bench = Bench()
    backend = FakeBackend([BackendState.RUNNING])
    host = _host(bench, backend)
    w = _offer(host, bench, envelope()).workload
    assert [c.name for c in backend.calls] == ["submit"]
    entry = host.cancel(w.id, reason="cancelled by its owner", now=bench.later(5))
    assert entry.workload.state is TaskState.CANCELED and entry.workload.reason == "cancelled by its owner"
    assert [c.name for c in backend.calls] == ["submit", "cancel"]
    assert bench.runs.get(w.run_id).state is RunState.CANCELLED
    chain = bench.store.receipts(w.id)
    assert [r.state for r in chain] == ["submitted", "working", "canceled"] and verify_chain(chain) == ""
    # Cancelling again changes nothing and calls nothing.
    host.cancel(w.id, reason="again", now=bench.now)
    assert [c.name for c in backend.calls] == ["submit", "cancel"] and len(bench.store.receipts(w.id)) == 3


def test_rule5_a_queued_workload_is_cancelled_without_touching_the_backend():
    bench = Bench()
    backend = FakeBackend([BackendState.RUNNING])
    host = _host(bench, backend)
    for key in ("k1", "k2"):
        _offer(host, bench, envelope(key))
    queued = _offer(host, bench, envelope("k3")).workload
    host.cancel(queued.id, reason="no longer needed", now=bench.now)
    assert bench.store.get(queued.id).workload.state is TaskState.CANCELED
    assert [c.name for c in backend.calls] == ["submit", "submit"]
    assert bench.runs.get(queued.run_id).state is RunState.CANCELLED


@pytest.mark.parametrize("ending", ["canceled", "failed", "orphaned"])
def test_rule5_an_ended_parent_cancels_its_children_at_their_next_step(ending):
    bench = Bench(target(cap=Resources(cpu_cores=8, memory_mb=32_000, disk_mb=90_000)))
    backend = FakeBackend([BackendState.RUNNING])
    host = _host(bench, backend)
    parent = _offer(host, bench, envelope("parent")).workload
    child = _offer(host, bench, envelope("child", parent=parent.id)).workload
    bystander = _offer(host, bench, envelope("bystander")).workload
    assert bench.store.get(child.id).workload.root == parent.id
    assert host.step(child.id, now=bench.now).workload.state is TaskState.WORKING  # nothing ended yet
    if ending == "canceled":
        host.cancel(parent.id, reason="stop", now=bench.now)
    elif ending == "failed":
        backend.script_for(parent.run_id, [BackendState.FAILED])
        host.step(parent.id, now=bench.now)
    else:
        bench.store.forget(parent.id)  # the parent's record is gone: the child is an orphan
    # Not yet: a child is cancelled at its next step, not behind its back.
    assert bench.store.get(child.id).workload.state is TaskState.WORKING
    after = host.step(child.id, now=bench.later(1)).workload
    assert after.state is TaskState.CANCELED and after.reason == f"parent_{ending}"
    assert bench.runs.get(child.run_id).state is RunState.CANCELLED
    # The negative control: a workload with no parent takes its step and keeps working.
    assert host.step(bystander.id, now=bench.now).workload.state is TaskState.WORKING


def test_d6a_a_child_offered_under_an_ended_parent_is_refused():
    bench = Bench()
    host = _host(bench)
    parent = _offer(host, bench, envelope("parent")).workload
    host.cancel(parent.id, reason="stop", now=bench.now)
    refused = _offer(host, bench, envelope("child", parent=parent.id))
    assert refused.status == "rejected" and refused.unmet()[0]["id"] == "parent_canceled"
    assert _offer(host, bench, envelope("orphan", parent="wl_missing")).unmet()[0]["id"] == "parent_orphaned"


@pytest.mark.parametrize(
    ("rule", "states", "status", "cancel"),
    [
        (Join.all(), [C, C, C], "met", []),
        (Join.all(), [C, W, C], "waiting", []),
        (Join.all(), [C, F, W], "failed", ["c"]),
        (Join.all(), [C, X, S], "failed", ["c"]),
        (Join.any(), [W, C, S], "met", ["a", "c"]),
        (Join.any(), [F, W, W], "waiting", []),
        (Join.any(), [F, X, F], "failed", []),
        (Join.count(2), [C, W, C], "met", ["b"]),
        (Join.count(2), [C, F, W], "waiting", []),
        (Join.count(2), [C, F, F], "failed", []),
        (Join.count(2, rest="leave"), [C, C, W], "met", []),
        (Join.any(rest="leave"), [C, W, W], "met", []),
    ],
)
def test_d6a_a_fan_out_joins_by_all_any_or_a_count_and_says_what_happens_to_the_rest(rule, states, status, cancel):
    outcome = join(list(zip("abc", states)), rule)
    assert outcome.status == status and list(outcome.cancel) == cancel


def test_d6a_a_join_that_cannot_be_met_is_refused_when_declared():
    with pytest.raises(ValueError):
        Join.count(0)
    with pytest.raises(ValueError):
        Join.any(rest="forget")
    with pytest.raises(ValueError):
        join([("a", C)], Join.count(2))  # two successes are asked of one child
