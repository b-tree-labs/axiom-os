# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A dev node indexes what is filed in its Library into its lane's own database.

A lane had a database and a Library but no retrieval store, so a file dropped
into a dev node's Library was catalogued and never searchable, and a bound
lane's chat searched its site's documents instead of the lane's.

- RS-1: the node's environment names the lane's database as its retrieval
  store (``AXIOM_RAG_DSN``, a plain ``postgresql://`` URL), never a shared one.
- RS-2: with no database, or a database server without the ``vector``
  extension, nothing is named and `dev up` says exactly what is missing.
- RS-3: the retrieval store URL follows ``AXIOM_RAG_DSN`` before a site binding.
"""

from __future__ import annotations

from pathlib import Path

from axiom.extensions.builtins.dev import node, schema

CHECKOUT = Path(__file__).resolve().parents[6]
LANE_DB = "postgresql+psycopg2://dev:pw@127.0.0.1:5999/axiom_dev_a"


def test_rs1_the_lanes_database_is_its_retrieval_store(tmp_path):
    plan = node.build_plan(lane="a", root=CHECKOUT, port=1, state_dir=tmp_path, base_env={}, db_url=LANE_DB,
                           retrieval=True)
    assert plan.env[node.RAG_DSN_VAR] == "postgresql://dev:pw@127.0.0.1:5999/axiom_dev_a"


def test_rs1_a_retrieval_store_named_for_the_machine_is_not_inherited(tmp_path):
    shared = "postgresql://someone@db.example/shared"
    plan = node.build_plan(lane="a", root=CHECKOUT, port=1, state_dir=tmp_path, db_url=LANE_DB, retrieval=True,
                           base_env={node.RAG_DSN_VAR: shared})
    assert plan.env[node.RAG_DSN_VAR] != shared
    plan = node.build_plan(lane="a", root=CHECKOUT, port=1, state_dir=tmp_path, db_url=LANE_DB,
                           base_env={node.RAG_DSN_VAR: shared})
    assert node.RAG_DSN_VAR not in plan.env  # no lane store: never the machine's


def test_rs2_without_a_database_nothing_is_named(tmp_path):
    plan = node.build_plan(lane="a", root=CHECKOUT, port=1, state_dir=tmp_path, base_env={}, retrieval=True)
    assert node.RAG_DSN_VAR not in plan.env


def test_rs2_a_server_without_the_extension_is_said_plainly(monkeypatch):
    monkeypatch.setattr(schema, "_vector_state", lambda dsn: ("", ""))
    ready, said = schema.ensure_retrieval(LANE_DB)
    assert ready is False
    assert said == ("documents filed here are catalogued but not searchable: 127.0.0.1:5999 does not offer the "
                    "`vector` extension (pgvector), which the retrieval store needs; the dev database server "
                    "`dev db server up` starts has it")


def test_rs2_an_installed_extension_is_ready_and_one_on_offer_is_created(monkeypatch):
    made: list[str] = []
    monkeypatch.setattr(schema, "_vector_state", lambda dsn: ("0.8.0", "0.8.0"))
    monkeypatch.setattr(schema, "_create_vector", made.append)
    assert schema.ensure_retrieval(LANE_DB) == (True, "")
    assert made == []
    monkeypatch.setattr(schema, "_vector_state", lambda dsn: ("0.8.0", ""))
    assert schema.ensure_retrieval(LANE_DB) == (True, "")
    assert made == [LANE_DB]


def test_rs2_a_refused_create_is_said_and_never_raises(monkeypatch):
    def refuse(dsn):
        raise RuntimeError("permission denied to create extension")

    monkeypatch.setattr(schema, "_vector_state", lambda dsn: ("0.8.0", ""))
    monkeypatch.setattr(schema, "_create_vector", refuse)
    ready, said = schema.ensure_retrieval(LANE_DB)
    assert ready is False and "CREATE EXTENSION vector" in said and "pw" not in said


def test_rs3_the_store_url_follows_the_named_retrieval_store(monkeypatch):
    from axiom.rag import store_factory

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("AXIOM_RAG_DSN", "postgresql://dev@127.0.0.1:5999/axiom_dev_a")
    got = store_factory.resolve_store_url()
    assert (got.url, got.origin) == ("postgresql://dev@127.0.0.1:5999/axiom_dev_a", "AXIOM_RAG_DSN env")
    monkeypatch.setenv("DATABASE_URL", "postgresql://x@h/medallion")
    assert store_factory.resolve_store_url().origin == "DATABASE_URL env"
