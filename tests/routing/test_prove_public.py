# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The cloud needs proof of public, and the classifier is a tripwire (ADR-304 rules 3 and 4).

- PP-1: a node is in the export-control tier when the node-local enclave config exists or
  ``routing.prove_public`` is on; otherwise nothing here engages.
- PP-2: on a tier node a call keeps its tier only when its turn carries the tripwire's PUBLIC verdict (or
  the person's send-anyway, or a system-composed request) and every noted source is positively public.
  No turn, no verdict, a non-public or unknown source: local.
- PP-3: off the tier, ADR-293's behaviour is unchanged.
- PP-4: the router on a tier node: the model's plain "no" is the verdict; "uncertain", a failure and the
  fallback stay local; ``permissive`` and a declared ``public`` session still ask the tripwire.
- PP-5: the gateway sends to the cloud only a proven call, and refuses rather than sends when no local
  route exists.
- PP-6: the verdict belongs to one turn, and every decision on a tier node leaves evidence.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from axiom.llm import enclave, local_only, provenance
from axiom.llm.router import (
    SENSITIVITY_BALANCED,
    SENSITIVITY_PERMISSIVE,
    ClassifierFailure,
    OllamaClassifier,
    QueryRouter,
    RoutingTier,
)

EC = "export_controlled"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AXIOM_ENCLAVE_CONFIG", raising=False)
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setattr(provenance, "_prove_public_setting", lambda: False)
    monkeypatch.setattr("axiom.llm.tier_policy.has_local_route", lambda: True)
    local_only.clear_process()
    provenance.reset_for_tests()
    enclave.reset_for_tests()
    yield
    local_only.clear_process()
    provenance.reset_for_tests()
    enclave.reset_for_tests()


@pytest.fixture
def tier(tmp_path, monkeypatch):
    """A node in the export-control tier: an enclave config listing one (fake) enclave path."""
    cfg = tmp_path / "enclave.toml"
    cfg.write_text(f'[[paths]]\npath = "{tmp_path / "enclave"}"\n')
    monkeypatch.setenv("AXIOM_ENCLAVE_CONFIG", str(cfg))
    enclave.reset_for_tests()
    return cfg


def _router(answer) -> tuple[QueryRouter, MagicMock]:
    ollama = MagicMock(spec=OllamaClassifier)
    ollama.classify.return_value = answer
    return QueryRouter(ollama=ollama), ollama


def _chunk(tier: str):
    from axiom.rag.retriever import RetrievedChunk

    return RetrievedChunk(
        citation_key="C1", rank=1, source_path="docs/a.md", source_title="a", chunk_text="t",
        chunk_index=0, corpus="rag-org", similarity=0.9, rrf_score=0.1, access_tier=tier,
    )


# ---- PP-1 ---------------------------------------------------------------------------------------------


class TestTier:
    def test_pp_1a_no_config_and_no_setting_is_not_the_tier(self):
        assert provenance.prove_public_tier() is False

    def test_pp_1b_an_enclave_config_declares_the_tier(self, tier):
        assert provenance.prove_public_tier() is True

    def test_pp_1c_the_setting_declares_the_tier(self, monkeypatch):
        monkeypatch.setattr(provenance, "_prove_public_setting", lambda: True)
        assert provenance.prove_public_tier() is True


# ---- PP-2 ---------------------------------------------------------------------------------------------


class TestProof:
    def test_pp_2a_no_turn_is_not_proven(self, tier):
        assert local_only.effective_tier("any") == EC
        assert provenance.decide("any").rule == "unproven"

    def test_pp_2b_a_turn_with_no_verdict_is_not_proven(self, tier):
        with provenance.turn("s1"):
            assert local_only.effective_tier("public") == EC

    def test_pp_2c_a_tripwire_public_verdict_with_public_sources_proves_it(self, tier):
        with provenance.turn("s1"):
            provenance.note_verdict("tripwire")
            provenance.note_chunk(_chunk("public"))
            assert local_only.effective_tier("public") == "public"
            assert provenance.decide("public").rule == "public"

    @pytest.mark.parametrize("label", ["institutional", "course", "unknown"])
    def test_pp_2d_a_source_that_is_not_positively_public_keeps_it_local(self, tier, label):
        with provenance.turn("s1"):
            provenance.note_verdict("tripwire")
            provenance.note("tool", "ref", label)
            decision = provenance.decide("public")
        assert decision.tier == EC and decision.rule == "unproven"
        assert [s.label for s in decision.sources] == [label]

    @pytest.mark.parametrize("kind", ["send_anyway", "system"])
    def test_pp_2e_send_anyway_and_a_system_request_meet_the_tripwire_part(self, tier, kind):
        with provenance.turn("s1"):
            provenance.note_verdict(kind)
            assert local_only.effective_tier("public") == "public"

    def test_pp_2f_a_verdict_never_outweighs_a_label(self, tier):
        with provenance.turn("s1"):
            provenance.note_verdict("tripwire")
            provenance.note_chunk(_chunk(EC))
            assert local_only.effective_tier("public") == EC
            assert provenance.decide("public").rule == "label"

    def test_pp_2g_an_unknown_verdict_kind_is_refused(self):
        with pytest.raises(ValueError):
            provenance.note_verdict("looks fine")


# ---- PP-3 ---------------------------------------------------------------------------------------------


class TestOffTier:
    def test_pp_3a_off_the_tier_an_unproven_call_keeps_its_tier(self):
        assert local_only.effective_tier("any") == "any"
        with provenance.turn("s1"):
            provenance.note("tool", "ref", "institutional")
            assert local_only.effective_tier("public") == "public"

    def test_pp_3b_off_the_tier_permissive_and_public_still_skip_the_classifier(self):
        router, ollama = _router(RoutingTier.PUBLIC)
        assert router.classify("q", session_mode="public").tier == RoutingTier.PUBLIC
        assert router.classify("q", sensitivity=SENSITIVITY_PERMISSIVE).tier == RoutingTier.PUBLIC
        ollama.classify.assert_not_called()


# ---- PP-4 ---------------------------------------------------------------------------------------------


class TestRouterOnTier:
    def test_pp_4a_the_models_no_is_the_verdict(self, tier):
        router, _ = _router(RoutingTier.PUBLIC)
        with provenance.turn("s1") as t:
            decision = router.classify("an ordinary question", sensitivity=SENSITIVITY_BALANCED)
            assert decision.tier == RoutingTier.PUBLIC
            assert t.verdict == "tripwire"
            assert local_only.effective_tier("public") == "public"

    def test_pp_4b_uncertain_stays_local(self, tier):
        router, _ = _router("uncertain")
        with provenance.turn("s1") as t:
            decision = router.classify("q", sensitivity=SENSITIVITY_BALANCED)
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert t.verdict is None

    def test_pp_4c_a_failed_tripwire_stays_local(self, tier):
        failure = ClassifierFailure(reason="timeout", detail="", endpoint="")
        router, _ = _router(failure)
        with provenance.turn("s1"):
            assert router.classify("q", sensitivity=SENSITIVITY_BALANCED).tier == RoutingTier.EXPORT_CONTROLLED

    def test_pp_4d_permissive_still_asks_the_tripwire(self, tier):
        router, ollama = _router("uncertain")
        with provenance.turn("s1"):
            decision = router.classify("q", sensitivity=SENSITIVITY_PERMISSIVE)
        ollama.classify.assert_called_once()
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED

    def test_pp_4e_a_declared_public_session_still_asks_the_tripwire(self, tier):
        router, ollama = _router(RoutingTier.PUBLIC)
        with provenance.turn("s1") as t:
            decision = router.classify("q", session_mode="public")
        ollama.classify.assert_called_once()
        assert decision.tier == RoutingTier.PUBLIC and t.verdict == "tripwire"

    def test_pp_4f_a_keyword_still_holds(self, tier, monkeypatch):
        router, _ = _router(RoutingTier.PUBLIC)
        monkeypatch.setattr(router, "_keyword_check", lambda text: ["a-term"])
        with provenance.turn("s1") as t:
            decision = router.classify("q")
        assert decision.hold is True and t.verdict is None


# ---- PP-5 ---------------------------------------------------------------------------------------------


def _gateway(monkeypatch, *, with_local: bool = True):
    from axiom.llm.gateway import Gateway, LLMProvider

    monkeypatch.setenv("FAKE_KEY", "sk-test")
    cloud = LLMProvider(
        name="cloud", endpoint="https://api.openai.com/v1", model="m", api_key_env="FAKE_KEY",
        priority=1, use_for=["chat", "extraction", "fallback"], routing_tier="public",
    )
    local = LLMProvider(
        name="local", endpoint="http://localhost:11434/v1", model="m", api_key_env="",
        priority=50, use_for=["chat", "extraction", "fallback"], routing_tier=EC,
    )
    with patch.object(Gateway, "_load_config", lambda self: None):
        gw = Gateway()
    gw.providers = [cloud, local] if with_local else [cloud]
    return gw


class TestGateway:
    def test_pp_5a_only_a_proven_call_reaches_the_cloud(self, tier, monkeypatch):
        from axiom.llm.gateway import GatewayResponse

        gw = _gateway(monkeypatch)
        seen: list[str] = []

        def call(p, *a, **k):
            seen.append(p.name)
            return GatewayResponse(text="ok", provider=p.name, success=True)

        with patch.object(type(gw), "_call_provider", side_effect=call):
            gw.complete("a background summary")  # no turn: not proven
            with provenance.turn("s1"):
                gw.complete("unread")  # no verdict
                provenance.note_verdict("tripwire")
                gw.complete("read and public")
        assert seen == ["local", "local", "cloud"]

    def test_pp_5b_with_no_local_route_an_unproven_call_is_refused(self, tier, monkeypatch):
        gw = _gateway(monkeypatch, with_local=False)
        with patch.object(type(gw), "_call_provider", side_effect=AssertionError("sent")) as sent:
            resp = gw.complete("unread")
        assert resp.success is False
        sent.assert_not_called()


# ---- PP-6 ---------------------------------------------------------------------------------------------


class TestVerdictAndEvidence:
    def test_pp_6a_a_new_turn_starts_with_no_verdict(self, tier):
        with provenance.turn("s1"):
            provenance.note_verdict("tripwire")
        with provenance.turn("s1") as t:
            assert t.verdict is None
            assert local_only.effective_tier("public") == EC

    def test_pp_6b_on_the_tier_a_proven_call_is_recorded_too(self, tier, monkeypatch):
        audit = MagicMock()
        monkeypatch.setattr("axiom.infra.audit_log.AuditLog.get", lambda: audit)
        with provenance.turn("s1"):
            provenance.note_verdict("tripwire")
            local_only.effective_tier("public")
        assert audit.write_provenance.call_args.kwargs["rule"] == "public"

    def test_pp_6c_off_the_tier_an_untouched_call_writes_nothing(self, monkeypatch):
        audit = MagicMock()
        monkeypatch.setattr("axiom.infra.audit_log.AuditLog.get", lambda: audit)
        local_only.effective_tier("any")
        audit.write_provenance.assert_not_called()
