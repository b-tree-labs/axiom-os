# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Provenance decides the route: a declared enclave, then labels and session taint (ADR-304 rules 1 and 2).

- PV-1: a node the node-local enclave config declares an enclave routes every call local, with no
  classifier call; a config that exists but cannot be read counts as declared; no file declares nothing.
- PV-2: a call whose context carries an export-control-labelled source routes local, at the gateway,
  even when the source joined the turn after the router ran; a public source does not.
- PV-3: the session is tainted for the rest of its life: a later turn of the same session routes local,
  the taint survives a restart, another session is untouched, and a damaged taint file loosens nothing.
- PV-4: the router reads a tainted session or an enclave node as controlled, before a declared
  ``public`` session and before the classifier.
- PV-5: clearing taint is a recorded act by the reviewer: never the session's own person, never
  someone without the role, never without a reason, never when it cannot be sealed.
- PV-6: evidence names the rule and the sources by kind and reference, never by content or path.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from axiom.llm import enclave, local_only, provenance
from axiom.llm.router import OllamaClassifier, QueryRouter, RoutingTier

EC = "export_controlled"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AXIOM_ENCLAVE_CONFIG", raising=False)
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    local_only.clear_process()
    provenance.reset_for_tests()
    enclave.reset_for_tests()
    yield
    local_only.clear_process()
    provenance.reset_for_tests()
    enclave.reset_for_tests()


def _router() -> tuple[QueryRouter, MagicMock]:
    ollama = MagicMock(spec=OllamaClassifier)
    ollama.classify.return_value = RoutingTier.PUBLIC
    return QueryRouter(ollama=ollama), ollama


def _chunk(tier: str = EC, classification: str = "unclassified", path: str = "docs/a.md"):
    from axiom.rag.retriever import RetrievedChunk

    return RetrievedChunk(
        citation_key="C1", rank=1, source_path=path, source_title=path, chunk_text="the passage",
        chunk_index=0, corpus="rag-org", similarity=0.9, rrf_score=0.1, access_tier=tier,
        classification=classification,
    )


def _write_config(tmp_path, monkeypatch, text: str):
    cfg = tmp_path / "enclave.toml"
    cfg.write_text(text)
    monkeypatch.setenv("AXIOM_ENCLAVE_CONFIG", str(cfg))
    enclave.reset_for_tests()
    return cfg


# ---- PV-1: a declared enclave node ----------------------------------------------------------------


class TestDeclaredEnclave:
    def test_pv_1a_an_enclave_node_routes_every_call_local(self, tmp_path, monkeypatch):
        _write_config(tmp_path, monkeypatch, "[node]\nenclave = true\n")
        assert local_only.effective_tier("any") == EC
        assert local_only.effective_tier("public") == EC

    def test_pv_1b_the_router_asks_no_classifier_on_an_enclave_node(self, tmp_path, monkeypatch):
        _write_config(tmp_path, monkeypatch, "[node]\nenclave = true\n")
        router, ollama = _router()
        decision = router.classify("q", session_mode="public")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.classifier == "provenance"
        assert decision.hold is False
        ollama.classify.assert_not_called()

    def test_pv_1c_a_damaged_config_declares_the_node(self, tmp_path, monkeypatch):
        _write_config(tmp_path, monkeypatch, "[node\nenclave = ")
        assert enclave.load().damaged is True
        assert enclave.node_declared() is True
        assert local_only.effective_tier("any") == EC

    def test_pv_1d_no_config_declares_nothing(self):
        assert enclave.load().present is False
        assert enclave.node_declared() is False
        assert local_only.effective_tier("any") == "any"

    def test_pv_1e_an_enclave_path_list_alone_does_not_make_the_node_an_enclave(
        self, tmp_path, monkeypatch
    ):
        _write_config(tmp_path, monkeypatch, f'[[paths]]\npath = "{tmp_path / "e"}"\n')
        assert enclave.load().present is True
        assert enclave.node_declared() is False


# ---- PV-2: a labelled source routes the call local -------------------------------------------------


class TestLabelledSource:
    def test_pv_2a_an_ec_chunk_routes_the_call_local(self):
        with provenance.turn("s1"):
            assert local_only.effective_tier("any") == "any"
            provenance.note_chunk(_chunk(EC))
            assert local_only.effective_tier("any") == EC
            assert local_only.effective_tier("public") == EC

    @pytest.mark.parametrize("classification", ["export_controlled", "export-controlled", "ec", "controlled"])
    def test_pv_2b_an_ec_classification_label_counts(self, classification):
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk("public", classification))
            assert local_only.effective_tier("any") == EC

    def test_pv_2c_a_public_chunk_changes_nothing(self):
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk("public"))
            assert local_only.effective_tier("any") == "any"
        assert provenance.taint_store().is_tainted("s1") is False

    def test_pv_2d_a_non_ec_label_does_not_taint(self):
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk("institutional"))
        assert provenance.taint_store().is_tainted("s1") is False

    def test_pv_2e_the_context_block_notes_every_chunk_it_renders(self):
        from axiom.rag.context_block import build_rag_context_block

        with provenance.turn("s1") as t:
            build_rag_context_block([_chunk(EC)])
            assert [s.label for s in t.sources] == [EC]
            assert local_only.effective_tier("any") == EC

    def test_pv_2f_the_gateway_sends_a_labelled_call_to_the_local_provider(self, monkeypatch):
        from axiom.llm.gateway import GatewayResponse

        gw = _gateway(monkeypatch)
        seen: list[str] = []

        def call(p, *a, **k):
            seen.append(p.name)
            return GatewayResponse(text="ok", provider=p.name, success=True)

        with patch.object(type(gw), "_call_provider", side_effect=call):
            with provenance.turn("s1"):
                gw.complete("summarise this")
                provenance.note_chunk(_chunk(EC))
                gw.complete("summarise this")
        assert seen == ["cloud", "local"]

    def test_pv_2g_with_no_local_route_a_labelled_call_is_refused_not_sent(self, monkeypatch):
        gw = _gateway(monkeypatch, with_local=False)
        with patch.object(type(gw), "_call_provider", side_effect=AssertionError("sent")) as sent:
            with provenance.turn("s1"):
                provenance.note_chunk(_chunk(EC))
                resp = gw.complete("summarise this")
        assert resp.success is False
        sent.assert_not_called()

    def test_pv_2h_an_unknown_kind_is_refused(self):
        with pytest.raises(ValueError):
            provenance.note("rumour", "x", EC)


# ---- PV-3: taint lasts the session's life ---------------------------------------------------------


class TestSessionTaint:
    def test_pv_3a_a_later_turn_of_a_tainted_session_routes_local(self):
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk(EC))
        with provenance.turn("s1"):
            assert local_only.effective_tier("any") == EC
        with provenance.turn("s2"):
            assert local_only.effective_tier("any") == "any"

    def test_pv_3b_taint_survives_a_restart(self):
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk(EC))
        provenance.reset_for_tests()  # a new process: nothing cached
        assert provenance.taint_store().is_tainted("s1") is True

    def test_pv_3c_a_damaged_taint_file_reads_every_session_tainted(self):
        store = provenance.taint_store()
        store.path.parent.mkdir(parents=True, exist_ok=True)
        store.path.write_text('{"session": "s9", "action": "taint"}\n{not json\n')
        provenance.reset_for_tests()
        assert provenance.taint_store().is_tainted("anyone") is True

    def test_pv_3d_a_note_outside_any_turn_still_routes_that_context_local(self):
        provenance.note_chunk(_chunk(EC))
        assert local_only.effective_tier("any") == EC

    def test_pv_3e_a_turn_ends_and_its_sources_go_with_it(self):
        with provenance.turn(""):
            provenance.note_chunk(_chunk(EC))
        assert local_only.effective_tier("any") == "any"


# ---- PV-4: the router -------------------------------------------------------------------------------


class TestRouter:
    def test_pv_4a_a_tainted_session_routes_local_before_a_public_declaration(self):
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk(EC))
        router, ollama = _router()
        with provenance.turn("s1"):
            decision = router.classify("an ordinary question", session_mode="public")
        assert decision.tier == RoutingTier.EXPORT_CONTROLLED
        assert decision.classifier == "provenance"
        assert "taint" in decision.reason
        ollama.classify.assert_not_called()

    def test_pv_4b_an_untainted_session_is_classified_as_before(self):
        router, ollama = _router()
        with provenance.turn("s1"):
            decision = router.classify("an ordinary question")
        assert decision.tier == RoutingTier.PUBLIC
        ollama.classify.assert_called_once()


# ---- PV-5: clearing taint -----------------------------------------------------------------------------


def _tainted(session: str = "s1") -> provenance.TaintStore:
    with provenance.turn(session):
        provenance.note_chunk(_chunk(EC))
    return provenance.taint_store()


class _Sealer:
    def __init__(self, ok: bool = True):
        self.ok = ok
        self.records: list[dict] = []

    def __call__(self, record: dict) -> None:
        if not self.ok:
            raise RuntimeError("no signing key on this node")
        self.records.append(record)


class TestClearing:
    def test_pv_5a_the_reviewer_clears_with_a_reason_and_it_is_sealed(self):
        store = _tainted()
        sealer = _Sealer()
        out = store.clear(
            "s1", principal="@rev:site", reason="released by review 12", owner="@person:site",
            site="site", authorizer=lambda p, s: p == "@rev:site", sealer=sealer,
        )
        assert out["cleared"] is True
        assert store.is_tainted("s1") is False
        assert sealer.records and sealer.records[0]["change"] == "clear"
        assert sealer.records[0]["actor"] == "@rev:site"

    def test_pv_5b_the_sessions_own_person_cannot_clear_it(self):
        store = _tainted()
        with pytest.raises(provenance.ClearRefused):
            store.clear("s1", principal="@person:site", reason="mine", owner="@person:site",
                        site="site", authorizer=lambda p, s: True, sealer=_Sealer())
        assert store.is_tainted("s1") is True

    def test_pv_5c_someone_without_the_role_cannot_clear_it(self):
        store = _tainted()
        with pytest.raises(provenance.ClearRefused):
            store.clear("s1", principal="@other:site", reason="r", owner="@person:site",
                        site="site", authorizer=lambda p, s: False, sealer=_Sealer())
        assert store.is_tainted("s1") is True

    def test_pv_5d_a_reason_is_required(self):
        store = _tainted()
        with pytest.raises(provenance.ClearRefused):
            store.clear("s1", principal="@rev:site", reason="  ", owner="@person:site",
                        site="site", authorizer=lambda p, s: True, sealer=_Sealer())

    def test_pv_5e_a_clearance_that_cannot_be_sealed_is_refused(self):
        store = _tainted()
        with pytest.raises(provenance.ClearRefused):
            store.clear("s1", principal="@rev:site", reason="r", owner="@person:site",
                        site="site", authorizer=lambda p, s: True, sealer=_Sealer(ok=False))
        assert store.is_tainted("s1") is True

    def test_pv_5f_a_clearance_survives_a_restart_and_a_later_label_taints_again(self):
        store = _tainted()
        store.clear("s1", principal="@rev:site", reason="r", owner="@person:site", site="site",
                    authorizer=lambda p, s: True, sealer=_Sealer())
        provenance.reset_for_tests()
        assert provenance.taint_store().is_tainted("s1") is False
        _tainted("s1")
        assert provenance.taint_store().is_tainted("s1") is True

    def test_pv_5g_a_clearance_never_lifts_an_enclave_declaration(self, tmp_path, monkeypatch):
        store = _tainted()
        store.clear("s1", principal="@rev:site", reason="r", owner="@person:site", site="site",
                    authorizer=lambda p, s: True, sealer=_Sealer())
        _write_config(tmp_path, monkeypatch, "[node]\nenclave = true\n")
        with provenance.turn("s1"):
            assert local_only.effective_tier("any") == EC


# ---- PV-6: evidence ------------------------------------------------------------------------------------


class TestEvidence:
    def test_pv_6a_the_decision_names_the_rule_and_sources_by_reference(self):
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk(EC, path="secret/dir/file.md"))
            decision = provenance.decide("any")
        assert decision.rule == "label"
        assert decision.tier == EC
        evidence = json.dumps([s.evidence() for s in decision.sources])
        assert "secret" not in evidence and "the passage" not in evidence
        assert decision.sources[0].kind == "chunk"
        assert decision.sources[0].ref.startswith("sha256:")

    def test_pv_6b_each_tightened_call_writes_one_audit_record(self, monkeypatch):
        audit = MagicMock()
        monkeypatch.setattr("axiom.infra.audit_log.AuditLog.get", lambda: audit)
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk(EC))
            local_only.effective_tier("any")
        kwargs = audit.write_provenance.call_args.kwargs
        assert kwargs["rule"] == "label"
        assert kwargs["tier_assigned"] == EC
        assert kwargs["sources"][0]["kind"] == "chunk"
        assert audit.write_taint.call_args.kwargs["change"] == "taint"

    def test_pv_6c_a_preview_writes_nothing(self, monkeypatch):
        audit = MagicMock()
        monkeypatch.setattr("axiom.infra.audit_log.AuditLog.get", lambda: audit)
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk(EC))
            audit.reset_mock()
            assert local_only.effective_tier("any", record=False) == EC
        audit.write_provenance.assert_not_called()

    def test_pv_6d_the_audit_log_chains_provenance_and_taint_records(self, tmp_path):
        from axiom.infra.audit_log import AuditLog

        log = AuditLog(log_dir=tmp_path / "audit", hmac_key="k" * 32)
        log.set_mode("ec")
        log._force_jsonl_backend()
        log.write_provenance(rule="label", tier_requested="any", tier_assigned=EC, session_id="s1",
                             sources=[{"kind": "chunk", "ref": "sha256:ab", "label": EC}])
        log.write_taint(session_id="s1", change="taint", actor=None, reason="",
                        sources=[{"kind": "chunk", "ref": "sha256:ab", "label": EC}])
        rows = [json.loads(x) for x in (tmp_path / "audit" / "provenance_events.jsonl").read_text().splitlines()]
        assert [r["kind"] for r in rows] == ["decision", "taint"]
        assert all(r.get("hmac") for r in rows)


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


# ---- PV-7: the repository holds the schema and a fake example only ---------------------------------------


class TestExample:
    def test_pv_7a_the_example_parses_and_names_only_fake_paths(self, monkeypatch):
        from pathlib import Path

        example = Path(enclave.__file__).with_name("enclave.example.toml")
        monkeypatch.setenv("AXIOM_ENCLAVE_CONFIG", str(example))
        enclave.reset_for_tests()
        cfg = enclave.load()
        assert cfg.present and not cfg.damaged and not cfg.node_enclave
        assert cfg.paths and all("example-enclave" in str(p) for p in cfg.paths)

    def test_pv_7b_no_real_enclave_config_is_committed(self):
        import subprocess
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        tracked = subprocess.run(
            ["git", "ls-files", "*enclave.toml"], cwd=root, capture_output=True, text=True, check=False
        ).stdout.split()
        assert tracked == []
