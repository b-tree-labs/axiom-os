# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Labels are automatic: public unless a rule or a person tags export control (ADR-20261202-2240 D1-D3, D6).

- LB-1: a source no rule matches is public, labelled by ``rule:default-public``.
- LB-2: the built-in rules: enclave path, local-only workspace (at ingest only), library hold or label,
  data tier; each names itself.
- LB-3: node-local rules match connector, corpus, repository or path, and only tighten; a rule that names
  public or an unknown tier damages the config, which makes the node an enclave.
- LB-4: a stored label keeps its value and labeller; a rule tighter than it wins; strictest wins.
- LB-5: ingest records the labeller on the document; a default never overwrites a declaration; an
  unchanged file already labelled is not written again.
- LB-6: at use, a chunk's source names its labeller, and the audit evidence carries it.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from axiom.llm import enclave, labeller, local_only, provenance

EC = "export_controlled"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.delenv("AXIOM_ENCLAVE_CONFIG", raising=False)
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    monkeypatch.setattr(provenance, "_prove_public_setting", lambda: False)
    local_only.clear_process()
    provenance.reset_for_tests()
    enclave.reset_for_tests()
    yield
    local_only.clear_process()
    provenance.reset_for_tests()
    enclave.reset_for_tests()


def _config(tmp_path, monkeypatch, text: str) -> None:
    cfg = tmp_path / "enclave.toml"
    cfg.write_text(text)
    monkeypatch.setenv("AXIOM_ENCLAVE_CONFIG", str(cfg))
    enclave.reset_for_tests()


P = labeller.Provenance


class TestRules:
    def test_lb_1_the_default_is_public_and_says_so(self):
        label = labeller.label(P(corpus="rag-org", path="docs/a.md"))
        assert (label.tier, label.by) == ("public", "rule:default-public")
        assert label.at

    def test_lb_2a_an_enclave_path(self, tmp_path, monkeypatch):
        root = tmp_path / "e"
        root.mkdir()
        _config(tmp_path, monkeypatch, f'[[paths]]\npath = "{root}"\n')
        label = labeller.label(P(path=str(root / "x.md")))
        assert (label.tier, label.by) == (EC, "rule:enclave-path")

    def test_lb_2b_a_local_only_workspace_labels_at_ingest_not_at_use(self, monkeypatch):
        monkeypatch.setattr(local_only, "workspace_declared", lambda: True)
        assert labeller.label(P(corpus="c")).by == "rule:ec-workspace"
        assert labeller.label(P(corpus="c"), at_use=True).tier == "public"

    @pytest.mark.parametrize("lib", [{"ec": {"verdict": "held"}}, {"ec_label": {"value": "controlled"}}])
    def test_lb_2c_a_library_hold_or_label(self, lib):
        label = labeller.label(P(library=lib))
        assert (label.tier, label.by) == (EC, "rule:library-ec-hold")

    def test_lb_2d_a_data_tier(self):
        assert labeller.label(P(data_tier="controlled")).by == "rule:data-tier"
        assert labeller.label(P(data_tier="public")).tier == "public"


class TestNodeRules:
    def test_lb_3a_node_rules_match_each_key(self, tmp_path, monkeypatch):
        _config(tmp_path, monkeypatch, (
            '[[label]]\nid = "c1"\ncorpus = "rag-secret"\ntier = "export_controlled"\n'
            '[[label]]\nid = "p1"\npath = "vendor/**"\ntier = "export_controlled"\n'
            '[[label]]\nid = "r1"\nrepo = "code-x"\ntier = "export_controlled"\n'
            '[[label]]\nid = "k1"\nconnector = "share-a"\ntier = "institutional"\n'
        ))
        assert labeller.label(P(corpus="rag-secret")).by == "rule:node-rule:c1"
        assert labeller.label(P(path="vendor/lib/a.md")).by == "rule:node-rule:p1"
        assert labeller.label(P(repo="code-x")).by == "rule:node-rule:r1"
        assert labeller.label(P(connector="share-a")).tier == "institutional"
        assert labeller.label(P(corpus="rag-org")).tier == "public"

    @pytest.mark.parametrize("tier", ["public", "made-up"])
    def test_lb_3b_a_rule_that_cannot_tighten_damages_the_config(self, tmp_path, monkeypatch, tier):
        _config(tmp_path, monkeypatch, f'[[label]]\nid = "x"\ncorpus = "c"\ntier = "{tier}"\n')
        assert enclave.load().damaged is True
        assert enclave.node_declared() is True


class TestStored:
    def test_lb_4a_a_stored_label_keeps_its_labeller(self):
        label = labeller.label(P(stored_tier=EC, stored_by="person:@rev:site"))
        assert (label.tier, label.by) == (EC, "person:@rev:site")
        assert labeller.label(P(stored_tier="institutional")).by == "unrecorded"

    def test_lb_4b_a_rule_tighter_than_the_stored_label_wins(self, tmp_path, monkeypatch):
        root = tmp_path / "e"
        root.mkdir()
        _config(tmp_path, monkeypatch, f'[[paths]]\npath = "{root}"\n')
        label = labeller.label(P(path=str(root / "a"), stored_tier="public", stored_by="person:@a"))
        assert (label.tier, label.by) == (EC, "rule:enclave-path")

    def test_lb_4c_a_stored_public_declaration_stays_public_with_its_labeller(self):
        label = labeller.label(P(stored_tier="public", stored_by="person:@a"))
        assert (label.tier, label.by) == ("public", "person:@a")


# ---- ingest ---------------------------------------------------------------------------------------------


def _store(tmp_path):
    from axiom.rag.sqlite_store import SQLiteRAGStore

    s = SQLiteRAGStore(f"sqlite:///{tmp_path}/rag.db")
    s.connect()
    return s


def _doc(root: Path, name: str = "a.md", salt: str = "") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    p = root / name
    words = " ".join(f"word{i}{salt} item{i * 7} note{i * 13}" for i in range(80))
    p.write_text("# Heading\n\nThis section describes an ordinary topic in plain words. " + words + "\n")
    return p


def _ingest(path: Path, store, root: Path):
    from axiom.rag import ingest

    with patch.object(ingest, "embed_texts", lambda *a, **k: None):
        return ingest.ingest_file(path, store, repo_root=root)


class TestIngest:
    def test_lb_5a_ingest_records_the_default_labeller(self, tmp_path):
        store = _store(tmp_path)
        _ingest(_doc(tmp_path / "open"), store, tmp_path)
        row = store.document_labeller("open/a.md", "rag-internal")
        assert row["access_tier"] == "public" and row["labelled_by"] == "rule:default-public"
        assert row["labelled_at"]

    def test_lb_5b_an_enclave_file_records_its_rule(self, tmp_path, monkeypatch):
        root = tmp_path / "e"
        _config(tmp_path, monkeypatch, f'[[paths]]\npath = "{root}"\n')
        store = _store(tmp_path)
        _ingest(_doc(root), store, tmp_path)
        row = store.document_labeller("e/a.md", "rag-internal")
        assert (row["access_tier"], row["labelled_by"]) == (EC, "rule:enclave-path")

    def test_lb_5c_a_default_never_overwrites_a_declaration(self, tmp_path):
        store = _store(tmp_path)
        doc = _doc(tmp_path / "open")
        _ingest(doc, store, tmp_path)
        store.set_document_labels("open/a.md", "rag-internal", access_tier=EC, classification=EC,
                                  labelled_by="person:@rev:site")
        _doc(tmp_path / "open", salt="v2")  # changed content: re-indexed
        _ingest(doc, store, tmp_path)
        row = store.document_labeller("open/a.md", "rag-internal")
        assert (row["access_tier"], row["labelled_by"]) == (EC, "person:@rev:site")

    def test_lb_5d_an_unchanged_labelled_file_is_not_relabelled(self, tmp_path, monkeypatch):
        root = tmp_path / "e"
        _config(tmp_path, monkeypatch, f'[[paths]]\npath = "{root}"\n')
        store = _store(tmp_path)
        doc = _doc(root)
        _ingest(doc, store, tmp_path)
        with patch.object(type(store), "set_document_labels", side_effect=AssertionError("rewritten")):
            stats = _ingest(doc, store, tmp_path)
        assert stats.files_unchanged == 1


# ---- at use ---------------------------------------------------------------------------------------------


def _chunk(tier: str = "public", path: str = "docs/a.md", corpus: str = "rag-org"):
    from axiom.rag.retriever import RetrievedChunk

    return RetrievedChunk(
        citation_key="C1", rank=1, source_path=path, source_title=path, chunk_text="t", chunk_index=0,
        corpus=corpus, similarity=0.9, rrf_score=0.1, access_tier=tier,
    )


class TestAtUse:
    def test_lb_6a_a_public_chunk_names_the_default(self):
        with provenance.turn("s1") as t:
            provenance.note_chunk(_chunk())
        assert (t.sources[0].label, t.sources[0].by) == ("public", "rule:default-public")

    def test_lb_6b_a_stored_ec_chunk_names_the_store(self):
        with provenance.turn("s1") as t:
            provenance.note_chunk(_chunk(EC))
        assert (t.sources[0].label, t.sources[0].by) == (EC, "stored")

    def test_lb_6c_a_node_rule_applies_at_use(self, tmp_path, monkeypatch):
        _config(tmp_path, monkeypatch, '[[label]]\nid = "c1"\ncorpus = "rag-secret"\ntier = "export_controlled"\n')
        with provenance.turn("s1") as t:
            provenance.note_chunk(_chunk(corpus="rag-secret"))
            assert local_only.effective_tier("any") == EC
        assert t.sources[0].by == "rule:node-rule:c1"

    def test_lb_6d_the_audit_evidence_names_the_rule(self, tmp_path, monkeypatch):
        _config(tmp_path, monkeypatch, '[[label]]\nid = "c1"\ncorpus = "rag-secret"\ntier = "export_controlled"\n')
        audit = MagicMock()
        monkeypatch.setattr("axiom.infra.audit_log.AuditLog.get", lambda: audit)
        with provenance.turn("s1"):
            provenance.note_chunk(_chunk(corpus="rag-secret"))
            local_only.effective_tier("any")
        assert audit.write_provenance.call_args.kwargs["sources"][0]["by"] == "rule:node-rule:c1"
