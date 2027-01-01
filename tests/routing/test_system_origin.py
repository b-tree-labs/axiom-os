# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A system-originated request skips the semantic export-control classifier (ADR-293 follow-up).

Axiom's own agents answering Axiom's own questions (RIVET on CI, KEEL on the node, CLERK on the
program) carry no person's content, and the small local classifier failing on them routed every
such answer to a local route a laptop does not have: "[EXPORT_CONTROLLED] ... stage-3-fallback".

The rule, acceptance rows SO-A1 to SO-A9:

- The marker is explicit: ``origin="system"`` on the request, set by the agents ``ask`` path and
  nowhere else. Nothing reads the text to decide it is "internal".
- A system request skips the model classifier and its fail-closed fallback, and routes public.
- It does NOT skip a declaration (local-only session, workspace or process), the keyword stage,
  or the ``strict`` posture an operator chose.
- ``address`` carries a person's message verbatim, so it stays ``person`` and is classified.
- Any other origin value, or none, is a person: an unknown marker never loosens routing.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from axiom.llm.router import (
    SENSITIVITY_BALANCED,
    SENSITIVITY_STRICT,
    ClassifierFailure,
    OllamaClassifier,
    QueryRouter,
    RoutingTier,
)


def _router(verdict) -> tuple[QueryRouter, MagicMock]:
    ollama = MagicMock(spec=OllamaClassifier)
    ollama.classify.return_value = verdict
    return QueryRouter(ollama=ollama), ollama


def _failure() -> ClassifierFailure:
    return ClassifierFailure(
        reason="unexpected_response", detail="x", endpoint="http://localhost:11434", model="m"
    )


@pytest.fixture(autouse=True)
def _no_workspace_declaration(monkeypatch):
    from axiom.llm import local_only

    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    local_only.clear_process()
    yield
    local_only.clear_process()


# ---- the router ---------------------------------------------------------------------------------


class TestTheRouter:
    def test_so_a1_a_system_request_skips_the_classifier_and_routes_public(self):
        router, ollama = _router(_failure())
        decision = router.classify(
            "what is main's tip state", sensitivity=SENSITIVITY_BALANCED, origin="system"
        )
        assert decision.tier == RoutingTier.PUBLIC
        assert decision.classifier == "origin"
        assert "system" in decision.reason
        assert decision.hold is False
        ollama.classify.assert_not_called()

    def test_so_a2_a_person_request_is_unchanged_and_still_fails_closed(self):
        router, ollama = _router(_failure())
        decision = router.classify("what is main's tip state", sensitivity=SENSITIVITY_BALANCED)
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.basis == "unchecked"
        ollama.classify.assert_called_once()

    def test_so_a3_a_local_only_session_still_routes_a_system_request_local(self):
        router, ollama = _router(RoutingTier.PUBLIC)
        decision = router.classify("x", session_mode="local_only", origin="system")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.classifier == "session"
        ollama.classify.assert_not_called()

    def test_so_a3_a_local_only_workspace_still_routes_a_system_request_local(self, monkeypatch):
        monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: True)
        router, _ = _router(RoutingTier.PUBLIC)
        decision = router.classify("x", origin="system")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.classifier == "session"

    def test_so_a4_the_keyword_stage_still_reads_a_system_request(self):
        router, ollama = _router(RoutingTier.PUBLIC)
        decision = router.classify(
            "summarize the ITAR technical data package", sensitivity=SENSITIVITY_BALANCED,
            origin="system",
        )
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.classifier == "keyword"
        ollama.classify.assert_not_called()

    def test_so_a5_strict_posture_still_classifies_a_system_request(self):
        router, ollama = _router(_failure())
        decision = router.classify("x", sensitivity=SENSITIVITY_STRICT, origin="system")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        ollama.classify.assert_called_once()

    @pytest.mark.parametrize("origin", ["", "System", "agent", "internal", None])
    def test_so_a6_any_other_origin_is_a_person(self, origin):
        router, ollama = _router(_failure())
        decision = router.classify("x", sensitivity=SENSITIVITY_BALANCED, origin=origin)
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        ollama.classify.assert_called_once()

    def test_so_a7_the_audit_records_the_origin_as_the_deciding_classifier(self, monkeypatch):
        log = MagicMock()
        monkeypatch.setattr("axiom.infra.audit_log.AuditLog.get", classmethod(lambda cls: log))
        router, _ = _router(_failure())
        router.classify("x", sensitivity=SENSITIVITY_BALANCED, origin="system")
        kwargs = log.write_classification.call_args.kwargs
        assert kwargs["classifier"] == "origin"
        assert kwargs["final_tier"] == RoutingTier.PUBLIC.value


# ---- who sets the marker --------------------------------------------------------------------------


class _Recorder:
    """Stands in for the headless runner and records the origin the delegation carried."""

    seen: list[str] = []

    def run(self, request, *, persona, namespace, requester):
        from axiom.agents.delegation import delegation_origin

        _Recorder.seen.append(delegation_origin())
        return "fine"


@pytest.fixture
def recorder(monkeypatch):
    _Recorder.seen = []
    monkeypatch.setattr("axiom.agents.delegation._HeadlessRunner", _Recorder)
    monkeypatch.setattr("axiom.agents.activation.dormant_refusal", lambda key: "")
    return _Recorder


class TestWhoSetsIt:
    def test_so_a8_delegation_defaults_to_a_person(self):
        from axiom.agents.delegation import delegate

        r = _Recorder()
        _Recorder.seen = []
        delegate("keel", "check the docs", runner=r)
        assert _Recorder.seen == ["person"]

    def test_so_a8_delegation_carries_a_declared_system_origin(self):
        from axiom.agents.delegation import delegate, delegation_origin

        r = _Recorder()
        _Recorder.seen = []
        delegate("keel", "check the docs", runner=r, origin="system")
        assert _Recorder.seen == ["system"]
        assert delegation_origin() == "person"  # reset after the run

    def test_so_a8_an_unknown_origin_is_refused_before_anything_runs(self):
        from axiom.agents.delegation import DelegationError, delegate

        r = _Recorder()
        _Recorder.seen = []
        with pytest.raises(DelegationError):
            delegate("keel", "check the docs", runner=r, origin="internal")
        assert _Recorder.seen == []

    def test_so_a8_the_ask_skill_marks_its_request_system(self, recorder):
        from axiom.extensions.builtins.agents.skills.ask import ask

        result = ask({"agent": "keel", "request": "what is the node's disk state"})
        assert result.ok, result.errors
        assert recorder.seen == ["system"]

    def test_so_a8_the_ask_skill_over_mcp_is_system(self, recorder):
        from types import SimpleNamespace

        from axiom.extensions.builtins.agents.skills.ask import ask

        ask({"agent": "keel", "request": "disk state"}, SimpleNamespace(surface="mcp"))
        assert recorder.seen == ["system"]

    @pytest.mark.parametrize("surface", ["cli", "chat", "web"])
    def test_so_a9_the_ask_skill_typed_by_a_person_is_a_person(self, recorder, surface):
        from types import SimpleNamespace

        from axiom.extensions.builtins.agents.skills.ask import ask

        ask({"agent": "keel", "request": "disk state"}, SimpleNamespace(surface=surface))
        assert recorder.seen == ["person"]

    def test_so_a9_the_address_skill_keeps_a_persons_message_a_person(self, recorder):
        from axiom.extensions.builtins.agents.skills.address import address

        result = address({"message": "@keel what is the node's disk state"})
        assert result.ok, result.errors
        assert recorder.seen == ["person"]


class TestTheMarkerReachesTheRouter:
    def test_so_a8_the_headless_runner_puts_the_origin_on_the_scope(self, monkeypatch):
        from axiom.agents import delegation
        from axiom.extensions.builtins.chat.scope import ChatScope

        seen: list[str] = []

        class _Chat:
            def __init__(self, **_kw):
                pass

            def new_scope(self):
                return ChatScope()

            def turn(self, request, *, stream, scope):
                seen.append(scope.request_origin)
                return "ok"

        monkeypatch.setattr("axiom.extensions.builtins.chat.headless.HeadlessChat", _Chat)
        monkeypatch.setattr("axiom.infra.gateway.Gateway", lambda *a, **k: None)
        token = delegation._ORIGIN.set("system")
        try:
            delegation._HeadlessRunner().run("x", persona="p", namespace="n", requester="")
        finally:
            delegation._ORIGIN.reset(token)
        assert seen == ["system"]

    def test_so_a8_a_new_scope_is_a_person(self):
        from axiom.extensions.builtins.chat.scope import ChatScope

        assert ChatScope().request_origin == "person"

    @pytest.mark.parametrize("origin", ["person", "system"])
    def test_so_a8_the_chat_turn_passes_the_scope_origin_to_the_router(self, origin, tmp_path):
        from axiom.extensions.builtins.chat.agent import ChatAgent
        from axiom.extensions.builtins.chat.scope import ChatScope
        from axiom.infra.bus import EventBus
        from axiom.infra.gateway import CompletionResponse, Gateway
        from axiom.infra.orchestrator.session import Session
        from axiom.llm.router import RoutingDecision

        gw = MagicMock(spec=Gateway)
        gw.available = True
        gw.active_provider = MagicMock()
        gw.active_provider.name = "test"
        gw.active_provider.model = "test-model"
        gw.complete_with_tools.return_value = CompletionResponse(
            text="ok", provider="test", success=True
        )
        agent = ChatAgent(
            gateway=gw, bus=EventBus(log_path=tmp_path / "events.jsonl"), session=Session()
        )
        agent._router.classify = MagicMock(
            return_value=RoutingDecision(tier=RoutingTier.PUBLIC, reason="t", classifier="origin")
        )
        scope = ChatScope(session=Session())
        scope.request_origin = origin
        agent.turn("what is main's tip state", stream=False, scope=scope)
        assert agent._router.classify.call_args.kwargs.get("origin") == origin
