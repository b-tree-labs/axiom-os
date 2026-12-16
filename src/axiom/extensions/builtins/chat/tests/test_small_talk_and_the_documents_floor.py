# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Small talk retrieves nothing, and a passage with negligible similarity is never cited.

Seen on a served node: "Good morning" took about 17 seconds and came back citing five
sources. Anything that was not a data question was a documents question, and a documents
question had no floor, so the top passages always came back: four with similarity 0.0 (keyword
hits on "good" and "morning") and one unrelated paper at 0.62. Now:

- ST-1: a greeting, thanks, acknowledgement or farewell is a ``conversation`` turn: no
  embedding, no retrieval, nothing cited. A question that only starts with a greeting is not.
- ST-2: a documents question drops a passage whose vector similarity is below
  :data:`MIN_SIMILARITY_FOR_DOCUMENTS`. A keyword-only hit carries no vector score (0.0) and
  is kept: there is nothing to compare, and keyword-only retrieval must keep working.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from axiom.extensions.builtins.chat.agent import ChatAgent
from axiom.extensions.builtins.chat.retrieval_scope import (
    CONVERSATION,
    DOCUMENTS,
    MIN_SIMILARITY_FOR_DOCUMENTS,
    question_kind,
)
from axiom.rag.store import SearchResult

# --- ST-1: the classifier -------------------------------------------------------------------


@pytest.mark.parametrize(
    "said",
    [
        "Good morning",
        "good morning!",
        "GOOD MORNING.",
        "hi",
        "Hi there",
        "hello",
        "hey!",
        "thanks!",
        "Thank you so much",
        "thx",
        "ok",
        "Okay.",
        "got it",
        "cool, thanks",
        "bye",
        "Goodbye!",
        "see you later",
        "good night",
        "Good morning, Axi",
        "thanks axi!",
        "  hello  ",
    ],
)
def test_st_1_small_talk_is_a_conversation_turn(said):
    """ST-1: greetings, thanks, acknowledgements and farewells are conversation, any case or punctuation."""
    assert question_kind(said) == CONVERSATION


@pytest.mark.parametrize(
    "asked",
    [
        "Good morning, what is the max power?",
        "hi, can you summarize the March report?",
        "thanks, and what does the procedure say about start-up?",
        "hello, what can you do?",
        "ok so how does the cooling loop work",
        "good",
        "morning readings",
        "Bye-law 4 says what?",
    ],
)
def test_st_1_a_real_question_after_a_greeting_is_not_conversation(asked):
    """ST-1: a question that starts with a pleasantry still asks something; it retrieves."""
    assert question_kind(asked) != CONVERSATION


def test_st_1_a_prebuilt_chart_match_wins_over_small_talk():
    """ST-1: a matched prebuilt chart is a data turn whatever its words."""
    assert question_kind("ok", prebuilt_matched=True) != CONVERSATION


# --- the agent's retrieval step -------------------------------------------------------------


def _hit(path: str, similarity: float) -> SearchResult:
    return SearchResult(
        source_path=path,
        source_title=path,
        chunk_text=f"body of {path}",
        chunk_index=0,
        similarity=similarity,
        combined_score=similarity,
        corpus="archive",
    )


def _agent(hits, *, owns_hybrid=True):
    agent = ChatAgent.__new__(ChatAgent)
    agent._rag_init_attempted = True
    agent._last_retrieved = []
    store = MagicMock()
    store.does_own_hybrid = owns_hybrid
    store.search.return_value = list(hits)
    agent._rag_store = store
    return agent, store


@pytest.fixture
def noted(monkeypatch):
    """What the retrieval step placed in the prompt and noted for the route."""
    out: list = []
    from axiom.llm import provenance

    monkeypatch.setattr(provenance, "note_chunk", lambda chunk: out.append(chunk.source_path))
    return out


def test_st_1_small_talk_embeds_nothing_retrieves_nothing_cites_nothing(noted, monkeypatch):
    """ST-1: "Good morning" makes no embedding call, no store search, and leaves no sources."""
    from axiom.extensions.builtins.chat.agent import _active_scope
    from axiom.rag import embeddings

    embedded: list = []
    monkeypatch.setattr(embeddings, "embed_query", lambda *a, **k: embedded.append(a) or None)
    agent, store = _agent(
        [_hit("archive/paper.pdf", 0.62), _hit("archive/notes.md", 0.0)], owns_hybrid=False
    )
    scope = _active_scope(agent, None)
    scope.session = SimpleNamespace(context={})
    scope.last_retrieved = [object()]  # left over from an earlier turn: cleared

    out = agent._rag_context("Good morning", scope=scope)

    assert out == ""
    assert embedded == []
    store.search.assert_not_called()
    assert scope.last_retrieved == []
    assert noted == []
    assert scope.session.context["turn_data"]["retrieval"] == CONVERSATION


def test_st_1_a_question_after_a_greeting_still_retrieves(noted):
    """ST-1: "Good morning, what is ...?" is answered from the documents as before."""
    agent, store = _agent([_hit("archive/report-a.pdf", 0.8)])

    out = agent._rag_context("Good morning, what does the report say about the limit?")

    assert "archive/report-a.pdf" in out
    store.search.assert_called()


# --- ST-2: the documents floor (applied in the shared retriever) ----------------------------


def test_st_2_the_documents_floor_is_conservative_and_is_the_retrievers():
    """ST-2: the floor removes only negligible similarity, and every surface shares it."""
    from axiom.extensions.builtins.chat.retrieval_scope import MIN_SIMILARITY_BESIDE_DATA
    from axiom.rag.retriever import MIN_VECTOR_ONLY_SIMILARITY

    assert MIN_SIMILARITY_FOR_DOCUMENTS == MIN_VECTOR_ONLY_SIMILARITY
    assert 0.0 < MIN_SIMILARITY_FOR_DOCUMENTS < MIN_SIMILARITY_BESIDE_DATA


def _vector_agent(monkeypatch, *, vector_hits, text_hits):
    """An agent over a local store: the query is embedded and both rankings run."""
    from axiom.rag import embeddings

    monkeypatch.setattr(
        embeddings,
        "embed_query",
        lambda *a, **k: SimpleNamespace(vector=[0.1, 0.2, 0.3], keyword_only=(), note=""),
    )
    agent, store = _agent([], owns_hybrid=False)
    store.search.side_effect = lambda query_embedding=None, query_text="", **_: list(
        vector_hits if query_embedding is not None else (text_hits if query_text else [])
    )
    return agent, store


def test_st_2_a_weak_vector_only_hit_is_never_placed_or_cited(noted, monkeypatch):
    """ST-2: a documents question never places or cites a passage only a weak vector found."""
    weak = MIN_SIMILARITY_FOR_DOCUMENTS / 2
    agent, store = _vector_agent(
        monkeypatch,
        vector_hits=[_hit("archive/strong.pdf", 0.62), _hit("archive/weak.pdf", weak)],
        text_hits=[],
    )

    out = agent._rag_context("Summarize the March maintenance report")

    assert question_kind("Summarize the March maintenance report") == DOCUMENTS
    assert "archive/strong.pdf" in out
    assert "archive/weak.pdf" not in out
    assert noted == ["archive/strong.pdf"]
    assert [c.source_path for c in agent._last_retrieved] == ["archive/strong.pdf"]


def test_st_2_a_keyword_hit_is_kept_whatever_its_vector_score(noted, monkeypatch):
    """ST-2: a passage the keyword ranking found is kept, with or without a vector score."""
    weak = MIN_SIMILARITY_FOR_DOCUMENTS / 2
    agent, store = _vector_agent(
        monkeypatch,
        vector_hits=[_hit("archive/both.md", weak)],
        text_hits=[_hit("archive/both.md", 0.0), _hit("archive/keyword.md", 0.0)],
    )

    out = agent._rag_context("Which document describes the calibration method?")

    assert "archive/both.md" in out and "archive/keyword.md" in out
