# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""P8 — the real `axiom_rag__retrieve` primitive filters by the caller's access.

A broad MCP surface must not leak restricted chunks. It reads each hit's own
labels (no per-path lookup), against the verified caller's clearance through the
one seam every surface uses, and a hit with no labels, or a tier nobody
declared, is denied rather than read as public.
"""
from __future__ import annotations

import asyncio

from axiom.extensions.builtins.mcp import platform_primitives as pp
from axiom.rag.store import SearchResult


class _FakeStore:
    does_own_hybrid = False

    def search(self, query_embedding=None, query_text="", corpora=None, limit=5, **kw):
        return [
            SearchResult("pub.md", "Public", "public text", 0, 0.9, 0.9, "community"),
            SearchResult("sec.md", "Secret", "restricted text", 0, 0.8, 0.8, "rag-org",
                         access_tier="institutional"),
        ]


class _Bare:
    source_path = "bare.md"
    source_title = "t"
    chunk_text = "body"
    chunk_index = 0
    corpus = "rag-org"
    similarity = 0.9


def _run(args):
    return asyncio.run(pp._rag_retrieve(args))


def test_restricted_chunk_is_filtered_out(monkeypatch):
    monkeypatch.setattr(pp, "_resolve_rag_store", lambda: _FakeStore())
    monkeypatch.setattr(pp, "_embed_query", lambda *_a, **_k: None)  # text-only
    r = _run({"query": "anything", "k": 5})
    assert r["ok"] and r["access_scope"] == "public"
    paths = {x["source_path"] for x in r["results"]}
    assert "pub.md" in paths
    assert "sec.md" not in paths, "restricted chunk leaked through the MCP retrieve"


def test_no_store_is_fail_soft(monkeypatch):
    monkeypatch.setattr(pp, "_resolve_rag_store", lambda: None)
    r = _run({"query": "x"})
    assert r["ok"] is False and "No RAG store configured" in r["note"]


def test_a_hit_without_labels_is_denied(monkeypatch):
    class _Store(_FakeStore):
        def search(self, *a, **k):
            return [_Bare()]

    monkeypatch.setattr(pp, "_resolve_rag_store", lambda: _Store())
    monkeypatch.setattr(pp, "_embed_query", lambda *_a, **_k: None)
    r = _run({"query": "x"})
    assert r["ok"] and r["results"] == []


def test_empty_query_rejected():
    r = _run({"query": "   "})
    assert r["ok"] is False and "query" in r["error"]


def test_unknown_tier_denied(monkeypatch):
    class _Store(_FakeStore):
        def search(self, *a, **k):
            return [SearchResult("u.md", "U", "t", 0, 0.9, 0.9, "rag-org", access_tier="restricted")]

    monkeypatch.setattr(pp, "_resolve_rag_store", lambda: _Store())
    monkeypatch.setattr(pp, "_embed_query", lambda *_a, **_k: None)
    r = _run({"query": "x", "k": 5})
    assert r["ok"] and r["results"] == [], "unknown-tier chunks must be denied, not returned"
