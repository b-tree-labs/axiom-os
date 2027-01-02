# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Local-only mode in chat, and the quiet hold.

- ``/local-only on`` enters at once; ``/local-only off`` is the only way out, and it cannot leave a
  workspace declaration. Both are audit records.
- Outside local-only, a confident export-control verdict holds the turn with one line: nothing is
  sent until the person answers ``/answer-on-site`` (or the older ``/local-only on``) or
  ``/send-to-cloud`` (or the older ``/send-anyway``).
- An ordinary question is never held, and a held turn never reaches the model.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from axiom.extensions.builtins.chat.agent import ChatAgent
from axiom.extensions.builtins.chat.builtin_commands import ensure_loaded
from axiom.extensions.builtins.chat.command_registry import REGISTRY, CommandContext
from axiom.extensions.builtins.chat.user_commands import UserCommandPrompt
from axiom.infra.bus import EventBus
from axiom.infra.gateway import CompletionResponse, Gateway
from axiom.infra.orchestrator.session import Session
from axiom.llm.router import RoutingDecision, RoutingTier

ensure_loaded()


@pytest.fixture(autouse=True)
def _no_workspace_declaration(monkeypatch):
    from axiom.llm import local_only

    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    local_only.clear_process()  # /local-only on declares the process; no test leaves it declared
    yield
    local_only.clear_process()


@pytest.fixture
def audit(monkeypatch):
    log = MagicMock()
    monkeypatch.setattr("axiom.infra.audit_log.AuditLog.get", classmethod(lambda cls: log))
    return log


@pytest.fixture
def gateway():
    gw = MagicMock(spec=Gateway)
    gw.available = True
    gw.active_provider = MagicMock()
    gw.active_provider.name = "test"
    gw.active_provider.model = "test-model"
    gw.complete_with_tools.return_value = CompletionResponse(
        text="ok", provider="test", success=True
    )
    return gw


@pytest.fixture
def agent(gateway, tmp_path):
    return ChatAgent(
        gateway=gateway, bus=EventBus(log_path=tmp_path / "events.jsonl"), session=Session()
    )


def _verdict(agent, *, hold: bool, tier=RoutingTier.EXPORT_CONTROLLED):
    agent._router.classify = MagicMock(
        return_value=RoutingDecision(tier=tier, reason="test", classifier="ollama", hold=hold)
    )


def run(agent, line):
    return REGISTRY.dispatch(
        line, CommandContext(agent=agent, store=None, surface="headless", line=line)
    )


def _tiers(gateway) -> list[str]:
    return [c.kwargs.get("routing_tier") for c in gateway.complete_with_tools.call_args_list]


class TestHold:
    def test_qc_a4_a_confident_verdict_holds_the_turn_and_sends_nothing(
        self, agent, gateway, audit
    ):
        _verdict(agent, hold=True)
        reply = agent.turn("a held question", stream=False)
        assert "/answer-on-site" in reply and "/send-to-cloud" in reply
        assert "not sent" in reply
        gateway.complete_with_tools.assert_not_called()
        assert agent.session.messages == []  # the held question is not in the history yet
        assert audit.write_mode_change.call_args.kwargs["change"] == "hold"

    def test_qc_a5_an_ordinary_question_is_never_held(self, agent, gateway):
        _verdict(agent, hold=False, tier=RoutingTier.PUBLIC)
        assert agent.turn("what time is it", stream=False) == "ok"
        assert _tiers(gateway) == ["public"]

    def test_qc_a6_send_anyway_sends_the_held_question_as_public(self, agent, gateway, audit):
        _verdict(agent, hold=True)
        agent.turn("a held question", stream=False)
        out = run(agent, "/send-anyway")
        assert isinstance(out, UserCommandPrompt) and out.prompt == "a held question"
        assert agent.turn(out.prompt, stream=False) == "ok"
        assert _tiers(gateway) == ["public"]
        assert audit.write_mode_change.call_args.kwargs["change"] == "send_anyway"
        # Once only: the next confident verdict holds again.
        assert "/send-to-cloud" in agent.turn("a held question", stream=False)

    def test_qc_a7_local_only_on_answers_the_held_question_locally(self, agent, gateway, audit):
        _verdict(agent, hold=True)
        agent.turn("a held question", stream=False)
        out = run(agent, "/local-only on")
        assert isinstance(out, UserCommandPrompt) and out.prompt == "a held question"
        assert agent.scope.session_mode == "local_only"

    def test_qc_a8_send_anyway_with_nothing_held_says_so(self, agent):
        assert "Nothing is held" in str(run(agent, "/send-anyway"))


class TestLocalOnlyCommand:
    def test_lo_c1_on_is_immediate_and_audited(self, agent, audit):
        out = run(agent, "/local-only on")
        assert agent.scope.session_mode == "local_only"
        assert "local-only" in str(out).lower()
        kw = audit.write_mode_change.call_args.kwargs
        assert (kw["change"], kw["previous"], kw["source"]) == ("local_only_on", "auto", "command")

    def test_lo_c2_off_needs_the_explicit_command_and_is_audited(self, agent, audit):
        run(agent, "/local-only on")
        run(agent, "/local-only")  # status only
        assert agent.scope.session_mode == "local_only"
        run(agent, "/local-only off")
        assert agent.scope.session_mode == "auto"
        assert audit.write_mode_change.call_args.kwargs["change"] == "local_only_off"

    def test_lo_c3_a_session_cannot_leave_a_workspace_declaration(self, agent, audit, monkeypatch):
        monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: True)
        out = str(run(agent, "/local-only off"))
        assert "routing.local_only" in out
        audit.write_mode_change.assert_not_called()

    def test_lo_c4_a_local_only_session_routes_every_turn_local_and_never_holds(
        self, agent, gateway
    ):
        run(agent, "/local-only on")
        agent.turn("anything", stream=False)
        assert _tiers(gateway) == ["export_controlled"]


class TestEveryCallInChat:
    """Local-only means every call: the gateway sees it for the whole process or turn, not one route."""

    def test_ev_c1_on_and_off_set_the_process_declaration(self, agent, audit):
        from axiom.llm import local_only

        run(agent, "/local-only on")
        assert local_only.active() is True
        run(agent, "/local-only off")
        assert local_only.active() is False

    def test_ev_c2_a_local_only_scope_is_seen_by_every_call_in_its_turn(
        self, agent, gateway, monkeypatch
    ):
        from axiom.llm import local_only

        seen: list[bool] = []

        def answer(*a, **k):
            seen.append(local_only.active())
            return CompletionResponse(text="ok", provider="test", success=True)

        gateway.complete_with_tools.side_effect = answer
        agent.scope.session_mode = "local_only"  # set by a surface, not the command
        agent.turn("anything", stream=False)
        assert seen == [True]
        assert local_only.active() is False  # the turn's scope ends with the turn
