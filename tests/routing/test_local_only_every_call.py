# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Local-only means every call, and no classifier at all fails closed where a local route exists (ADR-293).

- NC: a classifier that does not answer the availability check routes the turn local whenever the
  node has a local route (a provider cleared for controlled content that is not hosted). A node with
  no local route keeps the posture's fallback and says so once, at the first turn.
- EV: with local-only declared (session, workspace or start flag), every gateway call routes local:
  ``complete()`` and a tool call or stream that asked for no tier, not only a classified chat turn.
"""

from __future__ import annotations

import logging
from unittest.mock import MagicMock, patch

import pytest

from axiom.llm import local_only
from axiom.llm.router import SENSITIVITY_BALANCED, OllamaClassifier, QueryRouter, RoutingTier


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setattr("axiom.llm.router._warned_no_local_route", False)
    local_only.clear_process()
    yield
    local_only.clear_process()


def _router_with_no_classifier() -> QueryRouter:
    ollama = MagicMock(spec=OllamaClassifier)
    ollama.classify.return_value = None  # the availability check failed: no classifier here
    return QueryRouter(ollama=ollama)


# ---- NC: no classifier at all ------------------------------------------------------------------


class TestNoClassifierAtStartup:
    def test_nc_a1_with_a_local_route_it_fails_closed(self, monkeypatch):
        monkeypatch.setattr("axiom.llm.tier_policy.has_local_route", lambda: True)
        decision = _router_with_no_classifier().classify("q", sensitivity=SENSITIVITY_BALANCED)
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.basis == "unchecked"
        assert "no classifier" in decision.reason

    def test_nc_a2_with_no_local_route_it_keeps_the_fallback_and_warns_once(
        self, monkeypatch, caplog
    ):
        monkeypatch.setattr("axiom.llm.tier_policy.has_local_route", lambda: False)
        router = _router_with_no_classifier()
        with caplog.at_level(logging.WARNING, logger="axiom.llm.router"):
            first = router.classify("q", sensitivity=SENSITIVITY_BALANCED)
            router.classify("q", sensitivity=SENSITIVITY_BALANCED)
        assert first.tier == RoutingTier.PUBLIC
        warnings = [r for r in caplog.records if "no local provider" in r.getMessage()]
        assert len(warnings) == 1

    def test_nc_a3_a_local_route_is_a_cleared_provider_that_is_not_hosted(
        self, tmp_path, monkeypatch
    ):
        from axiom.llm import tier_policy

        monkeypatch.setattr("axiom.llm.gateway.default_providers_dir", lambda: tmp_path)
        path = tmp_path / "llm-providers.toml"

        def declare(endpoint: str, tier: str) -> bool:
            path.write_text(
                f'[[gateway.providers]]\nname = "p"\nendpoint = "{endpoint}"\nrouting_tier = "{tier}"\n'
            )
            tier_policy._entries_cache.clear()
            return tier_policy.has_local_route()

        assert declare("http://localhost:11434/v1", "export_controlled") is True
        assert declare("http://gpu-01.internal:8000/v1", "export_controlled") is True
        assert declare("https://api.portkey.ai/v1", "export_controlled") is False  # hosted
        assert declare("http://localhost:11434/v1", "public") is False  # not cleared
        path.unlink()
        tier_policy._entries_cache.clear()
        assert tier_policy.has_local_route() is False


# ---- EV: every call ------------------------------------------------------------------------------


def _gateway(monkeypatch, *, with_local: bool = True):
    from axiom.llm.gateway import Gateway, LLMProvider

    monkeypatch.setenv("FAKE_KEY", "sk-test")
    cloud = LLMProvider(
        name="cloud",
        endpoint="https://api.openai.com/v1",
        model="m",
        api_key_env="FAKE_KEY",
        priority=1,
        use_for=["chat", "extraction", "fallback"],
        routing_tier="public",
    )
    local = LLMProvider(
        name="local",
        endpoint="http://localhost:11434/v1",
        model="m",
        api_key_env="",
        priority=50,
        use_for=["chat", "extraction", "fallback"],
        routing_tier="export_controlled",
    )
    with patch.object(Gateway, "_load_config", lambda self: None):
        gw = Gateway()
    gw.providers = [cloud, local] if with_local else [cloud]
    return gw


class TestEveryCall:
    def test_ev_a1_a_tierless_complete_goes_local_when_local_only(self, monkeypatch):
        from axiom.llm.gateway import GatewayResponse

        gw = _gateway(monkeypatch)
        seen: list[str] = []

        def call(p, *a, **k):
            seen.append(p.name)
            return GatewayResponse(text="ok", provider=p.name, success=True)

        with patch.object(type(gw), "_call_provider", side_effect=call):
            gw.complete("summarise this")
            local_only.declare_process()
            gw.complete("summarise this")
        assert seen == ["cloud", "local"]

    def test_ev_a1_with_no_local_route_a_tierless_complete_is_refused_not_sent(self, monkeypatch):
        gw = _gateway(monkeypatch, with_local=False)
        local_only.declare_process()
        with patch.object(type(gw), "_call_provider", side_effect=AssertionError("sent")) as sent:
            resp = gw.complete("summarise this")
        assert resp.success is False
        sent.assert_not_called()

    def test_ev_a2_a_tool_call_that_asked_for_no_tier_goes_local(self, monkeypatch):
        from axiom.llm.gateway import CompletionResponse

        gw = _gateway(monkeypatch)
        local_only.declare_process()
        with (
            patch.object(
                type(gw),
                "_call_provider_with_tools",
                side_effect=lambda p, *a, **k: CompletionResponse(
                    text="ok", provider=p.name, success=True
                ),
            ),
            patch("axiom.infra.audit_log.AuditLog.get", return_value=MagicMock()),
        ):
            resp = gw.complete_with_tools([{"role": "user", "content": "q"}], principal="person")
        assert resp.provider == "local"

    def test_ev_a3_a_stream_that_asked_for_no_tier_goes_local(self, monkeypatch):
        gw = _gateway(monkeypatch)
        local_only.declare_process()
        picked: list[str] = []
        real = type(gw)._select_provider

        def spy(self, task, routing_tier="any", *a, **k):
            picked.append(routing_tier)
            return real(self, task, routing_tier, *a, **k)

        with (
            patch.object(type(gw), "_select_provider", spy),
            patch.object(type(gw), "_ordered_candidates", return_value=[]),
        ):
            list(gw.stream_with_tools([{"role": "user", "content": "q"}], principal="person"))
        assert picked == ["export_controlled"]

    def test_ev_a4_the_workspace_declaration_and_a_turn_scope_count(self, monkeypatch):
        assert local_only.active() is False
        with local_only.scoped(True):
            assert local_only.active() is True
        assert local_only.active() is False
        monkeypatch.setattr(local_only, "workspace_declared", lambda: True)
        assert local_only.active() is True

    def test_ev_a5_local_only_never_loosens_a_controlled_request(self):
        assert local_only.effective_tier("export_controlled") == "export_controlled"
        assert local_only.effective_tier("any") == "any"
        local_only.declare_process()
        for tier in ("any", "public", "private", "export_controlled"):
            assert local_only.effective_tier(tier) == "export_controlled"
