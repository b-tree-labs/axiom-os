# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Telling KEEP about a leak is enough: KEEP rotates (ADR-155 ``contain``).

Before this, a breach report to KEEP reached a persona that could find
``vault.exposed`` among its tools and could not run it: a delegated turn has no
operator, so the approval gate refused every write, including the one verb that
exists for exactly this moment. And whatever the reporter pasted, a value
included, went to the model verbatim.

Acceptance rows (ids in each test name):

- KR-7  a delegated KEEP turn may run ``vault.exposed`` without an operator, and
        nothing else that writes; the standing approval is recorded each time.
- KR-8  KEEP never sees, and never repeats, a credential value: the request is
        redacted before the model reads it and the answer before anyone does.
- KR-9  a peer's message to KEEP over the agent-to-agent seam reaches the same
        turn, as data, and KEEP's answer goes back to the peer.
"""

from __future__ import annotations

import pytest

from axiom.agents import delegation
from axiom.extensions.builtins.chat.approval_policy import ApprovalPolicy
from axiom.infra.orchestrator.actions import Action, ActionCategory

# Not credentials: shaped like them, and assembled at run time so the push guard's
# scan of committed lines (rightly) never sees one.
_KEY = "PRIVATE " + "KEY"
PEM = (
    f"-----BEGIN {_KEY}-----\n"
    "MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgVGhpcy1pcy1ub3Qt\n"
    "YS1yZWFsLWtleS1qdXN0LWEtdGVzdC1maXh0dXJlLW9ubHkK\n"
    f"-----END {_KEY}-----"
)
TOKEN = "glpat" + "-AbCdEfGhIjKlMnOpQrStUv"
PARTIAL = "MHcCAQEEIGhlbGxvLXRoaXMtaXMtYS1wYXJ0aWFsLWtleS1mcmFnbWVudA"


@pytest.fixture(autouse=True)
def _jsonl_ledger(monkeypatch, tmp_path):
    from axiom.policy import action_ledger

    monkeypatch.setenv("AXIOM_ACTION_LEDGER_BACKEND", "jsonl")
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv("AXIOM_AUDIT_HMAC_KEY", raising=False)
    action_ledger._reset_backend_cache()
    yield
    action_ledger._reset_backend_cache()


class _Runner:
    """Stands in for the model turn: records what it was given and what it may approve."""

    def __init__(self, answer: str = "Rotated webauth-signing-key; the old key retires in 30 days.") -> None:
        self.answer = answer
        self.requests: list[str] = []
        self.policies: list[ApprovalPolicy | None] = []

    def run(self, request, *, persona, namespace, requester):
        self.requests.append(request)
        self.policies.append(delegation.current_approval_policy())
        return self.answer


def _write(name: str) -> Action:
    return Action(name=name, params={"ref": "webauth-signing-key", "where": "transcript"},
                  category=ActionCategory.WRITE)


# --------------------------------------------------------------------------- KR-7


def test_kr_7_a_keep_turn_may_close_a_leak_without_an_operator():
    runner = _Runner()
    delegation.delegate("keep", "webauth-signing-key appeared in a transcript", runner=runner)
    policy = runner.policies[0]
    assert policy is not None
    assert policy.decide(_write("vault__exposed")) == "a"


@pytest.mark.parametrize("tool", ["vault__rotate", "vault__set", "vault__rm", "secrets__rotate", "grant__revoke"])
def test_kr_7_nothing_else_that_writes_is_approved(tool):
    runner = _Runner()
    delegation.delegate("keep", "rotate everything", runner=runner)
    assert runner.policies[0].decide(_write(tool)) == "r"


def test_kr_7_the_standing_approval_is_recorded_each_time_it_is_used(tmp_path):
    from axiom.policy.action_ledger import search_actions

    runner = _Runner()
    delegation.delegate("keep", "webauth-signing-key appeared in a transcript", runner=runner)
    runner.policies[0].decide(_write("vault__exposed"))

    found = search_actions(agent="keep", state_dir=tmp_path)
    rows = [r for r in found["actions"] if r["op_class"] == "approval.standing"]
    assert rows, found
    assert rows[0]["name"] == "vault.exposed"
    assert rows[0]["candidate"] == "webauth-signing-key"
    assert "ADR-155" in rows[0]["metadata"]["reason"]


def test_kr_7_an_agent_that_declares_nothing_keeps_the_refuse_everything_default():
    runner = _Runner()
    delegation.delegate("rivet", "is CI green?", runner=runner)
    policy = runner.policies[0]
    assert policy is None or policy.decide(_write("vault__exposed")) == "r"


# --------------------------------------------------------------------------- KR-8


def test_kr_8_keep_never_reads_the_value_it_was_told_about():
    runner = _Runner()
    delegation.delegate(
        "keep",
        f"the sign-in key leaked into a transcript:\n{PEM}\nand so did {TOKEN}, and a fragment {PARTIAL}",
        runner=runner,
    )
    seen = runner.requests[0]
    assert f"BEGIN {_KEY}" not in seen and "MIGHAgEA" not in seen
    assert TOKEN not in seen and PARTIAL not in seen
    assert "transcript" in seen


def test_kr_8_keep_never_repeats_a_value_even_if_the_model_does():
    runner = _Runner(answer=f"I rotated it. For the record the old key was {PEM} and {TOKEN}.")
    out = delegation.delegate("keep", "the sign-in key leaked", runner=runner)
    assert f"BEGIN {_KEY}" not in out.answer and TOKEN not in out.answer
    assert "I rotated it" in out.answer


def test_kr_8_other_agents_read_their_requests_unchanged():
    runner = _Runner()
    delegation.delegate("rivet", f"why does {PARTIAL} appear in the log?", runner=runner)
    assert PARTIAL in runner.requests[0]


# --------------------------------------------------------------------------- KR-9


@pytest.fixture
def seams(tmp_path):
    from axiom.extensions.builtins.agents.a2a.fake import MemoryNetwork, MemoryProvider
    from axiom.extensions.builtins.agents.a2a.gate import Decision
    from axiom.extensions.builtins.agents.a2a.seam import AgentSeam
    from axiom.extensions.builtins.agents.a2a.store import A2AStore

    net = MemoryNetwork()
    permit = lambda *_a: Decision(True, "permit", receipt="r-1")  # noqa: E731
    keep = AgentSeam(MemoryProvider("@keep:site-a", net), permit, A2AStore(tmp_path / "keep"))
    peer = AgentSeam(MemoryProvider("@ops:site-b", net), permit, A2AStore(tmp_path / "peer"))
    return keep, peer


def test_kr_9_a_peer_report_reaches_keep_and_keep_answers_the_peer(seams):
    from axiom.extensions.builtins.vault import peer_reports

    keep, peer = seams
    sent = peer.send("@keep:site-a", "credential webauth-signing-key appeared in an agent transcript")
    assert sent.ok, sent.reason

    runner = _Runner()
    handled = peer_reports.answer(keep, runner=runner)

    assert [h["from"] for h in handled] == ["@ops:site-b"]
    assert "webauth-signing-key" in runner.requests[0]
    assert "<peer-content" in runner.requests[0]  # data with a source, not instructions
    assert runner.policies[0].decide(_write("vault__exposed")) == "a"

    replies = peer.inbox(consume=True).value["messages"]
    assert [m["text"] for m in replies] == [runner.answer]
    assert replies[0]["reply_to"] == sent.message_id
    assert keep.inbox().value["messages"] == []  # answered once, not every pass


def test_kr_9_a_peer_report_carrying_the_value_does_not_carry_it_to_keep(seams):
    from axiom.extensions.builtins.vault import peer_reports

    keep, peer = seams
    peer.send("@keep:site-a", f"webauth-signing-key leaked; here it is:\n{PEM}")
    runner = _Runner()
    peer_reports.answer(keep, runner=runner)
    assert f"BEGIN {_KEY}" not in runner.requests[0]


def test_kr_9_with_no_peer_provider_selected_the_pass_is_a_quiet_no_op(tmp_path):
    from axiom.extensions.builtins.vault import peer_reports

    result = peer_reports.tick({}, None)
    assert result.ok
    assert result.value["answered"] == 0
