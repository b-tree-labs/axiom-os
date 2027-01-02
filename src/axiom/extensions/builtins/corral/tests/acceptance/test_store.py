# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The site registry's store: records and transitions behind ``session_for("corral")`` (ADR-052).

Rows CR-R2, CR-R9, CR-L4 and CR-L5 at the store, against SQLite through the session seam.
"""

from __future__ import annotations

import contextlib
import re
from pathlib import Path

import pytest
from sqlalchemy import LargeBinary, create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from axiom.extensions.builtins.corral import lifecycle, store
from axiom.extensions.builtins.corral.db_models import Base, TransitionRow
from axiom.extensions.builtins.corral.errors import Refused

from ._world import NOW, build, draft

MIGRATION = Path(__file__).resolve().parents[2] / "migrations" / "versions" / "0001_registry_records.py"


@pytest.fixture
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def provider():
        s = factory()
        try:
            yield s
        finally:
            s.close()

    store.set_provider(provider)
    yield factory
    store.set_provider(None)
    engine.dispose()


def _promote(ref, from_state="validated", by="@ana:site"):
    p = lifecycle.plan(ref, from_state, "staged", by=by, actor_kind="human", evidence=["eval:1"])
    return p, {"attestation_id": "att-1", "plan_hash": p.plan_hash}


def _to_validated(ref):
    for a, b in (("candidate", "verified"), ("verified", "validated")):
        store.transition(lifecycle.plan(ref, a, b, by="@agent:site", actor_kind="agent", evidence=["check"]), now=NOW)


def test_a_registered_revision_reads_back_unchanged_at_candidate(db):
    rev = build(draft())
    assert store.register(rev, now=NOW) is True
    (entry,) = list(store.StoreSource().entries())
    assert entry.revision == rev
    assert entry.state() == "candidate" and entry.transitions[0].by == rev.created_by


def test_cr_r2_registering_an_existing_ref_with_other_content_is_refused(db):
    """CR-R2"""
    store.register(build(draft()), now=NOW)
    assert store.register(build(draft()), now=NOW) is False  # same content: nothing new
    with pytest.raises(Refused) as exc:
        store.register(build(draft(title="other")), now=NOW)
    assert exc.value.code == "ref_conflict"


def test_a_transition_from_the_wrong_state_is_refused(db):
    store.register(build(draft()), now=NOW)
    with pytest.raises(Refused) as exc:
        store.transition(lifecycle.plan("corral:demo@1", "verified", "validated", by="@a:s", actor_kind="agent"),
                         now=NOW)
    assert exc.value.code == "illegal_transition"


def test_promotion_goes_through_the_gate_at_the_store(db):
    store.register(build(draft()), now=NOW)
    _to_validated("corral:demo@1")
    p, approval = _promote("corral:demo@1")
    with pytest.raises(Refused):
        store.transition(p, now=NOW)
    t = store.transition(p, approval=approval, now=NOW)
    assert t.approval == "att-1"
    assert store.state("corral:demo@1") == "staged"


def test_cr_l5_staging_supersedes_the_earlier_staged_revision(db):
    """CR-L5"""
    for rev in ("1", "2"):
        store.register(build(draft(revision=rev)), now=NOW)
        _to_validated(f"corral:demo@{rev}")
        p, approval = _promote(f"corral:demo@{rev}")
        store.transition(p, approval=approval, now=NOW)
    assert store.state("corral:demo@1") == "superseded"
    assert store.state("corral:demo@2") == "staged"


def test_cr_l4_an_edit_or_delete_of_a_transition_is_refused(db):
    """CR-L4"""
    store.register(build(draft()), now=NOW)
    s = db()
    row = s.query(TransitionRow).first()
    row.to_state = "staged"
    with pytest.raises(Refused) as exc:
        s.commit()
    assert exc.value.code == "read_only"
    s.rollback()
    s.delete(s.query(TransitionRow).first())
    with pytest.raises(Refused):
        s.commit()
    s.close()
    assert store.state("corral:demo@1") == "candidate"


def test_cr_r9_the_store_has_no_column_that_can_hold_artifact_bytes():
    """CR-R9 (static)"""
    for table in Base.metadata.tables.values():
        for col in table.columns:
            assert not isinstance(col.type, LargeBinary), f"{table.name}.{col.name}"
            assert col.name not in {"content", "data", "blob", "bytes_data", "payload"}, f"{table.name}.{col.name}"
    assert "LargeBinary" not in MIGRATION.read_text() and "BYTEA" not in MIGRATION.read_text().upper()


def test_no_table_hard_codes_a_schema():
    """ADR-052: the provider sets the search path."""
    assert all(t.schema is None for t in Base.metadata.tables.values())


def test_the_migration_creates_every_mapped_column():
    text = MIGRATION.read_text()
    blocks = dict(re.findall(r'op\.create_table\(\s*"(\w+)",(.*?)schema=SCHEMA', text, re.S))
    assert set(blocks) == set(Base.metadata.tables)
    for name, table in Base.metadata.tables.items():
        made = set(re.findall(r'sa\.Column\("(\w+)"', blocks[name]))
        assert made == {c.name for c in table.columns}, name


def test_the_migration_only_adds():
    text = MIGRATION.read_text().split("def downgrade")[0]
    assert not re.search(r"op\.(drop_|alter_column|rename)", text)
