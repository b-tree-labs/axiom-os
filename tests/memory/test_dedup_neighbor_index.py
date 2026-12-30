# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The near-duplicate check finds its candidates through an index on the Postgres ledger (#2765).

``DedupEngine.write_time_check`` compared each new memory with every live fragment of the
person, parsing and tokenizing each one, so an import slowed down for good as the ledger grew
(ADR-20261204-0239 D7a item 2; a first absorb of 1,271 files into 25,238 fragments took over 40
minutes). This holds it to candidates from a token index kept in the memory schema (Postgres,
ADR-174), maintained from a watermark and rebuildable from the ledger.

Acceptance rows:
- N1: an exact duplicate collapses, and the check never reads every fragment.
- N2: a near duplicate merges, again without a full read.
- N3: distinct text stays distinct.
- N4: a fragment written by another path is still found as a candidate (catch-up).
- N5: the rows the check reads do not grow with the ledger.
- N6: rebuilding the index from the ledger gives the same index.
- N7: vault fragments are never indexed.
"""

from __future__ import annotations

import contextlib
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from axiom.artifacts.pg_backend import PostgresBackend
from axiom.artifacts.registry import ArtifactRegistry
from axiom.memory import pg_store
from axiom.memory.pg_models import Base

PRINCIPAL = "@alice:home"
LONG = (
    "the reactor of ideas keeps a careful notebook of every decision with dates and reasons "
    "so that nobody has to guess later why the team chose one path over another"
)


def _seam():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine)

    @contextlib.contextmanager
    def provider():
        s = factory()
        try:
            yield s
        finally:
            s.close()

    pg_store.set_provider(provider)


@pytest.fixture(params=["seam", "postgres"])
def store(request):
    if request.param == "seam":
        _seam()
        yield request.param
        pg_store.reset_provider()
        return
    request.getfixturevalue("real_postgres")
    yield request.param
    pg_store.reset_provider()


def _composition(tmp_path: Path):
    from axiom.memory.access import AccessGraphs
    from axiom.memory.attest import AuditLog
    from axiom.memory.composition import CompositionService
    from axiom.memory.policy import PolicyCoord
    from axiom.memory.trust import TrustGraph
    from axiom.vega.identity.keypair import generate_keypair

    kp = generate_keypair()
    return CompositionService(
        artifact_registry=ArtifactRegistry(backend=PostgresBackend(f"test-{uuid.uuid4().hex[:10]}")),
        audit_log=AuditLog(tmp_path / f"audit-{uuid.uuid4().hex[:6]}.jsonl", signing_keypair=kp),
        signing_keypair=kp,
        policy_coord=PolicyCoord(global_policy={"write": "private"}),
        access_graphs=AccessGraphs(),
        trust_graph=TrustGraph(),
    )


def _cand(text_: str, ref: str, ctype: str = "semantic"):
    from axiom.memory.absorb.base import FragmentCandidate
    from axiom.memory.fragment import SourceOrigin

    return FragmentCandidate(
        content={"summary": text_, "text": text_},
        cognitive_type=ctype,
        origin=SourceOrigin(harness="test-harness", account="acct-1", source_ref=ref,
                            imported_at="2026-12-09T00:00:00+00:00"),
    )


def _import(comp, cands, dedup=True):
    from axiom.memory.absorb.importer import import_candidates
    from axiom.memory.dedup import DedupEngine

    return import_candidates(comp, cands, principal=PRINCIPAL,
                             dedup=DedupEngine(embedder=None) if dedup else None)


@pytest.fixture
def no_full_read(monkeypatch):
    from axiom.memory import dedup

    def refuse(*a, **k):
        raise AssertionError("the near-duplicate check read every fragment")

    monkeypatch.setattr(dedup, "_live_fragment_artifacts", refuse)


def test_n1_an_exact_duplicate_collapses_without_a_full_read(store, tmp_path, no_full_read):
    comp = _composition(tmp_path)
    _import(comp, [_cand(LONG, "ref-a")])
    report = _import(comp, [_cand(LONG, "ref-b")])
    assert report.collapsed_exact == 1


def test_n2_a_near_duplicate_merges_without_a_full_read(store, tmp_path, no_full_read):
    comp = _composition(tmp_path)
    _import(comp, [_cand(LONG, "ref-a")])
    report = _import(comp, [_cand(LONG + ".", "ref-b")])
    assert report.merged_near_dup == 1


def test_n3_distinct_text_stays_distinct(store, tmp_path, no_full_read):
    comp = _composition(tmp_path)
    _import(comp, [_cand(LONG, "ref-a")])
    report = _import(comp, [_cand("a completely different memory about lunch plans on friday", "ref-b")])
    assert report.imported == 1 and report.collapsed_exact == 0 and report.merged_near_dup == 0


def test_n4_a_fragment_written_by_another_path_is_still_a_candidate(store, tmp_path, no_full_read):
    comp = _composition(tmp_path)
    _import(comp, [_cand(LONG, "ref-a")], dedup=False)  # written with no dedup at all
    report = _import(comp, [_cand(LONG, "ref-b")])
    assert report.collapsed_exact == 1


def test_n5_rows_read_do_not_grow_with_the_ledger(tmp_path, monkeypatch, no_full_read):
    _seam()
    try:
        reads: list[int] = []
        real_get = ArtifactRegistry.get

        def counting_get(self, artifact_id):
            reads.append(1)
            return real_get(self, artifact_id)

        totals = []
        for size in (20, 200):
            comp = _composition(tmp_path)
            _import(comp, [_cand(f"filler number {i} about topic {i * 7919} only", f"f-{i}")
                           for i in range(size)])
            _import(comp, [_cand(LONG, "ref-a")])
            monkeypatch.setattr(ArtifactRegistry, "get", counting_get)
            reads.clear()
            _import(comp, [_cand(LONG, "ref-b")])
            monkeypatch.setattr(ArtifactRegistry, "get", real_get)
            totals.append(len(reads))
        assert totals[0] == totals[1], f"candidates read grew with the ledger: {totals}"
    finally:
        pg_store.reset_provider()


def test_n6_rebuilding_from_the_ledger_gives_the_same_index(store, tmp_path):
    from axiom.memory import pg_dedup_index as ix
    from axiom.memory.pg_models import FragmentTokenRow

    comp = _composition(tmp_path)
    _import(comp, [_cand(LONG, "ref-a"), _cand("another memory about the build queue", "ref-b")])
    backend = comp.artifact_registry._backend
    ix.catch_up(backend)

    def snapshot():
        with pg_store.session_scope() as s:
            return sorted(s.execute(select(FragmentTokenRow.token, FragmentTokenRow.artifact_id)
                                    .where(FragmentTokenRow.scope == backend.scope)).all())

    before = snapshot()
    ix.rebuild(backend)
    assert snapshot() == before and before


def test_n7_vault_fragments_are_never_indexed(store, tmp_path):
    from axiom.memory import pg_dedup_index as ix
    from axiom.memory.pg_models import FragmentKeyRow

    comp = _composition(tmp_path)
    comp.write(content={"summary": "secret token value", "text": "secret token value"},
               cognitive_type="vault", principal_id=PRINCIPAL, agents={"test"}, resources=set(),
               accountable_human_id=PRINCIPAL)
    backend = comp.artifact_registry._backend
    ix.catch_up(backend)
    with pg_store.session_scope() as s:
        n = s.execute(select(func.count()).select_from(FragmentKeyRow)
                      .where(FragmentKeyRow.scope == backend.scope,
                             FragmentKeyRow.ctype == "vault")).scalar()
    assert n == 0
