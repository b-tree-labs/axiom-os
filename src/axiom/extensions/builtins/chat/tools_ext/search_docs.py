# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Search the documents the conversation may read.

With a document store configured, the search goes through ``retrieve()``, the one
managed retrieval path every chat surface uses (#1984): the chat's ranking, the
generation each corpus serves, the access labels and the query-embedding guard,
as the conversation's principal and over its corpora. Without one, it falls back
to a keyword search (TF-IDF-like ranking) over the repository's own markdown, with
no external dependencies; that index is built lazily on first call and cached.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from axiom import REPO_ROOT as _REPO_ROOT
from axiom.infra.orchestrator.actions import ActionCategory

from ..tools import ToolDef

TOOLS = [
    ToolDef(
        name="search_docs",
        description=(
            "Search all markdown documents in the repository for relevant content. "
            "Returns ranked excerpts from PRDs, specs, analysis docs, meeting notes, "
            "and other project documentation. Use this when the user asks about "
            "specific topics, requirements, decisions, or details that might be in "
            "our documentation."
        ),
        category=ActionCategory.READ,
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Search query — keywords or a natural language question.",
                },
                "max_results": {
                    "type": "integer",
                    "description": "Maximum number of chunks to return (default: 5, max: 10).",
                },
            },
            "required": ["query"],
        },
    ),
]

# ---------------------------------------------------------------------------
# Lightweight document index (no external deps)
# ---------------------------------------------------------------------------

CHUNK_SIZE = 800  # chars per chunk
CHUNK_OVERLAP = 200
_STOP_WORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "for",
        "from",
        "has",
        "have",
        "he",
        "her",
        "his",
        "how",
        "i",
        "in",
        "is",
        "it",
        "its",
        "me",
        "my",
        "no",
        "not",
        "of",
        "on",
        "or",
        "our",
        "she",
        "so",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "to",
        "up",
        "was",
        "we",
        "what",
        "when",
        "where",
        "which",
        "who",
        "will",
        "with",
        "you",
        "your",
    ]
)


@dataclass
class Chunk:
    path: str  # relative to repo root
    title: str  # document title (first heading)
    text: str
    start_line: int


@dataclass
class DocIndex:
    chunks: list[Chunk]
    idf: dict[str, float]  # term -> inverse doc frequency
    tf_matrix: list[Counter]  # chunk_idx -> term counts


_index: DocIndex | None = None


def _tokenize(text: str) -> list[str]:
    """Simple whitespace + punctuation tokenizer."""
    return [
        w for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in _STOP_WORDS and len(w) > 1
    ]


def _extract_title(text: str) -> str:
    """Extract first markdown heading."""
    for line in text.splitlines()[:10]:
        line = line.strip()
        if line.startswith("#"):
            return line.lstrip("#").strip()
    return ""


def _build_index() -> DocIndex:
    """Scan all markdown files and build a searchable index."""
    chunks: list[Chunk] = []
    docs_dir = _REPO_ROOT / "docs"
    config_dir = _REPO_ROOT / "runtime" / "config"
    claude_md = _REPO_ROOT / "CLAUDE.md"

    # Collect all .md files to index
    md_files: list[Path] = []
    if docs_dir.exists():
        md_files.extend(docs_dir.rglob("*.md"))
    if config_dir.exists():
        md_files.extend(config_dir.glob("*.md"))
    if claude_md.exists():
        md_files.append(claude_md)

    for md_path in md_files:
        try:
            content = md_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue

        rel_path = str(md_path.relative_to(_REPO_ROOT))
        title = _extract_title(content)

        # Chunk the document
        pos = 0
        line_num = 1
        while pos < len(content):
            end = pos + CHUNK_SIZE
            chunk_text = content[pos:end]

            # Try to break at a paragraph boundary
            if end < len(content):
                last_break = chunk_text.rfind("\n\n")
                if last_break > CHUNK_SIZE // 3:
                    chunk_text = chunk_text[: last_break + 1]
                    end = pos + last_break + 1

            # Compute approximate line number
            line_num = content[:pos].count("\n") + 1

            chunks.append(
                Chunk(
                    path=rel_path,
                    title=title,
                    text=chunk_text.strip(),
                    start_line=line_num,
                )
            )

            pos = end - CHUNK_OVERLAP if end < len(content) else end

    # Build TF-IDF
    tf_matrix = [Counter(_tokenize(c.text)) for c in chunks]

    # Document frequency per term
    df: Counter = Counter()
    for tf in tf_matrix:
        for term in tf:
            df[term] += 1

    n = len(chunks) or 1
    idf = {term: math.log(n / (1 + count)) for term, count in df.items()}

    return DocIndex(chunks=chunks, idf=idf, tf_matrix=tf_matrix)


def _search(query: str, max_results: int = 5) -> list[dict[str, Any]]:
    """Search the index and return ranked results."""
    global _index
    if _index is None:
        _index = _build_index()

    query_terms = _tokenize(query)
    if not query_terms:
        return []

    # Score each chunk
    scores: list[tuple[float, int]] = []
    for idx, tf in enumerate(_index.tf_matrix):
        score = 0.0
        for term in query_terms:
            if term in tf:
                tf_val = tf[term] / (sum(tf.values()) or 1)
                idf_val = _index.idf.get(term, 0)
                score += tf_val * idf_val
            # Partial match bonus (prefix)
            else:
                for doc_term in tf:
                    if doc_term.startswith(term) or term.startswith(doc_term):
                        tf_val = tf[doc_term] / (sum(tf.values()) or 1)
                        idf_val = _index.idf.get(doc_term, 0)
                        score += tf_val * idf_val * 0.5
                        break

        if score > 0:
            scores.append((score, idx))

    scores.sort(reverse=True)

    # Deduplicate — don't return multiple chunks from same section
    seen_paths: dict[str, int] = {}
    results: list[dict[str, Any]] = []
    for score, idx in scores:
        chunk = _index.chunks[idx]
        path_key = f"{chunk.path}:{chunk.start_line // 50}"
        if path_key in seen_paths:
            continue
        seen_paths[path_key] = idx

        results.append(
            {
                "path": chunk.path,
                "title": chunk.title,
                "excerpt": chunk.text[:1200],
                "line": chunk.start_line,
                "score": round(score, 4),
            }
        )
        if len(results) >= max_results:
            break

    return results


def _conversation():
    """The chat conversation this tool runs in (``ChatScope``), or ``None`` outside one."""
    try:
        from axiom.extensions.builtins.chat.view_drive import ACTIVE_SCOPE

        return ACTIVE_SCOPE.get()
    except Exception:  # noqa: BLE001 - outside a chat the tool still runs
        return None


def _conversation_tier(scope: Any) -> str:
    """The content tier of the conversation, or ``any`` outside one."""
    if scope is None:
        return "any"
    try:
        from axiom.extensions.builtins.chat.agent import _session_content_tier

        return _session_content_tier(scope)
    except Exception:  # noqa: BLE001 - the query's own label still applies in embed_query
        return "any"


def _conversation_principal(scope: Any) -> str:
    """Who is asking, by the chat's own rule (``agent.retrieval_principal``); ``""`` is anonymous.

    Outside any conversation (``scope is None``) the caller is this machine's own process,
    which reads as its local principal, as the CLI's search does.
    """
    try:
        from axiom.extensions.builtins.chat.agent import _local_principal, retrieval_principal

        if scope is None:
            return _local_principal()
        return retrieval_principal(scope) or ""
    except Exception:  # noqa: BLE001 - nobody in particular reads at the fail-closed floor
        return ""


def _open_store() -> Any | None:
    """The document store the chat retrieves from, opened read-only; ``None`` when there is none.

    The chat's own resolution (``resolve_store_url(honour_env=False)``: the setting, else the
    site binding), so this tool and the chat it runs in search the same store. A node that
    configures only ``DATABASE_URL`` keeps the store this tool has always read.
    """
    import os

    from axiom.rag.store_factory import create_store, resolve_store_url

    url = resolve_store_url(honour_env=False).url or os.environ.get("DATABASE_URL", "")
    if not url:
        return None
    store = create_store(url, ensure_schema=False)
    connect = getattr(store, "connect", None)
    if callable(connect):
        connect()
    return store


def _search_pgvector(query: str, max_results: int = 5) -> list[dict[str, Any]] | None:
    """Search the document store through ``retrieve()``, as the conversation's principal.

    The one managed path (``axiom.rag.retriever.retrieve_for``, #1984): the same ranking,
    generations, access labels, query-embedding guard and embedding-model check as the chat's
    own retrieval, over the corpora the conversation may read. Returns ``None`` when no store
    is configured or it fails (the caller falls back to the repository's own documents).
    """
    try:
        from axiom.rag.retriever import retrieve_for

        store = _open_store()
    except Exception:
        return None
    if store is None:
        return None
    scope = _conversation()
    corpora = getattr(scope, "retrieval_corpora", None)
    try:
        found = retrieve_for(
            store,
            query,
            principal=_conversation_principal(scope),
            routing_tier=_conversation_tier(scope),
            corpora=list(corpora) if corpora is not None else None,
            limit=max_results,
            expand_for=query,
        )
    except Exception:
        return None
    finally:
        try:
            store.close()
        except Exception:  # noqa: BLE001
            pass

    return [
        {
            "path": c.source_path,
            "title": c.source_title,
            "excerpt": c.chunk_text[:1200],
            "line": 0,
            "score": round(c.rrf_score, 4),
        }
        for c in found.chunks
    ]


def execute(name: str, params: dict) -> dict:
    if name != "search_docs":
        return {"error": f"Unknown tool: {name}"}

    query = params.get("query", "").strip()
    if not query:
        return {"error": "query parameter is required"}

    max_results = min(params.get("max_results", 5), 10)

    # Try pgvector first, fall back to TF-IDF
    results = _search_pgvector(query, max_results)
    source = "pgvector"
    if results is None:
        results = _search(query, max_results)
        source = "tfidf"

    return {
        "query": query,
        "source": source,
        "total_indexed_chunks": len(_index.chunks) if _index else 0,
        "results": results,
    }
