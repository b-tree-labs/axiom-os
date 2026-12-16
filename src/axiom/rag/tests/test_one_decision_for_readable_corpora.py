# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""One function decides which corpora a request may read, for every surface.

Measured on a served node: the web chat's conversations carried the tenant id
of the organisation operating the node, so the chat scope read the community
corpus plus that tenant's own (empty) corpus, and never the operator corpus
that holds the organisation's documents. MCP retrieval on the same node read
the operator corpus, because it decided its corpora somewhere else. Two
decisions for one question had drifted apart.

The rule, decided in :func:`axiom.rag.readable.readable_corpora` and nowhere
else:

- a request from the node's own operating organisation (``AXIOM_SITE`` /
  ``AXIOM_HOME_SITES``, the existing "home site" notion) reads the community
  corpus and the operator corpus;
- a guest tenant reads the community corpus and its own;
- a node that declares its served corpora (``AXIOM_RAG_SERVED_CORPORA``) bounds
  every one of those: nothing outside the declaration is ever read.
"""

from __future__ import annotations

import asyncio

import pytest

from axiom.rag.store import CORPUS_COMMUNITY, CORPUS_ORG, SearchResult, tenant_corpus

HOME = "home-org"
GUEST = "guest-lab"


@pytest.fixture(autouse=True)
def _node(monkeypatch):
    monkeypatch.setenv("AXIOM_SITE", HOME)
    monkeypatch.delenv("AXIOM_HOME_SITES", raising=False)
    monkeypatch.delenv("AXIOM_RAG_SERVED_CORPORA", raising=False)


# --------------------------------------------------------------- the decision


def test_rc1_operator_tenant_reads_operator_corpus_and_community():
    """RC-1: the node's own operator tenant reads the operator corpus."""
    from axiom.rag.readable import readable_corpora

    assert readable_corpora(HOME) == (CORPUS_COMMUNITY, CORPUS_ORG)


def test_rc1b_a_further_home_site_is_the_operator_too(monkeypatch):
    from axiom.rag.readable import readable_corpora

    monkeypatch.setenv("AXIOM_HOME_SITES", "product-tenant")
    assert readable_corpora("product-tenant") == (CORPUS_COMMUNITY, CORPUS_ORG)


def test_rc2_guest_tenant_reads_community_and_its_own():
    """RC-2: a genuine guest never reads the operator corpus."""
    from axiom.rag.readable import readable_corpora

    got = readable_corpora(GUEST)
    assert got == (CORPUS_COMMUNITY, tenant_corpus(GUEST))
    assert CORPUS_ORG not in got


def test_rc3_served_corpora_bound_every_request(monkeypatch):
    """RC-3: the served declaration is an upper bound on all of them."""
    from axiom.rag.readable import readable_corpora

    monkeypatch.setenv("AXIOM_RAG_SERVED_CORPORA", "rag-community")
    assert readable_corpora(HOME) == (CORPUS_COMMUNITY,)
    assert readable_corpora(GUEST) == (CORPUS_COMMUNITY,)
    assert readable_corpora(None) == (CORPUS_COMMUNITY,)
    assert readable_corpora(None, operator_local=True) == (CORPUS_COMMUNITY,)


def test_rc4_operator_at_the_terminal_reads_everything_unless_bounded(monkeypatch):
    """RC-4: the operator's own terminal keeps every corpus on an undeclared node."""
    from axiom.rag.readable import readable_corpora

    assert readable_corpora(None, operator_local=True) is None
    monkeypatch.setenv("AXIOM_RAG_SERVED_CORPORA", "rag-community,rag-org")
    assert readable_corpora(None, operator_local=True) == ("rag-community", "rag-org")


def test_rc5_a_malformed_tenant_is_refused_not_widened():
    from axiom.rag.readable import readable_corpora

    with pytest.raises(ValueError):
        readable_corpora("Not A Tenant!")


# --------------------------------------------------------------- every surface


def test_rc6_web_chat_scope_for_the_operator_tenant_reads_the_operator_corpus():
    """RC-6: the measured defect. A served chat scope for the operator tenant."""
    from axiom.extensions.builtins.chat.scope import shared_corpora_for

    assert tuple(shared_corpora_for(HOME)) == (CORPUS_COMMUNITY, CORPUS_ORG)
    assert tuple(shared_corpora_for(GUEST)) == (CORPUS_COMMUNITY, tenant_corpus(GUEST))


def test_rc7_serving_scope_honours_the_served_declaration(monkeypatch):
    from axiom.extensions.builtins.chat.scope import serving_scope

    monkeypatch.setenv("AXIOM_RAG_SERVED_CORPORA", "rag-community")
    assert serving_scope().retrieval_corpora == ["rag-community"]


class _RecordingStore:
    does_own_hybrid = False

    def __init__(self):
        self.searched: list = []

    def search(self, query_embedding=None, query_text="", corpora=None, limit=5, **kw):
        self.searched.append(None if corpora is None else sorted(corpora))
        return [SearchResult("doc.md", "Doc", "text", 0, 0.9, 0.9, "rag-org")]


def _bind(site):
    from axiom.infra.site_authority import bind_caller_site

    return bind_caller_site(site, principal=f"@someone:{site}")


def test_rc8_mcp_retrieve_for_a_guest_credential_reads_the_guest_corpora(monkeypatch):
    """RC-8: MCP retrieve decides with the same function, from the verified site."""
    from axiom.extensions.builtins.mcp import platform_primitives as pp
    from axiom.infra.site_authority import unbind_caller_site

    store = _RecordingStore()
    monkeypatch.setattr(pp, "_resolve_rag_store", lambda: store)
    monkeypatch.setattr(pp, "_embed_query", lambda *_a, **_k: None)
    token = _bind(GUEST)
    try:
        r = asyncio.run(pp._rag_retrieve({"query": "x"}))
    finally:
        unbind_caller_site(token)
    assert r["ok"]
    assert store.searched and all(
        c == sorted([CORPUS_COMMUNITY, tenant_corpus(GUEST)]) for c in store.searched
    )


def test_rc9_mcp_retrieve_for_the_operator_credential_reads_the_operator_corpus(monkeypatch):
    from axiom.extensions.builtins.mcp import platform_primitives as pp
    from axiom.infra.site_authority import unbind_caller_site

    store = _RecordingStore()
    monkeypatch.setattr(pp, "_resolve_rag_store", lambda: store)
    monkeypatch.setattr(pp, "_embed_query", lambda *_a, **_k: None)
    token = _bind(HOME)
    try:
        r = asyncio.run(pp._rag_retrieve({"query": "x"}))
    finally:
        unbind_caller_site(token)
    assert r["ok"]
    assert store.searched and all(c == sorted([CORPUS_COMMUNITY, CORPUS_ORG]) for c in store.searched)


def test_rc10_http_search_for_the_operator_tenant_reads_the_operator_corpus(monkeypatch):
    """RC-10: the HTTP search path asks the same function, given the tenant as-is."""
    from axiom.extensions.builtins.http import federation_endpoint as fe

    store = _RecordingStore()
    fe._caller_search(store, {"query": "x"}, principal="@a:b", tenant=HOME, embed_fn=lambda q: None)
    assert store.searched and all(c == sorted([CORPUS_COMMUNITY, CORPUS_ORG]) for c in store.searched)
    store2 = _RecordingStore()
    fe._caller_search(store2, {"query": "x"}, principal="@a:b", tenant=GUEST, embed_fn=lambda q: None)
    assert all(c == sorted([CORPUS_COMMUNITY, tenant_corpus(GUEST)]) for c in store2.searched)


def test_rc11_http_search_is_bounded_by_the_served_declaration(monkeypatch):
    from axiom.extensions.builtins.http import federation_endpoint as fe

    monkeypatch.setenv("AXIOM_RAG_SERVED_CORPORA", "rag-community")
    store = _RecordingStore()
    fe._caller_search(store, {"query": "x"}, principal="@a:b", tenant=HOME, embed_fn=lambda q: None)
    assert store.searched and all(c == [CORPUS_COMMUNITY] for c in store.searched)


def test_rc12_the_names_match_the_store():
    """RC-12: readable.py repeats two corpus names to stay import-light; they must agree."""
    from axiom.rag import readable

    assert (readable._COMMUNITY, readable._OPERATOR) == (CORPUS_COMMUNITY, CORPUS_ORG)
