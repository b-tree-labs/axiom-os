# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The near-duplicate check's neighbor index, on the Postgres ledger (#2765).

``DedupEngine.write_time_check`` used to compare each new memory with every live fragment of
the person, parsing and tokenizing each one, so its cost grew with the ledger for good
(ADR-20261204-0239 D7a item 2). This index answers "which fragments could match this text?"
from three tables in the memory schema (``fragment_key``, ``fragment_token``,
``fragment_index_state``; migration 0003), so the check reads a bounded set of candidates.

It is a derived projection of the ledger, never a source of truth: :func:`catch_up` reads the
ledger forward from a watermark (re-reading a short overlap, so a fragment committed late is
not skipped), and :func:`rebuild` throws the projection away and reads the ledger again. A
fragment the index never saw is found on the next catch-up, whatever path wrote it.

Candidates are the same person and cognitive type, share a blocking token with the text, and
pass two exact bounds a pair must meet to reach the similarity threshold: the normalized
lengths, and a character histogram (folding counts into buckets can only raise the overlap,
so it never rules out a pair that could match). They are ranked by how many of the text's
tokens they share, gathered from the rarest token first, and capped.

This was first written over a SQLite file (#2656) and reverted for SQLite at runtime
(ADR-174). It runs on whatever session the memory layer has: Postgres in production, the
in-process seam in tests.
"""

from __future__ import annotations

from array import array
from typing import Any

from sqlalchemy import and_, delete, func, select

from axiom.memory.pg_models import FragmentIndexStateRow, FragmentKeyRow, FragmentTokenRow
from axiom.memory.pg_store import session_scope

_BUCKETS = 64
#: Seconds re-read behind the watermark on every catch-up, so a fragment whose transaction
#: committed after a later one was indexed is still picked up.
_OVERLAP = 300.0
_PAGE = 500
_IN_CHUNK = 500
#: Candidates returned per check, best first by shared tokens.
DEFAULT_LIMIT = 64
#: Candidates gathered before ranking.
POOL = 2000


def available(backend: Any) -> bool:
    """Whether ``backend`` is a ledger this index can follow (the Postgres ledger)."""
    from axiom.artifacts.pg_backend import PostgresBackend

    return isinstance(backend, PostgresBackend)


def _histogram(norm: str) -> bytes | None:
    counts = [0] * _BUCKETS
    for ch in norm:
        counts[ord(ch) % _BUCKETS] += 1
    if max(counts, default=0) > 65535:
        return None
    return array("H", counts).tobytes()


def _overlap(a: bytes, b: bytes) -> int:
    ha, hb = array("H"), array("H")
    ha.frombytes(a)
    hb.frombytes(b)
    return sum(min(x, y) for x, y in zip(ha, hb, strict=False))


def _keys(artifact: Any) -> tuple[dict, set[str]] | None:
    """The index row and tokens for one fragment, or ``None`` when it is not a candidate
    (vault, deleted, or unreadable)."""
    from axiom.memory.dedup import blocking_tokens, fragment_dedup_text, normalize_text
    from axiom.memory.fragment import CognitiveType, fragment_from_dict

    data = artifact.data or {}
    ctype = data.get("cognitive_type", "")
    if artifact.deleted or not data or ctype == CognitiveType.VAULT.value:
        return None
    try:
        norm = normalize_text(fragment_dedup_text(fragment_from_dict(data)))
    except Exception:  # noqa: BLE001 - an unreadable fragment is simply not a candidate
        return None
    prov = data.get("provenance") or {}
    row = {
        "artifact_id": artifact.id,
        "fragment_id": data.get("id", ""),
        "principal": prov.get("principal_id", ""),
        "ctype": ctype,
        "created_at": float(artifact.created_at),
        "nlen": len(norm),
        "hist": _histogram(norm),
    }
    return row, blocking_tokens(norm)


def _index(s: Any, scope: str, artifact: Any) -> int:
    if s.get(FragmentKeyRow, (scope, artifact.id)) is not None:
        return 0
    keyed = _keys(artifact)
    if keyed is None:
        return 0
    row, tokens = keyed
    s.add(FragmentKeyRow(scope=scope, **row))
    s.add_all(FragmentTokenRow(scope=scope, token=t, artifact_id=artifact.id) for t in sorted(tokens))
    return 1


def catch_up(backend: Any) -> int:
    """Index every fragment recorded since the watermark; returns how many were added."""
    scope = backend.scope
    with session_scope() as s:
        state = s.get(FragmentIndexStateRow, scope)
        watermark = state.watermark if state is not None else 0.0
    start = max(0.0, watermark - _OVERLAP)
    added = 0
    newest = watermark
    while True:
        page = backend.fragments_since(start, _PAGE)
        if not page:
            break
        with session_scope() as s:
            for artifact in page:
                added += _index(s, scope, artifact)
                newest = max(newest, float(artifact.created_at))
            s.commit()
        last = float(page[-1].created_at)
        if len(page) < _PAGE or last <= start:
            break
        start = last
    with session_scope() as s:
        state = s.get(FragmentIndexStateRow, scope)
        if state is None:
            s.add(FragmentIndexStateRow(scope=scope, watermark=newest))
        else:
            state.watermark = max(state.watermark, newest)
        s.commit()
    return added


def rebuild(backend: Any) -> int:
    """Throw this scope's index away and read the ledger again."""
    scope = backend.scope
    with session_scope() as s:
        for model in (FragmentTokenRow, FragmentKeyRow, FragmentIndexStateRow):
            s.execute(delete(model).where(model.scope == scope))
        s.commit()
    return catch_up(backend)


def neighbors(
    backend: Any,
    *,
    principal: str,
    ctype: str,
    norm_text: str,
    tokens: set[str],
    threshold: float,
    exclude_fragment_id: str = "",
    limit: int = DEFAULT_LIMIT,
    pool: int = POOL,
) -> list[str]:
    """Artifact ids that could match ``norm_text`` at or above ``threshold``, oldest first."""
    if not tokens:
        return []
    scope = backend.scope
    la = len(norm_text)
    lo = max(0, int(threshold * la / (2.0 - threshold)) - 1)
    hi = int(la * (2.0 - threshold) / threshold) + 1
    mine = _histogram(norm_text)
    toks = sorted(tokens)
    gathered: dict[str, tuple[float, int, bytes | None, str]] = {}
    shared: dict[str, int] = {}
    with session_scope() as s:
        frequency: dict[str, int] = {}
        for i in range(0, len(toks), _IN_CHUNK):
            part = toks[i : i + _IN_CHUNK]
            frequency.update(s.execute(
                select(FragmentTokenRow.token, func.count())
                .where(FragmentTokenRow.scope == scope, FragmentTokenRow.token.in_(part))
                .group_by(FragmentTokenRow.token)
            ).all())
        join = and_(FragmentKeyRow.scope == FragmentTokenRow.scope,
                    FragmentKeyRow.artifact_id == FragmentTokenRow.artifact_id)
        for token in sorted(toks, key=lambda t: (frequency.get(t, 0), t)):
            if not frequency.get(token):
                continue
            if len(gathered) >= pool:
                break
            for aid, created, nlen, hist, frag_id in s.execute(
                select(FragmentKeyRow.artifact_id, FragmentKeyRow.created_at, FragmentKeyRow.nlen,
                       FragmentKeyRow.hist, FragmentKeyRow.fragment_id)
                .join(FragmentTokenRow, join)
                .where(FragmentTokenRow.scope == scope, FragmentTokenRow.token == token,
                       FragmentKeyRow.principal == principal, FragmentKeyRow.ctype == ctype,
                       FragmentKeyRow.nlen.between(lo, hi))
            ):
                gathered[aid] = (created, nlen, hist, frag_id)
        ids = list(gathered)
        for i in range(0, len(ids), _IN_CHUNK):
            part = ids[i : i + _IN_CHUNK]
            for j in range(0, len(toks), _IN_CHUNK):
                chunk = toks[j : j + _IN_CHUNK]
                for aid, n in s.execute(
                    select(FragmentTokenRow.artifact_id, func.count())
                    .where(FragmentTokenRow.scope == scope,
                           FragmentTokenRow.artifact_id.in_(part),
                           FragmentTokenRow.token.in_(chunk))
                    .group_by(FragmentTokenRow.artifact_id)
                ):
                    shared[aid] = shared.get(aid, 0) + n
    ranked: list[tuple[int, float, str]] = []
    for aid, (created, nlen, hist, frag_id) in gathered.items():
        if exclude_fragment_id and frag_id == exclude_fragment_id:
            continue
        if mine is not None and hist is not None:
            total = la + nlen
            if total and 2.0 * _overlap(mine, bytes(hist)) / total < threshold:
                continue
        ranked.append((-shared.get(aid, 0), created, aid))
    ranked.sort()
    ranked = ranked[:limit]
    ranked.sort(key=lambda r: (r[1], r[2]))
    return [r[2] for r in ranked]


__all__ = ["DEFAULT_LIMIT", "POOL", "available", "catch_up", "neighbors", "rebuild"]
