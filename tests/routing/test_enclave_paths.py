# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Anything under an enclave path is labelled export-controlled, however it is reached (ADR-304 §5).

- EP-1: ingest of a file under an enclave path stores it ``export_controlled`` and embeds it only at that tier;
  a file outside keeps the caller's labels.
- EP-2: a caller's rule cannot downgrade it, and a link from outside into an enclave counts.
- EP-3: a file indexed before its directory was registered is relabelled even when unchanged.
- EP-4: a file read by the chat tool or attached from under an enclave path is a labelled source.
- EP-5: a tainted session's transcript is indexed export-controlled.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from axiom.llm import enclave, local_only, provenance

EC = "export_controlled"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(local_only, "workspace_declared", lambda: False)
    monkeypatch.setattr(provenance, "_prove_public_setting", lambda: False)
    provenance.reset_for_tests()
    enclave.reset_for_tests()
    yield
    provenance.reset_for_tests()
    enclave.reset_for_tests()


def _register(tmp_path, monkeypatch, *roots: Path) -> None:
    cfg = tmp_path / "enclave.toml"
    cfg.write_text("".join(f'[[paths]]\npath = "{r}"\n' for r in roots))
    monkeypatch.setenv("AXIOM_ENCLAVE_CONFIG", str(cfg))
    enclave.reset_for_tests()


class _Store:
    def __init__(self, existing: dict | None = None):
        self.existing = existing
        self.upserts: list[dict] = []
        self.relabels: list[tuple] = []

    def get_document(self, path, corpus=None):
        return self.existing

    def upsert_chunks(self, chunks, embeddings, **kw):
        self.upserts.append(kw)

    def set_document_labels(self, path, corpus, *, access_tier, classification, labelled_by=None):
        self.relabels.append((path, corpus, access_tier, classification))
        return 1


def _ingest(path: Path, store: _Store, root: Path, **kw):
    from axiom.rag import ingest

    tiers: list[str] = []

    def embed(texts, *a, routing_tier="any", **k):
        tiers.append(routing_tier)
        return None

    with patch.object(ingest, "embed_texts", side_effect=embed):
        stats = ingest.ingest_file(path, store, repo_root=root, **kw)
    return stats, tiers


def _doc(root: Path, name: str = "a.md") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    p = root / name
    words = " ".join(f"word{i} item{i * 7} note{i * 13}" for i in range(80))
    p.write_text("# Heading\n\nThis section describes an ordinary topic in plain words. " + words + "\n")
    return p


class TestIngest:
    def test_ep_1a_a_file_under_an_enclave_path_is_labelled_and_embedded_at_that_tier(self, tmp_path, monkeypatch):
        root = tmp_path / "enclave"
        _register(tmp_path, monkeypatch, root)
        store = _Store()
        stats, tiers = _ingest(_doc(root), store, tmp_path)
        assert store.upserts[0]["access_tier"] == EC
        assert store.upserts[0]["classification"] == EC
        assert tiers == [EC]
        assert stats.files_enclave_labelled == 1

    def test_ep_1b_a_file_outside_keeps_the_callers_labels(self, tmp_path, monkeypatch):
        _register(tmp_path, monkeypatch, tmp_path / "enclave")
        store = _Store()
        _, tiers = _ingest(_doc(tmp_path / "open"), store, tmp_path)
        assert store.upserts[0].get("access_tier") is None
        assert tiers == ["any"]

    def test_ep_2a_a_callers_rule_cannot_downgrade_it(self, tmp_path, monkeypatch):
        from axiom.rag.ingest_router import Disposition, ProvenanceRule

        root = tmp_path / "enclave"
        _register(tmp_path, monkeypatch, root)
        store = _Store()
        rules = [ProvenanceRule("enclave/", Disposition.ALLOW, tier="rag-community")]
        _ingest(_doc(root), store, tmp_path, rules=rules)
        assert store.upserts[0]["access_tier"] == EC

    def test_ep_2b_a_link_from_outside_into_an_enclave_counts(self, tmp_path, monkeypatch):
        root = tmp_path / "enclave"
        target = _doc(root)
        outside = tmp_path / "open"
        outside.mkdir()
        link = outside / "a.md"
        link.symlink_to(target)
        _register(tmp_path, monkeypatch, root)
        store = _Store()
        _ingest(link, store, tmp_path)
        assert store.upserts[0]["access_tier"] == EC

    def test_ep_3a_an_unchanged_file_indexed_before_registration_is_relabelled(self, tmp_path, monkeypatch):
        from axiom.rag.ingest import _md5

        root = tmp_path / "enclave"
        doc = _doc(root)
        _register(tmp_path, monkeypatch, root)
        store = _Store(existing={"checksum": _md5(doc), "access_tier": "public"})
        stats, _ = _ingest(doc, store, tmp_path)
        assert stats.files_unchanged == 1
        assert store.relabels and store.relabels[0][2:] == (EC, EC)


class TestReads:
    def test_ep_4a_the_read_file_tool_notes_an_enclave_file(self, tmp_path, monkeypatch):
        from axiom import REPO_ROOT
        from axiom.extensions.builtins.chat.tools_ext import read_file

        _register(tmp_path, monkeypatch, REPO_ROOT / "docs" / "adrs")
        with provenance.turn("s1"):
            out = read_file.execute("read_file", {"path": "docs/adrs/adr-175-export-control-is-enforced-at-the-code-not-read-from-result-text.md"})
            assert "content" in out
            assert local_only.effective_tier("any") == EC
        assert provenance.taint_store().is_tainted("s1")

    def test_ep_4b_a_file_outside_is_not_noted(self, tmp_path, monkeypatch):
        from axiom import REPO_ROOT
        from axiom.extensions.builtins.chat.tools_ext import read_file

        _register(tmp_path, monkeypatch, REPO_ROOT / "docs" / "adrs")
        with provenance.turn("s1") as t:
            read_file.execute("read_file", {"path": "README.md"})
            assert t.sources == []

    def test_ep_4c_an_attachment_from_an_enclave_path_is_noted(self, tmp_path, monkeypatch):
        from axiom.extensions.builtins.chat.attachments import ImageAttachment

        root = tmp_path / "enclave"
        root.mkdir()
        img = root / "x.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\0" * 16)
        _register(tmp_path, monkeypatch, root)
        with provenance.turn("s1") as t:
            ImageAttachment.from_path(img)
            assert [(s.kind, s.label) for s in t.sources] == [("attachment", EC)]
            assert str(root) not in json.dumps([s.evidence() for s in t.sources])


class TestTranscripts:
    def _session_file(self, tmp_path: Path, sid: str) -> Path:
        p = tmp_path / f"{sid}.json"
        msgs = [{"role": r, "content": f"turn {i} with enough words in it"} for i, r in enumerate(["user", "assistant"] * 3)]
        p.write_text(json.dumps({"session_id": sid, "title": "t", "messages": msgs}))
        return p

    def _ingest_session(self, path: Path):
        from axiom.rag import personal

        store = _Store()
        tiers: list[str] = []

        def embed(texts, *a, routing_tier="any", **k):
            tiers.append(routing_tier)
            return None

        with patch.object(personal, "embed_texts", side_effect=embed):
            personal.ingest_session_file(path, store)
        return store, tiers

    def test_ep_5a_a_tainted_sessions_transcript_is_labelled(self, tmp_path):
        provenance.taint_store().taint("sess-1", [provenance.Source("chunk", "r", EC)])
        store, tiers = self._ingest_session(self._session_file(tmp_path, "sess-1"))
        assert store.upserts[0]["access_tier"] == EC
        assert tiers == [EC]

    def test_ep_5b_an_untainted_sessions_transcript_is_unchanged(self, tmp_path):
        store, tiers = self._ingest_session(self._session_file(tmp_path, "sess-2"))
        assert store.upserts[0].get("access_tier") is None
        assert tiers == ["any"]
