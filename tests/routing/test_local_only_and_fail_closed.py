# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Local-only mode, a classifier that fails closed, and a classifier that holds rather than reroutes.

The three rules that make it safe to switch on a public cloud route (ADR-293, issues #2525
and #2528):

- LO: a session or workspace declared local-only sends every call to a local placement, with no
  classifier call, deterministically.
- FC: a classifier that errors, times out, answers garbage or cannot be reached routes the turn local.
  "Public" is only ever an explicit verdict.
- QC: a confident export-control verdict outside local-only mode is marked ``hold``: a surface that
  can ask the person holds the turn; it never quietly reroutes. Ordinary questions are never held.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from axiom.llm.router import (
    SENSITIVITY_BALANCED,
    SENSITIVITY_PERMISSIVE,
    ClassifierFailure,
    OllamaClassifier,
    QueryRouter,
    RoutingTier,
)


def _router(verdict) -> tuple[QueryRouter, MagicMock]:
    ollama = MagicMock(spec=OllamaClassifier)
    ollama.classify.return_value = verdict
    return QueryRouter(ollama=ollama), ollama


def _failure(reason: str) -> ClassifierFailure:
    return ClassifierFailure(
        reason=reason, detail="x", endpoint="http://localhost:11434", model="m"
    )


@pytest.fixture(autouse=True)
def _no_workspace_declaration(monkeypatch):
    """No test reads the operator's real settings for the workspace declaration."""
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)


# ---- LO: local-only is declared, deterministic, and skips the classifier ------------------------


class TestLocalOnlyMode:
    def test_lo_a1_a_local_only_session_routes_local_with_no_classifier_call(self):
        router, ollama = _router(RoutingTier.PUBLIC)
        decision = router.classify("an ordinary question", session_mode="local_only")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.classifier == "session"
        assert decision.hold is False
        ollama.classify.assert_not_called()

    def test_lo_a1_the_older_mode_name_is_the_same_mode(self):
        router, ollama = _router(RoutingTier.PUBLIC)
        decision = router.classify("an ordinary question", session_mode="export_controlled")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        ollama.classify.assert_not_called()

    def test_lo_a2_a_workspace_declaration_makes_an_auto_session_local_only(self, monkeypatch):
        monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: True)
        router, ollama = _router(RoutingTier.PUBLIC)
        decision = router.classify("an ordinary question", session_mode="auto")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.classifier == "session"
        assert "routing.local_only" in decision.reason
        ollama.classify.assert_not_called()

    def test_lo_a2_a_workspace_declaration_is_not_relaxed_by_a_public_session(self, monkeypatch):
        monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: True)
        router, _ = _router(RoutingTier.PUBLIC)
        decision = router.classify("an ordinary question", session_mode="public")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED

    def test_lo_a3_a_damaged_settings_file_reads_as_local_only(self):
        from axiom.extensions.builtins.settings.store import _DEFAULTS, _SAFE_ON_DAMAGE

        assert _DEFAULTS["routing.local_only"] is False
        assert _SAFE_ON_DAMAGE["routing.local_only"] is True


# ---- FC: an unreadable verdict routes local -------------------------------------------------------


class TestFailClosed:
    @pytest.mark.parametrize(
        "reason",
        [
            "ollama_unreachable",
            "model_not_loaded",
            "timeout",
            "unexpected_response",
            "transport_error",
        ],
    )
    def test_fc_a1_a_classifier_failure_routes_local_in_the_default_posture(self, reason):
        router, _ = _router(_failure(reason))
        decision = router.classify("an ordinary question", sensitivity=SENSITIVITY_BALANCED)
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.basis == "unchecked"
        assert decision.hold is False  # nothing was judged, so there is nothing to ask about

    def test_fc_a1_the_default_posture_with_no_argument_fails_closed(self):
        router, _ = _router(_failure("timeout"))
        with patch.object(QueryRouter, "_resolve_sensitivity", return_value=SENSITIVITY_BALANCED):
            decision = router.classify("an ordinary question")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED

    def test_fc_a2_public_is_an_explicit_verdict(self):
        router, _ = _router(RoutingTier.PUBLIC)
        decision = router.classify("an ordinary question", sensitivity=SENSITIVITY_BALANCED)
        assert decision.tier == RoutingTier.PUBLIC
        assert decision.basis == "examined"

    def test_fc_a2_permissive_is_the_named_opt_out_and_asks_no_classifier(self):
        router, ollama = _router(_failure("timeout"))
        decision = router.classify("an ordinary question", sensitivity=SENSITIVITY_PERMISSIVE)
        assert decision.tier == RoutingTier.PUBLIC
        ollama.classify.assert_not_called()

    @pytest.mark.parametrize("verdict", ["timeout", "garbage"])
    def test_fc_a3_no_gateway_path_reaches_an_uncleared_provider(self, verdict, monkeypatch):
        """#2525 item 2: with the verdict timed out or unreadable, no selection path returns a provider
        not cleared for controlled content: tier selection, a pinned provider, or a per-call prefer."""
        from axiom.llm.gateway import Gateway, LLMProvider

        monkeypatch.setenv("FAKE_KEY", "sk-test")
        public = LLMProvider(
            name="cloud",
            endpoint="https://api.openai.com/v1",
            model="m",
            api_key_env="FAKE_KEY",
            priority=1,
            use_for=["chat", "fallback"],
            routing_tier="public",
        )
        local = LLMProvider(
            name="local",
            endpoint="http://localhost:11434/v1",
            model="m",
            api_key_env="",
            priority=50,
            use_for=["chat", "fallback"],
            routing_tier="export_controlled",
        )
        with patch.object(Gateway, "_load_config", lambda self: None):
            gw = Gateway()
        gw.providers = [public, local]

        failure = _failure("unexpected_response" if verdict == "garbage" else "timeout")
        router, _ = _router(failure)
        tier = router.classify("an ordinary question", sensitivity=SENSITIVITY_BALANCED).tier.value

        assert gw._select_provider("chat", tier).name == "local"
        assert gw._select_provider("chat", tier, prefer="cloud").name == "local"
        gw._provider_override = "cloud"
        assert gw._select_provider("chat", tier).name == "local"
        gw._provider_override = None
        gw.providers = [public]
        assert gw._select_provider("chat", tier) is None


# ---- QC: the classifier holds, quietly, and never reroutes ---------------------------------------


class TestQuietClassifier:
    def test_qc_a1_a_confident_slm_verdict_is_a_hold(self):
        router, _ = _router(RoutingTier.EXPORT_CONTROLLED)
        decision = router.classify("a question", sensitivity=SENSITIVITY_BALANCED)
        assert decision.hold is True

    def test_qc_a1_a_keyword_match_is_a_hold(self):
        router, _ = _router(RoutingTier.PUBLIC)
        with patch.object(QueryRouter, "_keyword_check", return_value=["a listed term"]):
            decision = router.classify("a question", sensitivity=SENSITIVITY_BALANCED)
        assert decision.hold is True

    @pytest.mark.parametrize("verdict", [RoutingTier.PUBLIC, "uncertain"])
    def test_qc_a2_an_ordinary_or_uncertain_question_is_never_held(self, verdict):
        router, _ = _router(verdict)
        decision = router.classify(
            "what is the boiling point of water", sensitivity=SENSITIVITY_BALANCED
        )
        assert decision.hold is False
        assert decision.tier == RoutingTier.PUBLIC

    def test_qc_a3_a_declared_session_is_never_held(self):
        router, _ = _router(RoutingTier.EXPORT_CONTROLLED)
        for mode in ("local_only", "public"):
            assert router.classify("a question", session_mode=mode).hold is False


# ---- local-only never reaches a hosted placement -------------------------------------------------


class TestNoHostedPlacement:
    def test_lo_a4_a_controlled_request_to_a_hosted_provider_is_refused_before_sending(
        self, monkeypatch
    ):
        """Declared export_controlled but hosted (a cloud API host): refused at the last gate."""
        from axiom.llm.gateway import Gateway, LLMProvider

        monkeypatch.setenv("FAKE_KEY", "sk-test")
        hosted = LLMProvider(
            name="hosted-router",
            endpoint="https://api.portkey.ai/v1",
            model="m",
            api_key_env="FAKE_KEY",
            priority=1,
            use_for=["chat", "fallback"],
            routing_tier="export_controlled",
        )
        with patch.object(Gateway, "_load_config", lambda self: None):
            gw = Gateway()
        gw.providers = [hosted]
        messages = [{"role": "user", "content": "q"}]
        with (
            patch.object(
                Gateway, "_call_provider_with_tools", side_effect=AssertionError("sent")
            ) as sent,
            patch("axiom.infra.audit_log.AuditLog.get", return_value=MagicMock()),
        ):
            # Selection passes it over, so there is no provider for the turn.
            resp = gw.complete_with_tools(
                messages, routing_tier="export_controlled", principal="person"
            )
            assert resp.success is False
            assert resp.error == "EC_PROVIDER_NOT_CONFIGURED"
            # Pinned, it is selected, and the last gate refuses it.
            gw._provider_override = "hosted-router"
            resp = gw.complete_with_tools(
                messages, routing_tier="export_controlled", principal="person"
            )
            assert resp.success is False
            assert resp.error == "LOCAL_ONLY_HOSTED_PROVIDER"
        sent.assert_not_called()

    def test_lo_a4_the_hosted_router_host_is_a_cloud_placement(self):
        from axiom.llm.placement import placement_of

        provider = MagicMock(endpoint="https://api.portkey.ai/v1", placement="", requires_vpn=False)
        assert placement_of(provider).placement == "cloud"


# ---- the audit log records mode changes ----------------------------------------------------------


class TestModeAudit:
    def test_lo_a5_a_mode_change_is_a_signed_audit_record(self, tmp_path):
        from axiom.infra.audit_log import AuditLog

        log = AuditLog(log_dir=tmp_path, hmac_key="k" * 32)
        log.set_mode("ec")
        log._force_jsonl_backend()
        log.write_mode_change(
            session_id="s1",
            change="local_only_on",
            previous="auto",
            actor="person",
            source="command",
        )
        rows = log._backend.read_ordered("mode_events")
        assert rows[-1]["change"] == "local_only_on"
        assert rows[-1]["actor"] == "person"
        assert "hmac" in rows[-1]
        assert log.verify_chain(table="mode_events") == (True, None)


@pytest.fixture(autouse=True)
def _a_node_that_serves_controlled_requests_has_its_audit_key(monkeypatch):
    """A controlled request is refused on a node with no audit key (#2115); these tests are about something else."""
    monkeypatch.setenv("AXIOM_AUDIT_HMAC_KEY", "k" * 32)
