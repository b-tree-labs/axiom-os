# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The workload store: workloads, the append-only receipt chain (ADR-276 rule 5) and the
target table (ADR-297 "Honest limits"), behind one interface with two implementations."""

from __future__ import annotations

import contextlib
import dataclasses
import tomllib
from pathlib import Path

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

import axiom.extensions.builtins.workloads as workloads
from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState
from axiom.extensions.builtins.workloads import (
    InMemoryWorkloadStore,
    StoreError,
    admit_offer,
    run_factory,
    verify_chain,
    within_cap,
)
from axiom.extensions.builtins.workloads import db_models, store_db

from .a1_support import HERE, NOW, Bench, envelope, permit, target

ROOT = Path(workloads.__file__).parent


@pytest.fixture(params=["memory", "database"])
def store(request):
    if request.param == "memory":
        yield InMemoryWorkloadStore()
        return
    engine = create_engine("sqlite://")  # a throwaway database in this process's memory
    db_models.Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextlib.contextmanager
    def provider():
        session = factory()
        try:
            yield session
        finally:
            session.close()

    store_db.set_provider(provider)
    try:
        yield store_db.DbWorkloadStore()
    finally:
        store_db.reset_provider()
        engine.dispose()


def _admit(store, env, bench=None):
    bench = bench or Bench()
    return admit_offer(
        env, targets=store.targets(), guard=permit, afford=within_cap, now=NOW, store=store,
        here=HERE, new_run=run_factory(bench.runs),
    )


def test_store_round_trips_a_workload_with_its_needs_and_admission(store):
    store.put_target(target())
    result = _admit(store, envelope())
    entry = store.get(result.workload.id)
    assert entry.workload == result.workload and entry.needs == envelope().needs
    assert entry.admission == result.receipt and entry.target_id == "node-a"
    assert entry.offerer == "example-org/app" and entry.pool == "example-org"
    assert store.by_offer(HERE, "key-1").workload.id == entry.workload.id
    assert store.by_run(entry.workload.run_id).workload.id == entry.workload.id
    assert store.by_offer(HERE, "no-such-key") is None and store.get("wl_none") is None


def test_store_lists_by_state_target_and_parent(store):
    store.put_target(target())
    a = _admit(store, envelope("k1")).workload
    _admit(store, envelope("k2"))
    queued = _admit(store, envelope("k3")).workload
    assert {e.workload.id for e in store.list(state=TaskState.WORKING)} == {a.id, store.by_offer(HERE, "k2").workload.id}
    assert [e.workload.id for e in store.list(state=TaskState.SUBMITTED)] == [queued.id]
    assert len(store.list(target_id="node-a")) == 3 and store.list(target_id="elsewhere") == []
    assert [x.id for x in store.queued("node-a")] == [queued.id]
    assert {x.id for x in store.hosted("node-a")} == {a.id, store.by_offer(HERE, "k2").workload.id}
    assert store.list(parent=a.id) == []


def test_rule5_the_receipt_chain_is_append_only_and_each_carries_the_previous_digest(store):
    store.put_target(target())
    w = _admit(store, envelope()).workload
    chain = store.receipts(w.id)
    assert [(r.seq, r.state) for r in chain] == [(0, "submitted"), (1, "working")]
    assert chain[1].previous == chain[0].digest and verify_chain(chain) == ""
    entry = store.get(w.id)
    # A receipt that does not continue the chain is refused, and so is rewriting one.
    with pytest.raises(StoreError):
        store.record(entry, dataclasses.replace(chain[1], seq=2, previous="0" * 64))
    with pytest.raises(StoreError):
        store.record(entry, chain[1])
    assert store.receipts(w.id) == chain


def test_rule5_a_changed_receipt_breaks_the_chain_where_it_was_changed(store):
    store.put_target(target())
    w = _admit(store, envelope()).workload
    chain = store.receipts(w.id)
    forged = [dataclasses.replace(chain[0], reason="rewritten"), chain[1]]
    assert "0" in verify_chain(forged) and verify_chain(chain) == ""
    assert verify_chain([chain[1]]) != ""


def test_store_enforces_one_workload_per_origin_and_key(store):
    store.put_target(target())
    first = _admit(store, envelope())
    entry = store.get(first.workload.id)
    twin = dataclasses.replace(entry, workload=dataclasses.replace(entry.workload, id="wl_other"))
    with pytest.raises(StoreError):
        store.record(twin, dataclasses.replace(store.receipts(entry.workload.id)[0], workload_id="wl_other"))


def test_the_target_table_is_kept_in_memory_and_shaped_as_the_registry_s_record(store):
    a, b = target("a"), target("b", kinds=("build.job", "build.batch"))
    store.put_target(a)
    store.put_target(b)
    assert {t.id: t for t in store.targets()} == {"a": a, "b": b}
    wider = dataclasses.replace(a, kinds=("build.job", "build.batch"))
    store.put_target(wider)
    assert store.get_target("a") == wider and store.get_target("none") is None


def test_adr052_tables_name_no_schema_and_the_migration_names_it_on_every_op():
    for table in db_models.Base.metadata.tables.values():
        assert table.schema is None
    # Targets belong to the registry: they are kept in memory and have no table here.
    assert set(db_models.Base.metadata.tables) == {"workloads", "workload_receipts"}
    manifest = tomllib.loads((ROOT / "axiom-extension.toml").read_text())
    assert manifest["database"] == {"needs_schema": True, "migrations_path": "migrations"}
    versions = sorted((ROOT / "migrations" / "versions").glob("*.py"))
    assert len(versions) == 1
    text = versions[0].read_text()
    assert 'SCHEMA = "workloads"' in text and "public" not in text
    assert text.count("op.create_table(") == 2 and '"execution_targets"' not in text
    assert text.count("schema=SCHEMA") >= text.count("op.create_table(") + text.count("op.create_index(")


def test_the_migration_and_the_models_describe_the_same_columns():
    import importlib.util

    path = next((ROOT / "migrations" / "versions").glob("*.py"))
    spec = importlib.util.spec_from_file_location("workloads_migration_0001", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    created: dict[str, set[str]] = {}

    class Op:
        def create_table(self, name, *columns, **kw):
            created[name] = {c.name for c in columns if hasattr(c, "name") and hasattr(c, "type")}

        def create_index(self, *a, **kw):
            pass

    import sqlalchemy as sa

    assert sa.UniqueConstraint  # the unique (origin, key) constraint is passed beside the columns

    module.op = Op()
    module.upgrade()
    for name, table in db_models.Base.metadata.tables.items():
        assert created[name] == {c.name for c in table.columns}, name
