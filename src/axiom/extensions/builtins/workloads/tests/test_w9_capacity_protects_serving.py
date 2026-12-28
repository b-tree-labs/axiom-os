# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""W9 as a replay (PRD section 9): capacity protects serving. A maintenance window opens or
vitals cross a limit and admission stops; queued work stays queued; a workload whose
deadline passes meanwhile takes the fallback. The default answer reads what the node
already records: its windows and KEEL's last vitals verdict."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState
from axiom.extensions.builtins.node import windows
from axiom.extensions.builtins.workloads import (
    BackendState,
    FakeBackend,
    FallbackAction,
    FallbackPlan,
    Host,
    node_afford,
)
from axiom.infra import chain_ledger

from .a1_support import HERE, Bench, envelope, permit


def _vitals(state_dir, verdict, at, **extra):
    path = state_dir / chain_ledger.VITALS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"at": at, "verdict": verdict, **extra}))


@pytest.fixture
def node(tmp_path):
    bench = Bench()
    _vitals(tmp_path, "even keel", bench.now.timestamp())
    bench.state_dir = tmp_path
    bench.backend = FakeBackend([BackendState.RUNNING])
    bench.host = Host(bench.store, bench.backend, bench.runs, here=HERE)
    bench.afford = node_afford(tmp_path)
    return bench


def _offer(node, key, **kw):
    return node.host.offer(
        envelope(key, **kw), guard=permit, afford=node.afford, now=node.now,
        fallbacks=[FallbackPlan(pool="example-org", default=FallbackAction.FORGE_HOSTED_RUNNERS)],
    )


def test_w9_the_default_answer_reuses_the_node_s_windows_and_keel_s_vitals_reading():
    import inspect

    from axiom.extensions.builtins.workloads import afford_node

    source = inspect.getsource(afford_node)
    assert "windows.blocking" in source and "chain_ledger.resource_level" in source


def test_w9_with_room_and_no_window_work_is_admitted(node):
    assert _offer(node, "k1").status == "working"


def test_w9_an_open_maintenance_window_stops_admission_and_closing_it_resumes(node):
    w = windows.open_window(node.state_dir, owner="@pat:example-org", scope=["database"], expect="30m")
    refused = _offer(node, "k1")
    assert refused.status == "rejected" and refused.workload.run_id is None
    unmet = refused.unmet()[0]
    assert unmet["id"] == "maintenance_window_open" and w.window_id in unmet["why"] and unmet["fix"]
    assert refused.fallback.action is FallbackAction.FORGE_HOSTED_RUNNERS
    windows.close_window(node.state_dir, w.window_id, by="@pat:example-org")
    assert _offer(node, "k2").status == "working"


@pytest.mark.parametrize("verdict", ["pressure", "critical"])
def test_w9_vitals_over_a_limit_stop_admission(node, verdict):
    _vitals(node.state_dir, verdict, node.now.timestamp(), critical_mounts=["/data"])
    refused = _offer(node, "k1")
    assert refused.status == "rejected" and refused.unmet()[0]["id"] == "vitals_over_limit"
    assert "/data" in refused.unmet()[0]["why"]
    _vitals(node.state_dir, "even keel", node.now.timestamp())
    assert _offer(node, "k2").status == "working"


def test_w9_a_node_with_no_fresh_reading_is_blind_and_blind_is_not_room(node):
    _vitals(node.state_dir, "even keel", (node.now - timedelta(hours=2)).timestamp())
    refused = _offer(node, "k1")
    assert refused.status == "rejected" and refused.unmet()[0]["id"] == "vitals_blind"


def test_w9_queued_work_stays_queued_while_admission_is_stopped_and_starts_after(node):
    first = _offer(node, "k1").workload
    _offer(node, "k2")
    queued = _offer(node, "k3").workload
    assert node.store.get(queued.id).workload.reason == "queued"
    w = windows.open_window(node.state_dir, owner="@pat:example-org", scope=["node"], expect="30m")
    # Room appears, but the window is open: nothing starts, and nothing running is touched.
    node.host.cancel(first.id, reason="cancelled by its owner", now=node.later(10))
    assert node.host.start_next("node-a", now=node.now, afford=node.afford) == []
    entry = node.store.get(queued.id)
    assert entry.workload.state is TaskState.SUBMITTED and entry.workload.reason == "queued"
    assert node.backend.submitted == 2
    windows.close_window(node.state_dir, w.window_id, by="@pat:example-org")
    assert node.host.start_next("node-a", now=node.later(10), afford=node.afford) == [queued.id]
    assert node.store.get(queued.id).workload.state is TaskState.WORKING and node.backend.submitted == 3


def test_w9_a_queued_workload_whose_deadline_passes_meanwhile_takes_the_fallback(node):
    _offer(node, "k1")
    _offer(node, "k2")
    due = _offer(node, "k3", deadline=node.now + timedelta(seconds=1300)).workload
    patient = _offer(node, "k4").workload
    assert node.store.get(due.id).workload.reason == "queued"
    windows.open_window(node.state_dir, owner="@pat:example-org", scope=["node"], expect="2h")
    plans = [FallbackPlan(pool="example-org", default=FallbackAction.FORGE_HOSTED_RUNNERS)]
    assert node.host.expire(now=node.later(600), fallbacks=plans) == []  # not yet
    expired = node.host.expire(now=node.later(701), fallbacks=plans)
    assert [(e.workload_id, e.fallback.action) for e in expired] == [(due.id, FallbackAction.FORGE_HOSTED_RUNNERS)]
    after = node.store.get(due.id).workload
    assert after.state is TaskState.FAILED and after.reason == "deadline_passed_while_queued"
    last = node.store.receipts(due.id)[-1]
    assert last.state == "failed" and last.detail["fallback"]["action"] == "forge_hosted_runners"
    # The one without a deadline is still queued, and the fake was never asked to run either.
    assert node.store.get(patient.id).workload.reason == "queued" and node.backend.submitted == 2
