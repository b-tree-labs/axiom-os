# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ST-2: the shared retriever skips a candidate only a weak vector found, on every surface.

A passage nearly orthogonal to the question, that no keyword, identifier or name ranking found,
is noise: it was placed in the prompt and cited. ``retrieve()`` now skips it before the limit is
filled. A keyword hit is kept whatever its vector score (a weak embedder must not cost a keyword
answer), and keyword-only retrieval (no query vector, or a corpus searched by keyword only) is
unchanged.
"""

from __future__ import annotations

from axiom.rag.retriever import MIN_VECTOR_ONLY_SIMILARITY, UNFILTERED, retrieve
from axiom.rag.store import SearchResult

WEAK = MIN_VECTOR_ONLY_SIMILARITY / 2


def _hit(path: str, similarity: float) -> SearchResult:
    return SearchResult(
        source_path=path,
        source_title=path,
        chunk_text=f"body of {path}",
        chunk_index=0,
        similarity=similarity,
        combined_score=similarity,
        corpus="docs",
    )


class _Store:
    def __init__(self, vector, text):
        self.vector, self.text = vector, text

    def search(self, query_embedding=None, query_text="", corpora=None, limit=10, **_):
        if query_embedding is not None:
            return list(self.vector)
        return list(self.text) if query_text else []


def _paths(store, embedding=(0.1, 0.2), **kw):
    out = retrieve(
        store,
        "calibration method",
        list(embedding) if embedding else None,
        access_context=UNFILTERED,
        rerank=False,
        **kw,
    )
    return [c.source_path for c in out]


def test_st_2_a_weak_vector_only_candidate_is_skipped():
    """ST-2: below the floor and found by no words: not returned."""
    store = _Store(vector=[_hit("strong", 0.6), _hit("weak", WEAK)], text=[])
    assert _paths(store) == ["strong"]


def test_st_2_the_next_candidate_takes_a_skipped_ones_place():
    """ST-2: skipped before the limit is filled, so the list stays full."""
    store = _Store(vector=[_hit("weak", WEAK), _hit("a", 0.5), _hit("b", 0.4)], text=[])
    assert _paths(store, limit=2) == ["a", "b"]


def test_st_2_a_keyword_hit_with_a_weak_vector_score_is_kept():
    """ST-2: the words matched, so a weak vector score does not drop it."""
    store = _Store(vector=[_hit("both", WEAK)], text=[_hit("both", 0.0)])
    assert _paths(store) == ["both"]


def test_st_2_keyword_only_retrieval_is_unchanged():
    """ST-2: no query vector (no embedding provider): every keyword hit is kept."""
    store = _Store(vector=[], text=[_hit("a", 0.0), _hit("b", 0.0)])
    assert _paths(store, embedding=None) == ["a", "b"]


def test_st_2_a_keyword_only_corpus_is_unchanged():
    """ST-2: a corpus searched by keyword only keeps its hits."""
    store = _Store(vector=[], text=[_hit("a", 0.0)])
    assert _paths(store, keyword_only_corpora=("docs",), corpora=["docs"]) == ["a"]


def test_st_2_the_floor_can_be_turned_off():
    """ST-2: ``min_vector_similarity=0`` returns what it always did."""
    store = _Store(vector=[_hit("strong", 0.6), _hit("weak", WEAK)], text=[])
    assert _paths(store, min_vector_similarity=0) == ["strong", "weak"]
