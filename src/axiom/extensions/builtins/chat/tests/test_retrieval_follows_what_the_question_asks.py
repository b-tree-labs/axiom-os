# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Document retrieval runs for questions about documents, not for data questions.

Seen on a served node: "Show me <quantity> for 9 November" retrieved four archived report
passages beside the data reads. They were labelled, so the turn was routed to the
controlled tier, and the data answer never needed them. Now:

- a data, chart or table question a data tool or a prebuilt chart answers retrieves nothing;
- a question about documents or knowledge retrieves as before;
- a question asking for both keeps retrieval, but a weak hit is dropped before it is placed
  in the prompt, so it cannot change the routing tier of the data answer (a passage changes
  the route only by being in the prompt).
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from axiom.extensions.builtins.chat.agent import ChatAgent
from axiom.extensions.builtins.chat.retrieval_scope import BOTH, DATA, DOCUMENTS, question_kind
from axiom.rag.store import SearchResult


@pytest.mark.parametrize(
    "question",
    [
        "Show me pump speed for 9 November",
        "Plot the inlet temperature on 2026-11-09",
        "Chart flow rate yesterday afternoon",
        "Table of daily maxima of pressure in September",
        "List every day we ran above 900 kW with peak and energy",
        "What was the average outlet temperature between 3 and 5 March?",
        "Compare 29 vs 30 Sep side by side",
        "hourly averages on 30 Sep",
    ],
)
def test_a_data_question_is_data(question):
    assert question_kind(question) == DATA


@pytest.mark.parametrize(
    "question",
    [
        "What does the operating procedure say about start-up?",
        "Summarize the March maintenance report",
        "Which document describes the calibration method?",
        "Explain how the cooling loop works",
        "Why was the limit lowered?",
        "hello, what can you do?",
        # A table inside a document is a document question, and "how long" asks a rule (#1984).
        "List all rooms in Table 1 with their seats",
        "How long can I borrow a book for?",
    ],
)
def test_a_documents_or_knowledge_question_is_documents(question):
    assert question_kind(question) == DOCUMENTS


@pytest.mark.parametrize(
    "question",
    [
        "Show me the flow on 3 March and what the maintenance report says about it",
        "Plot pressure for 9 November and cite the procedure that sets its limit",
    ],
)
def test_a_question_asking_for_both_is_both(question):
    assert question_kind(question) == BOTH


def test_a_matched_prebuilt_chart_makes_a_plain_question_data():
    assert question_kind("pump speed", prebuilt_matched=True) == DATA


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


def _agent(hits):
    agent = ChatAgent.__new__(ChatAgent)
    agent._rag_init_attempted = True
    agent._last_retrieved = []
    store = MagicMock()
    store.does_own_hybrid = True  # takes the query as text: no embedding call in a unit test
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


def test_a_data_question_retrieves_nothing(noted):
    agent, store = _agent([_hit("archive/report-a.pdf", 0.9)])

    out = agent._rag_context("Show me pump speed for 9 November")

    assert out == ""
    store.search.assert_not_called()
    assert agent._last_retrieved == []
    assert noted == []


def test_a_documents_question_retrieves_as_before(noted):
    agent, store = _agent([_hit("archive/report-a.pdf", 0.9), _hit("archive/report-b.pdf", 0.1)])

    out = agent._rag_context("Summarize the March maintenance report")

    assert "[C1]" in out and "[C2]" in out
    assert noted == ["archive/report-a.pdf", "archive/report-b.pdf"]


def test_beside_a_data_answer_a_weak_hit_never_reaches_the_prompt(noted):
    agent, store = _agent([_hit("archive/strong.pdf", 0.8), _hit("archive/weak.pdf", 0.1)])

    out = agent._rag_context(
        "Show me the flow on 3 March and what the maintenance report says about it"
    )

    assert "archive/strong.pdf" in out
    assert "archive/weak.pdf" not in out
    assert noted == ["archive/strong.pdf"]
    assert [c.source_path for c in agent._last_retrieved] == ["archive/strong.pdf"]


def test_beside_a_data_answer_only_weak_hits_leave_no_block(noted):
    agent, store = _agent([_hit("archive/weak.pdf", 0.1)])

    out = agent._rag_context("Plot pressure for 9 November and cite the procedure that sets its limit")

    assert out == ""
    assert noted == []


def test_a_prebuilt_chart_on_the_turn_makes_it_a_data_question(noted):
    from axiom.extensions.builtins.chat.agent import _active_scope

    agent, store = _agent([_hit("archive/report-a.pdf", 0.9)])
    scope = _active_scope(agent, None)
    scope.prebuilt_chart = {"outcome": "chart", "group": "g", "chart": "c", "channels": ()}

    assert agent._rag_context("pump speed", scope=scope) == ""
    store.search.assert_not_called()


def test_the_turn_records_what_kind_of_question_it_was():
    session = SimpleNamespace(context={})
    scope = SimpleNamespace(session=session)
    from axiom.extensions.builtins.chat.retrieval_scope import note_kind

    note_kind(scope, DATA)
    assert session.context["turn_data"]["retrieval"] == DATA
