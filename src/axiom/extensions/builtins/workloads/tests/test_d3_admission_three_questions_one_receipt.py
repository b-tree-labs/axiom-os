# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D3: admission is one decision with three questions and one receipt."""

from __future__ import annotations

import inspect
from datetime import timedelta

import pytest

from axiom.extensions.builtins.agents.a2a.gate import Decision
from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState
from axiom.extensions.builtins.workloads import (
    REASON_HELD,
    REASON_QUEUED,
    Afford,
    FallbackAction,
    FallbackPlan,
    Resources,
    admission,
    verify_chain,
)
from axiom.governance.classification import Classification

from .a1_support import DENY, HERE, NOW, Bench, deny, envelope, hold, needs, permit, target


def test_d3_admit_is_one_function_with_injected_answers():
    params = inspect.signature(admission.admit).parameters
    assert {"targets", "guard", "afford", "now"} <= set(params)
    assert all(params[p].kind is inspect.Parameter.KEYWORD_ONLY for p in ("targets", "guard", "afford", "now"))


def test_d3_an_admitted_offer_is_working_with_a_steward_a_run_and_one_receipt():
    bench = Bench()
    result = bench.admit(envelope())
    w = result.workload
    assert result.status == "working" and w.state is TaskState.WORKING
    assert str(w.steward) == "@rivet:example-org" and w.run_id and result.target_id == "node-a"
    receipt = result.receipt
    assert w.admission == receipt.id
    assert receipt.decision_type == "choice" and receipt.chosen == "admit"
    assert receipt.chosen in receipt.options and receipt.decider_kind == "rule" and receipt.outcome is None
    assert [e["question"] for e in receipt.evidence] == ["guard", "afford", "match"]
    assert all(e["answer"] == "yes" for e in receipt.evidence)
    assert receipt.evidence[0]["receipt"] == "r-permit"
    assert bench.store.get(w.id).admission == receipt


def test_d3_question_1_asks_guard_on_the_offer_intent_for_the_tier_and_the_recipient():
    asked = []

    def guard(actor, intent, resource):
        asked.append((actor, intent, resource))
        return Decision(True, "permit", "", "r-1")

    Bench(guard=guard).admit(envelope(tier="read"))
    assert asked == [("@rivet:example-org", "workloads.offer.read", "principal://@rivet:example-org")]


def test_d3_the_default_guard_is_the_agent_gate_s_path_to_decide():
    from axiom.extensions.builtins.agents.a2a import gate

    assert admission.default_guard is gate.axiom_decider


def test_d3_a_guard_refusal_is_rejected_with_the_reason_and_asks_nothing_else():
    asked = []

    def afford(ask):
        asked.append(ask)
        return Afford.yes()

    bench = Bench(guard=deny, afford=afford)
    result = bench.admit(envelope())
    w = result.workload
    assert result.status == "rejected" and w.state is TaskState.REJECTED and w.run_id is None
    assert w.reason == DENY.reason and result.receipt.chosen == "reject"
    assert result.unmet()[0]["id"] == "guard_refused" and result.unmet()[0]["fix"]
    assert asked == [] and result.fallback is None
    # The negative control: the same offer with a permit is admitted.
    assert Bench(guard=permit).admit(envelope()).status == "working"


def test_d3_a_guard_that_asks_a_person_holds_the_offer_as_submitted():
    result = Bench(guard=hold).admit(envelope())
    assert result.status == "held"
    assert result.workload.state is TaskState.SUBMITTED and result.workload.reason == REASON_HELD
    assert result.workload.run_id is None and result.receipt.chosen == "hold"


def test_d3_an_act_offer_from_another_node_is_held_for_a_person_whoever_decided():
    remote = envelope(tier="act", origin="nodeb", offered_by="@rivet:peer-org#nodeb")
    result = Bench(guard=permit).admit(remote)
    assert result.status == "held" and result.workload.reason == REASON_HELD
    assert result.unmet()[0]["id"] == "act_offer_waits_for_a_person"
    # Negative controls: a write offer from that node, and an act offer made on this node.
    assert Bench(guard=permit).admit(envelope(origin="nodeb", offered_by="@rivet:peer-org#nodeb")).status == "working"
    assert Bench(guard=permit).admit(envelope(tier="act", origin=HERE)).status == "working"


def test_d3_question_2_a_node_that_cannot_afford_it_refuses_and_names_the_fallback():
    def window(ask):
        return Afford.no("maintenance_window_open", "a maintenance window is open on node", "wait for it to close")

    plans = [FallbackPlan(pool="example-org", default=FallbackAction.NONE)]
    result = Bench(afford=window, fallbacks=plans).admit(envelope())
    assert result.status == "rejected" and result.workload.run_id is None
    assert result.unmet()[0]["id"] == "maintenance_window_open" and result.unmet()[0]["fix"]
    assert [e["answer"] for e in result.receipt.evidence] == ["yes", "no"]
    assert result.fallback.action is FallbackAction.NONE and result.fallback.source == "pool"
    assert result.receipt.evidence[-1]["code"] == "maintenance_window_open"
    # Negative control, and the default plan when none is declared.
    assert Bench().admit(envelope()).status == "working"
    assert Bench(afford=window).admit(envelope()).fallback.action is FallbackAction.FORGE_HOSTED_RUNNERS


def test_d3_question_3_no_fitting_target_refuses_with_each_target_s_reason():
    small = target(resources=Resources(cpu_cores=1, memory_mb=16_384, disk_mb=50_000, wall_clock_seconds=3600))
    result = Bench(small).admit(envelope())
    assert result.status == "rejected"
    codes = [u["id"] for u in result.unmet()]
    assert codes[0] == "no_target_fits" and "above_ceiling.cpu_cores" in codes
    assert [e["answer"] for e in result.receipt.evidence] == ["yes", "not asked", "no"]
    assert result.fallback is not None
    assert Bench(target()).admit(envelope()).status == "working"


def test_d4_a_workload_above_a_ceiling_is_refused_before_anything_is_built():
    bench = Bench()
    result = bench.admit(envelope(needs=needs(classification=Classification.REGULATED)))
    assert result.status == "rejected" and result.workload.run_id is None
    assert "above_classification_ceiling" in [u["id"] for u in result.unmet()]
    assert bench.runs.list() == []


def test_d4_a_controlled_code_is_refused_outright_until_a_run_list_can_be_resolved():
    controlled = target(requires_controlled_execution=True)
    result = Bench(controlled).admit(envelope(needs=needs(controlled_code=True)))
    assert result.status == "rejected" and result.fallback is None
    unmet = result.unmet()[0]
    assert unmet["id"] == "controlled_code_no_run_list" and "no run list can be resolved yet" in unmet["why"]
    # The negative control: the same target takes the same work when its code is not controlled.
    assert Bench(controlled).admit(envelope()).status == "working"


@pytest.mark.parametrize(
    ("change", "code"),
    [
        ({"kind": "review.everything", "needs": needs(kind="review.everything")}, "unknown_kind"),
        ({"needs": needs(kind="build.batch")}, "kind_mismatch"),
        ({"inputs": {"repository": "example-org/app"}}, "inputs_do_not_match_schema"),
        ({"tier": "delete"}, "unknown_tier"),
    ],
)
def test_d3_an_offer_that_is_not_well_formed_for_its_kind_is_rejected_with_a_code(change, code):
    result = Bench().admit(envelope(**change))
    assert result.status == "rejected" and result.unmet()[0]["id"] == code
    assert result.unmet()[0]["why"] and result.unmet()[0]["fix"]
    assert Bench().admit(envelope()).status == "working"


def test_d6a_a_target_that_is_full_admits_and_queues_and_admission_still_binds():
    bench = Bench()
    first = bench.admit(envelope("k1"))
    second = bench.admit(envelope("k2"))
    third = bench.admit(envelope("k3"))  # cap is 4 cores; each asks for 2
    assert (first.status, second.status, third.status) == ("working", "working", "queued")
    w = third.workload
    assert w.state is TaskState.SUBMITTED and w.reason == REASON_QUEUED
    assert w.steward is not None and w.run_id is not None and third.receipt.chosen == "queue"
    assert third.queued_until == NOW + timedelta(seconds=600)
    assert bench.runs.get(w.run_id).workload_id == w.id


def test_rule5_every_state_change_is_a_receipt_in_one_chain():
    bench = Bench()
    w = bench.admit(envelope()).workload
    chain = bench.store.receipts(w.id)
    assert [r.state for r in chain] == ["submitted", "working"]
    assert chain[0].previous == "" and chain[1].previous == chain[0].digest
    assert verify_chain(chain) == ""
    refused = Bench(guard=deny)
    rejected = refused.admit(envelope())
    chain = refused.store.receipts(rejected.workload.id)
    assert [r.state for r in chain] == ["submitted", "rejected"] and verify_chain(chain) == ""
