# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Retrieval returns a chunk only when the person asking may read it.

Every chunk carries its own ``access_tier`` and ``classification``. Until this
change the access context every surface built held the tier ceiling at
``public`` for everybody, so a cleared person could never read a restricted
chunk. Worse, the chat (and its document-search tool) filled in the node
operator's own handle for a served conversation that had no principal, so an
anonymous web visitor was filtered as the operator.

The rule, in :func:`axiom.rag.retriever.access_context_for_principal` and
:func:`axiom.rag.retriever.permits` (one filter for every entry point):

- the tier a person may read follows their export-control clearance
  (``axiom.governance.classification``): anonymous and the default ``internal``
  of any named person read ``public``; a directory-granted ``regulated`` reads
  up to ``institutional``, ``controlled`` up to ``classified``;
- a classification label is compared with the same clearance;
- ``export_controlled``, an unknown tier, or a hit that carries no labels at
  all is returned to nobody (fail closed). Export-controlled content has no
  reader: it must never reach a prompt whose model was not chosen for it.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from axiom.governance.classification import Classification, set_clearance_resolver
from axiom.rag.retriever import access_context_for_principal, retrieve

CLEARED = "@cleared:home-org"
REGULATED = "@regulated:home-org"
PERSON = "@person:home-org"
OPERATOR = "@operator:local"


@dataclass
class _Hit:
    source_path: str
    access_tier: str = "public"
    classification: str = "unclassified"
    source_title: str = "t"
    chunk_text: str = "body"
    chunk_index: int = 0
    corpus: str = "rag-org"
    similarity: float = 0.9
    allowed_nationalities: tuple | None = None


class _Bare:
    """A hit shape that carries no access labels at all."""

    source_path = "bare.md"
    source_title = "t"
    chunk_text = "body"
    chunk_index = 0
    corpus = "rag-org"
    similarity = 0.9


HITS = (
    _Hit("public.md"),
    _Hit("course.md", access_tier="course"),
    _Hit("institutional.md", access_tier="institutional"),
    _Hit("internal-label.md", classification="internal"),
    _Hit("regulated-label.md", classification="regulated"),
    _Hit("classified.md", access_tier="classified"),
    _Hit("ec.md", access_tier="export_controlled", classification="export_controlled"),
    _Hit("mystery.md", access_tier="mystery"),
)


class _Store:
    does_own_hybrid = True

    def __init__(self, *hits):
        self._hits = hits or HITS

    def search(self, query_embedding=None, query_text="", corpora=None, limit=5, **kw):
        return list(self._hits)


@pytest.fixture(autouse=True)
def _clearances():
    levels = {
        CLEARED: Classification.CONTROLLED,
        REGULATED: Classification.REGULATED,
        OPERATOR: Classification.CONTROLLED,
    }
    set_clearance_resolver(lambda p: levels.get(p))
    yield
    set_clearance_resolver(None)


def _read(principal, *hits):
    got = retrieve(_Store(*hits), "q", None, limit=50,
                   access_context=access_context_for_principal(principal))
    return {c.source_path for c in got}


def test_ra1_anonymous_reads_public_and_unlabelled_only():
    """RA-1: anonymous reads public tier with no restrictive label."""
    assert _read(None) == {"public.md"}


def test_ra2_a_cleared_person_reads_restricted_tiers_and_labels():
    """RA-2: the top clearance reads every readable tier and label."""
    assert _read(CLEARED) == {"public.md", "course.md", "institutional.md", "classified.md",
                              "internal-label.md", "regulated-label.md"}


def test_ra2b_a_regulated_clearance_reads_up_to_institutional():
    assert _read(REGULATED) == {"public.md", "course.md", "institutional.md",
                                "internal-label.md", "regulated-label.md"}


def test_ra3_a_named_person_without_a_granted_clearance_stays_at_the_floor():
    """RA-3: the default clearance of a named person (internal) raises no tier."""
    assert _read(PERSON) == {"public.md", "internal-label.md"}


def test_ra3b_export_controlled_content_is_returned_to_nobody():
    """RA-3b: no clearance reads the export-control routing tier."""
    for who in (None, PERSON, REGULATED, CLEARED):
        assert "ec.md" not in _read(who)


def test_ra4_an_unknown_tier_fails_closed():
    """RA-4: a tier nobody declared is never returned below the top clearance."""
    for who in (None, PERSON, CLEARED):
        assert "mystery.md" not in _read(who)


def test_ra5_a_hit_with_no_labels_is_unknown_not_public():
    """RA-5: the hit's own fields are read; a missing tier is not 'public'."""
    assert _read(None, _Bare(), _Hit("public.md")) == {"public.md"}
    assert _read(CLEARED, _Bare()) == set()


# --------------------------------------------------------------- the chat


def _agent(store):
    from axiom.extensions.builtins.chat.agent import ChatAgent

    agent = ChatAgent.__new__(ChatAgent)
    agent._rag_init_attempted = True
    agent._rag_store = store
    agent._last_retrieved = []
    return agent


def _chat_paths(scope, monkeypatch):
    import axiom.extensions.builtins.chat.agent as agent_mod

    monkeypatch.setattr(agent_mod, "_local_principal", lambda: OPERATOR)
    agent = _agent(_Store())
    agent._rag_context("what do the procedures say about inspections", limit=50, scope=scope)
    return {c.source_path for c in scope.last_retrieved}


def test_ra6_a_served_conversation_without_a_principal_is_anonymous(monkeypatch):
    """RA-6: a web visitor is never filtered as the node's operator."""
    from axiom.extensions.builtins.chat.scope import serving_scope

    scope = serving_scope()
    scope.retrieval_corpora = None
    scope.session.principal_id = ""
    assert _chat_paths(scope, monkeypatch) == {"public.md"}


def test_ra7_the_operators_terminal_reads_as_the_operator(monkeypatch):
    """RA-7: the terminal's own conversation keeps the operator's access."""
    from axiom.extensions.builtins.chat.scope import ChatScope

    scope = ChatScope()
    scope.session.principal_id = ""
    assert "classified.md" in _chat_paths(scope, monkeypatch)


def test_ra8_a_served_conversation_reads_as_its_person(monkeypatch):
    from axiom.extensions.builtins.chat.scope import serving_scope

    scope = serving_scope()
    scope.retrieval_corpora = None
    scope.session.principal_id = REGULATED
    assert _chat_paths(scope, monkeypatch) == {
        "public.md", "course.md", "institutional.md", "internal-label.md", "regulated-label.md"}


# --------------------------------------------------------------- MCP retrieve


class _LocalStore(_Store):
    """A local store: no server-side hybrid, and no per-path tier lookup."""

    does_own_hybrid = False


def _mcp(monkeypatch, args, *, caller):
    from axiom.extensions.builtins.mcp import platform_primitives as pp

    monkeypatch.setattr(pp, "_resolve_rag_store", lambda: _LocalStore())
    monkeypatch.setattr(pp, "_embed_query", lambda *_a, **_k: None)
    monkeypatch.delenv("AXIOM_RAG_SERVED_CORPORA", raising=False)
    monkeypatch.setenv("AXIOM_MCP_CLIENT_PRINCIPAL", caller)
    return asyncio.run(pp._rag_retrieve({"k": 50, **args}))


def test_ra9_mcp_retrieve_filters_on_the_hits_own_labels(monkeypatch):
    """RA-9: no per-path lookup needed; the hit's labels decide."""
    r = _mcp(monkeypatch, {"query": "x"}, caller=REGULATED)
    assert r["ok"], r
    assert {x["source_path"] for x in r["results"]} == {
        "public.md", "course.md", "institutional.md", "internal-label.md", "regulated-label.md"}


def test_ra10_mcp_retrieve_reads_as_the_verified_caller_not_a_claimed_one(monkeypatch):
    """RA-10: naming a cleared principal in the arguments grants nothing."""
    r = _mcp(monkeypatch, {"query": "x", "principal": CLEARED}, caller="@visitor:web")
    assert r["ok"], r
    assert {x["source_path"] for x in r["results"]} == {"public.md", "internal-label.md"}


def test_ra11_the_search_documents_tool_reads_as_the_same_person(monkeypatch):
    """RA-11: the chat's document-search tool asks the same question the same way."""
    import axiom.extensions.builtins.chat.agent as agent_mod
    from axiom.extensions.builtins.chat.scope import ChatScope, serving_scope
    from axiom.extensions.builtins.chat.tools_ext import search_docs

    monkeypatch.setattr(agent_mod, "_local_principal", lambda: OPERATOR)
    served = serving_scope()
    served.session.principal_id = ""
    assert not search_docs._conversation_principal(served)
    terminal = ChatScope()
    terminal.session.principal_id = ""
    assert search_docs._conversation_principal(terminal) == OPERATOR
