# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The import echo check is an indexed lookup, not a read of the whole ledger (#2765).

ADR-20261204-0239 D7a item 2: a changed file must cost the same at any ledger size. The import
primitive used to load every live fragment to find the ones from the candidate's source. These
tests hold it to a lookup by origin key, on the same Postgres ledger production uses (and on the
in-process seam), with no SQLite at runtime (ADR-174; the first attempt, #2656, kept a side index
in SQLite and was reverted).

Acceptance rows:
- O1: ``find_by_origin`` returns exactly the live fragments of one source, in one scope.
- O2: importing an unchanged source is an echo, and the import never lists every fragment.
- O3: a changed source is kept as a conflict, again without listing every fragment.
- O4: a source folded into another memory (an alias) is an echo, not imported again.
- O5: the rows the check reads for one candidate do not grow with the ledger.
- O6: on Postgres, the lookup uses the origin index.
"""

from __future__ import annotations

import contextlib
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from axiom.artifacts.pg_backend import PostgresBackend
from axiom.artifacts.registry import ArtifactRegistry
from axiom.memory import pg_store
from axiom.memory.pg_models import Base

PRINCIPAL = "@alice:home"


@pytest.fixture(params=["seam", "postgres"])
def store(request):
    if request.param == "seam":
        engine = create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False}
        )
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
        yield request.param
        pg_store.reset_provider()
        return
    request.getfixturevalue("real_postgres")
    yield request.param
    pg_store.reset_provider()


def _composition(tmp_path: Path, scope: str | None = None):
    from axiom.memory.access import AccessGraphs
    from axiom.memory.attest import AuditLog
    from axiom.memory.composition import CompositionService
    from axiom.memory.policy import PolicyCoord
    from axiom.memory.trust import TrustGraph
    from axiom.vega.identity.keypair import generate_keypair

    kp = generate_keypair()
    reg = ArtifactRegistry(backend=PostgresBackend(scope or f"test-{uuid.uuid4().hex[:10]}"))
    return CompositionService(
        artifact_registry=reg,
        audit_log=AuditLog(tmp_path / "audit.jsonl", signing_keypair=kp),
        signing_keypair=kp,
        policy_coord=PolicyCoord(global_policy={"write": "private"}),
        access_graphs=AccessGraphs(),
        trust_graph=TrustGraph(),
    )


def _cand(text_: str, source_ref: str = "ref-1", account: str = "acct-1"):
    from axiom.memory.absorb.base import FragmentCandidate
    from axiom.memory.fragment import SourceOrigin

    return FragmentCandidate(
        content={"summary": text_, "text": text_},
        cognitive_type="semantic",
        origin=SourceOrigin(harness="test-harness", account=account, source_ref=source_ref,
                            imported_at="2026-12-09T00:00:00+00:00"),
    )


def _no_full_read(registry, monkeypatch):
    """Make any listing of every fragment fail the test."""
    real = registry.list

    def guarded(*, kind=None, include_deleted=False):
        if kind == "fragment":
            raise AssertionError("the import listed every fragment in the ledger")
        return real(kind=kind, include_deleted=include_deleted)

    monkeypatch.setattr(registry, "list", guarded)


def _import(comp, cands):
    from axiom.memory.absorb.importer import import_candidates

    return import_candidates(comp, cands, principal=PRINCIPAL)


def test_o1_find_by_origin_returns_exactly_one_sources_live_fragments(store, tmp_path):
    comp = _composition(tmp_path)
    _import(comp, [_cand("alpha", "ref-a"), _cand("beta", "ref-b")])
    reg = comp.artifact_registry
    hits = reg.find_by_origin("test-harness", "acct-1", "ref-a")
    assert [h.data["content"]["text"] for h in hits] == ["alpha"]
    assert reg.find_by_origin("test-harness", "acct-2", "ref-a") == []
    other = _composition(tmp_path)  # another scope sees nothing
    assert other.artifact_registry.find_by_origin("test-harness", "acct-1", "ref-a") == []
    reg.delete(hits[0].id, reason="test")
    assert reg.find_by_origin("test-harness", "acct-1", "ref-a") == []


def test_o2_an_unchanged_source_is_an_echo_without_a_full_read(store, tmp_path, monkeypatch):
    comp = _composition(tmp_path)
    _import(comp, [_cand("alpha")])
    _no_full_read(comp.artifact_registry, monkeypatch)
    report = _import(comp, [_cand("alpha")])
    assert report.skipped_echo == 1 and report.imported == 0


def test_o3_a_changed_source_is_a_conflict_without_a_full_read(store, tmp_path, monkeypatch):
    comp = _composition(tmp_path)
    _import(comp, [_cand("alpha")])
    _no_full_read(comp.artifact_registry, monkeypatch)
    report = _import(comp, [_cand("alpha, edited")])
    assert report.imported == 1 and report.conflicts_queued == 1


def test_o4_a_source_folded_into_another_memory_is_an_echo(store, tmp_path, monkeypatch):
    from axiom.memory.dedup import record_alias

    comp = _composition(tmp_path)
    _import(comp, [_cand("alpha", "ref-keep"), _cand("alpha", "ref-folded")])
    reg = comp.artifact_registry
    keep = reg.find_by_origin("test-harness", "acct-1", "ref-keep")[0]
    folded = reg.find_by_origin("test-harness", "acct-1", "ref-folded")[0]
    # What an exact collapse does: tombstone the duplicate, alias its source to the canonical.
    reg.delete(folded.id, reason=f"deduped:merged-into:{keep.data['id']}")
    record_alias(comp, principal=PRINCIPAL, canonical_id=keep.data["id"],
                 origin=folded.data["provenance"]["origin"], merged_fragment_id=folded.data["id"])
    _no_full_read(reg, monkeypatch)
    report = _import(comp, [_cand("alpha", "ref-folded")])
    assert report.skipped_echo == 1 and report.imported == 0


def test_o5_rows_read_for_one_candidate_do_not_grow_with_the_ledger(tmp_path, monkeypatch):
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
    try:
        reads: list[int] = []
        real_origin = PostgresBackend.find_by_origin
        real_list = PostgresBackend.list_all

        def count_origin(self, *a, **k):
            out = real_origin(self, *a, **k)
            reads.append(len(out))
            return out

        def count_list(self, kind=None, include_deleted=False):
            out = real_list(self, kind=kind, include_deleted=include_deleted)
            if kind == "fragment":
                reads.append(len(out))
            return out

        monkeypatch.setattr(PostgresBackend, "find_by_origin", count_origin)
        monkeypatch.setattr(PostgresBackend, "list_all", count_list)
        totals = []
        for size in (20, 200):
            comp = _composition(tmp_path / str(size))
            _import(comp, [_cand(f"filler {i}", f"filler-{i}") for i in range(size)])
            reads.clear()
            _import(comp, [_cand("the one that changed", "filler-3")])
            totals.append(sum(reads))
        assert totals[0] == totals[1], f"rows read grew with the ledger: {totals}"
    finally:
        pg_store.reset_provider()


def test_o6_postgres_uses_the_origin_index(real_postgres, tmp_path):
    comp = _composition(tmp_path, scope="o6-" + uuid.uuid4().hex[:8])
    _import(comp, [_cand("alpha", "ref-a")])
    with pg_store.session_scope() as s:
        s.execute(text("SET LOCAL enable_seqscan = off"))
        plan = "\n".join(r[0] for r in s.execute(text(
            "EXPLAIN SELECT id FROM artifact WHERE scope = 'x' AND kind = 'fragment' "
            "AND (data #>> '{provenance,origin,source_ref}') = 'ref-a'"
        )))
    assert "ix_artifact_origin" in plan, plan
