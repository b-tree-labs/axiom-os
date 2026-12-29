# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""When the backend reports a run finished the workload completes or fails with typed
outputs, a completion event is published (ADR-297 D6a), and queued work starts next."""

from __future__ import annotations

from axiom.agents.runs import RunState
from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState
from axiom.extensions.builtins.workloads import BackendState, FakeBackend, Host, bus_publisher, verify_chain
from axiom.infra.bus import EventBus

from .a1_support import HERE, Bench, envelope, permit, within_cap

GOOD = {"conclusion": "success", "runner_name": "runner-1"}


def _setup(outputs=GOOD, script=(BackendState.RUNNING, BackendState.FINISHED)):
    bench = Bench()
    events: list[tuple[str, dict]] = []
    backend = FakeBackend(list(script), outputs=outputs)
    host = Host(bench.store, backend, bench.runs, here=HERE, publish=lambda s, p: events.append((s, p)))
    return bench, backend, host, events


def _offer(host, bench, key="key-1", **kw):
    return host.offer(envelope(key, **kw), guard=permit, afford=within_cap, now=bench.now)


def test_a_finished_run_completes_the_workload_with_outputs_that_match_the_kind():
    bench, backend, host, events = _setup()
    w = _offer(host, bench).workload
    assert host.step(w.id, now=bench.later(1)).workload.state is TaskState.WORKING  # still running
    assert events == []
    done = host.step(w.id, now=bench.later(60)).workload
    assert done.state is TaskState.COMPLETED and dict(done.outputs) == GOOD
    assert bench.runs.get(w.run_id).state is RunState.COMPLETED
    assert [c.name for c in backend.calls] == ["submit", "poll", "poll", "collect"]
    chain = bench.store.receipts(w.id)
    assert [r.state for r in chain] == ["submitted", "working", "completed"] and verify_chain(chain) == ""
    assert events == [
        (
            "workloads.completed",
            {"workload_id": w.id, "run_id": w.run_id, "kind": "build.job", "state": "completed",
             "reason": "", "root": w.id, "parent": None, "target_id": "node-a"},
        )
    ]


def test_outputs_that_do_not_match_the_kind_s_schema_fail_the_workload():
    bench, _, host, events = _setup(outputs={"conclusion": "green"})
    w = _offer(host, bench).workload
    host.step(w.id, now=bench.now)
    failed = host.step(w.id, now=bench.now).workload
    assert failed.state is TaskState.FAILED and failed.reason.startswith("outputs_do_not_match_schema")
    assert dict(failed.outputs) == {} and bench.runs.get(w.run_id).state is RunState.FAILED
    assert events[0][0] == "workloads.failed"


def test_a_failed_run_fails_the_workload_and_a_cancelled_one_cancels_it():
    for script, state, subject in (
        ([BackendState.FAILED], TaskState.FAILED, "workloads.failed"),
        ([BackendState.CANCELLED], TaskState.CANCELED, "workloads.canceled"),
    ):
        bench, backend, host, events = _setup(script=script)
        w = _offer(host, bench).workload
        assert host.step(w.id, now=bench.now).workload.state is state
        assert [e[0] for e in events] == [subject]
        assert "collect" not in [c.name for c in backend.calls]


def test_a_backend_that_cannot_see_the_job_is_asked_again_and_nothing_is_decided():
    bench, _, host, events = _setup(script=[BackendState.LOST, BackendState.QUEUED, BackendState.FINISHED])
    w = _offer(host, bench).workload
    for _ in range(2):
        assert host.step(w.id, now=bench.now).workload.state is TaskState.WORKING
    assert host.step(w.id, now=bench.now).workload.state is TaskState.COMPLETED and len(events) == 1


def test_a_finished_workload_is_settled_once():
    bench, backend, host, events = _setup(script=[BackendState.FINISHED])
    w = _offer(host, bench).workload
    host.step(w.id, now=bench.now)
    host.step(w.id, now=bench.now)
    assert len(events) == 1 and len(bench.store.receipts(w.id)) == 3


def test_d6a_a_finished_run_starts_the_queued_workloads_that_now_fit_in_order():
    bench, backend, host, _ = _setup(script=[BackendState.FINISHED])
    first = _offer(host, bench, "k1").workload
    _offer(host, bench, "k2")
    third = _offer(host, bench, "k3").workload
    bench.later(1)  # arrival decides between equals, so the fourth arrives after the third
    fourth = _offer(host, bench, "k4").workload
    assert bench.store.get(third.id).workload.state is TaskState.SUBMITTED
    host.step(first.id, now=bench.later(30))
    started = host.start_next("node-a", now=bench.now, afford=within_cap)
    assert started == [third.id]
    entry = bench.store.get(third.id)
    assert entry.workload.state is TaskState.WORKING and entry.workload.reason == ""
    assert bench.runs.get(third.run_id).state is RunState.WORKING and entry.started_at == bench.now
    assert bench.store.get(fourth.id).workload.state is TaskState.SUBMITTED
    assert [r.state for r in bench.store.receipts(third.id)] == ["submitted", "submitted", "working"]


def test_the_real_bus_call_sits_behind_the_hook():
    bus = EventBus()
    seen = []
    bus.subscribe("workloads.*", lambda subject, payload: seen.append((subject, payload["state"])))
    bench = Bench()
    host = Host(bench.store, FakeBackend([BackendState.FINISHED], outputs=GOOD), bench.runs, here=HERE,
                publish=bus_publisher(bus))
    w = _offer(host, bench).workload
    host.step(w.id, now=bench.now)
    assert seen == [("workloads.completed", "completed")]
    assert bus.history[-1].source == "workloads"


def test_a_publisher_that_fails_never_fails_the_workload():
    def broken(subject, payload):
        raise RuntimeError("the bus is down")

    bench = Bench()
    host = Host(bench.store, FakeBackend([BackendState.FINISHED], outputs=GOOD), bench.runs, here=HERE, publish=broken)
    w = _offer(host, bench).workload
    assert host.step(w.id, now=bench.now).workload.state is TaskState.COMPLETED
