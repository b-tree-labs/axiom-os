# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""W6 as a replay (PRD section 9): a node asks a peer node for a build. ``build.job`` goes
through the in-memory agent provider; the receiving side decides (the peer's state, then
GUARD, then whether the node can afford it, then matching) and the result returns in the
shape of a signed object. Nothing real runs: the backend is the fake."""

from __future__ import annotations

import json

import pytest

from axiom.extensions.builtins.agents.a2a.fake import MemoryNetwork, MemoryProvider
from axiom.extensions.builtins.agents.a2a.gate import Decision
from axiom.extensions.builtins.agents.a2a.seam import AgentSeam
from axiom.extensions.builtins.agents.a2a.store import A2AStore
from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState, WorkOffer
from axiom.extensions.builtins.workloads import (
    RESULT_TYPE,
    Afford,
    BackendState,
    FakeBackend,
    Host,
    Isolation,
    offer_to_body,
    receive_offer,
    result_document,
    verify_result_document,
)

from .a1_support import PERMIT, Bench, envelope, needs, within_cap

ASKER = "@rivet:peer-org#nodeb"
HOST = "@rivet:example-org#nodea"
GOOD = {"conclusion": "success", "runner_name": "runner-1"}


class Nodes:
    def __init__(self, tmp_path, *, peer_state="federated", guard=None, afford=within_cap):
        net = MemoryNetwork()
        self.asker = AgentSeam(MemoryProvider(ASKER, net), lambda a, i, r: PERMIT, A2AStore(tmp_path / "b"))
        self.guard_calls: list[tuple[str, str, str]] = []

        def decide(actor, intent, resource):
            self.guard_calls.append((actor, intent, resource))
            return (guard or (lambda a, i, r: PERMIT))(actor, intent, resource)

        self.decide = decide
        self.receiver = AgentSeam(MemoryProvider(HOST, net), decide, A2AStore(tmp_path / "a"))
        self.bench = Bench()
        self.backend = FakeBackend([BackendState.RUNNING, BackendState.FINISHED], outputs=GOOD)
        self.host = Host(self.bench.store, self.backend, self.bench.runs, here="nodea")
        self.peer_state = lambda node_id: peer_state
        self.afford = afford

    def ask(self, env):
        sent = self.asker.offer_work(
            env.offer.to, env.offer.title, offer_to_body(env), tier=env.offer.tier
        )
        assert sent.ok, sent.reason
        return sent

    def receive(self):
        heard = self.receiver.inbox(consume=True).value["messages"]
        return [
            receive_offer(
                m, host=self.host, peer_state=self.peer_state, guard=self.decide,
                afford=self.afford, now=self.bench.now,
            )
            for m in heard
        ]


def _envelope(**kw):
    args = dict(origin="nodeb", offered_by=ASKER, offer=WorkOffer(to=HOST, title="unit tests", body="", tier="write"))
    args.update(kw)
    return envelope(**args)


def test_w6_a_build_offered_by_a_peer_is_decided_by_the_receiver_and_its_result_returns(tmp_path):
    nodes = Nodes(tmp_path)
    nodes.ask(_envelope())
    [heard] = nodes.receive()
    result = heard.result
    assert result.status == "working" and result.workload.origin == "nodeb"
    assert [e["question"] for e in result.receipt.evidence] == ["guard", "afford", "match"]
    assert heard.heard == ["signature", "peer_state", "guard", "afford", "match"]
    # GUARD was asked about the message and then about the offer, both for the asking peer.
    assert (ASKER, "workloads.offer.write", f"principal://{HOST}") in nodes.guard_calls
    # The hosting node runs it (the fake) and finishes it.
    nodes.host.step(result.workload.id, now=nodes.bench.later(1))
    done = nodes.host.step(result.workload.id, now=nodes.bench.later(60))
    assert done.workload.state is TaskState.COMPLETED
    # The result goes back to the asker as a document in the shape of a signed object.
    doc = result_document(done, nodes.bench.store.receipts(done.workload.id), node="nodea")
    back = nodes.receiver.reply(ASKER, json.dumps(doc), heard.message_id)
    assert back.ok
    [reply] = [m for m in nodes.asker.inbox().value["messages"] if m["reply_to"] == heard.message_id]
    got = json.loads(reply["text"])
    assert got["type"] == RESULT_TYPE and got["workload"]["state"] == "completed"
    assert got["workload"]["outputs"] == GOOD and got["workload"]["idempotency_key"] == "key-1"
    assert [r["state"] for r in got["receipts"]] == ["submitted", "working", "completed"]
    assert set(got["signature"]) == {"alg", "kid", "value"} and got["signature"]["kid"] == "nodea"
    assert verify_result_document(got) == ""
    got["workload"]["outputs"]["conclusion"] = "failure"
    assert verify_result_document(got) != ""  # a result changed on the way no longer verifies


def test_w6_an_offer_delivered_twice_is_admitted_once(tmp_path):
    nodes = Nodes(tmp_path)
    nodes.ask(_envelope())
    nodes.ask(_envelope())
    first, second = nodes.receive()
    assert second.result.repeated and second.result.workload.id == first.result.workload.id
    assert nodes.backend.submitted == 1


@pytest.mark.parametrize("state", ["quarantined", "revoked", "evicted", "discovered", ""])
def test_w6_a_peer_that_is_not_federated_is_not_heard_at_all(tmp_path, state):
    nodes = Nodes(tmp_path, peer_state=state)
    nodes.ask(_envelope())
    [heard] = nodes.receive()
    assert heard.result is None and heard.unmet[0]["id"] == "peer_not_federated" and heard.unmet[0]["fix"]
    assert heard.heard == ["signature", "peer_state"]
    assert nodes.bench.store.list() == [] and nodes.backend.submitted == 0
    assert not any(i.startswith("workloads.offer") for _, i, _ in nodes.guard_calls)


def test_w6_a_peer_cannot_offer_in_another_s_name(tmp_path):
    nodes = Nodes(tmp_path)
    nodes.ask(_envelope(offered_by="@rivet:other-org#nodec", origin="nodec"))
    [heard] = nodes.receive()
    assert heard.result is None and heard.unmet[0]["id"] == "sender_is_not_the_offerer"
    assert nodes.bench.store.list() == []


def test_w6_guard_at_the_receiver_refuses_and_the_asker_gets_the_reason(tmp_path):
    def guard(actor, intent, resource):
        if intent.startswith("workloads.offer"):
            return Decision(False, "deny", "this peer may not offer builds here", "r-deny")
        return PERMIT

    nodes = Nodes(tmp_path, guard=guard)
    nodes.ask(_envelope())
    [heard] = nodes.receive()
    assert heard.result.status == "rejected" and heard.result.workload.run_id is None
    assert heard.result.workload.reason == "this peer may not offer builds here"
    assert nodes.backend.submitted == 0


def test_w6_the_receiver_s_node_and_targets_still_decide(tmp_path):
    def no_room(ask):
        return Afford.no("vitals_over_limit", "the node's vitals are critical", "wait for room")

    nodes = Nodes(tmp_path, afford=no_room)
    nodes.ask(_envelope())
    [heard] = nodes.receive()
    assert heard.result.status == "rejected" and heard.result.unmet()[0]["id"] == "vitals_over_limit"

    nodes = Nodes(tmp_path / "second")
    nodes.ask(_envelope(needs=needs(isolation=Isolation.VM)))
    [heard] = nodes.receive()
    assert heard.result.status == "rejected"
    assert "isolation_not_available" in [u["id"] for u in heard.result.unmet()]


def test_w6_an_act_offer_from_the_peer_is_held_for_a_person(tmp_path):
    nodes = Nodes(tmp_path)
    env = _envelope(offer=WorkOffer(to=HOST, title="deploy", body="", tier="act"))
    # The asking side's own seam holds an act offer too (ADR-276 rule 7), so deliver it directly.
    nodes.asker.provider.offer(WorkOffer(to=HOST, title=env.offer.title, body=offer_to_body(env), tier="act"))
    [heard] = nodes.receive()
    assert heard.result.status == "held" and nodes.backend.submitted == 0


def test_w6_a_message_that_carries_no_offer_is_not_work(tmp_path):
    nodes = Nodes(tmp_path)
    nodes.asker.send(HOST, "please run the unit tests for me")
    [heard] = nodes.receive()
    assert heard.result is None and heard.unmet[0]["id"] == "not_an_offer"
    assert nodes.bench.store.list() == []
