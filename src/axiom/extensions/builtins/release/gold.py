# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The gold projection of the decision ledger: ``gold.rivet_decisions``, one row per record.

``release.lander_decisions`` is where ingest appends (the owner's table). Everything that
serves the ledger (the report verb, a dashboard, the generic gold verbs) reads this view,
never that table (ADR-128: serving reads gold). The view derives only: it selects the
indexed columns, lifts the fields a reader filters or groups on out of the record, and keeps
the whole record as ``record`` so a reader can rebuild it. It holds no copy, so dropping it
loses nothing.

Building gold is the one place that reads the owner's table. The gold schema is
``axiom.infra.db.normalize_extension_name("gold")``: ``gold`` on a node, a suffixed schema
per test.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime
from typing import Any

from sqlalchemy import text

from axiom.extensions.builtins.release.lander.decisions import DecisionRecord

#: The gold object every reader of the ledger reads.
VIEW = "rivet_decisions"

COMMENT = (
    "RIVET's decision ledger: one row per land, hold, fix, re-run, revert, close and pass-level "
    "stop or go, across every repository whose records were ingested. Projection of "
    "release.lander_decisions."
)

#: The view's columns, in order.
COLUMNS = (
    "id", "repo", "pr", "head_sha", "decision", "reason_code", "decided_at", "ready_at",
    "actor", "checks", "cost_usd", "source_run", "recorded_at", "record",
)  # fmt: skip

PROJECTION = (
    "id, repo, pr, head_sha, decision, reason_code, decided_at, "
    "NULLIF(body->>'ready_at', '')::timestamptz AS ready_at, "
    "COALESCE(NULLIF(body->>'actor', ''), 'rivet') AS actor, "
    "COALESCE(body->>'checks', '') AS checks, "
    "NULLIF(body->>'cost_usd', '')::double precision AS cost_usd, "
    "COALESCE(body->>'source_run', '') AS source_run, "
    "recorded_at, body AS record"
)

_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")
_ensured: set[tuple[str, str]] = set()
_lock = threading.Lock()


def ident(name: str) -> str:
    """``name`` double-quoted, or ``ValueError`` when it is not a plain SQL identifier."""
    if not isinstance(name, str) or not _IDENT.fullmatch(name):
        raise ValueError(f"refusing unsafe SQL identifier {name!r}")
    return '"' + name + '"'


def schema() -> str:
    from axiom.infra.db import normalize_extension_name

    name = normalize_extension_name("gold")
    ident(name)
    return name


def _owner() -> str:
    from axiom.infra.db import normalize_extension_name

    name = normalize_extension_name("release")
    ident(name)
    return name


def qualified() -> str:
    return f"{ident(schema())}.{ident(VIEW)}"


def view_sql() -> str:
    return f"CREATE OR REPLACE VIEW {qualified()} AS SELECT {PROJECTION} FROM {ident(_owner())}.lander_decisions"


def ensure(session: Any) -> None:
    """Create the gold schema and the view once per process (and per test schema)."""
    key = (schema(), _owner())
    if key in _ensured:
        return
    with _lock:
        if key in _ensured:
            return
        # nosemgrep: avoid-sqlalchemy-text -- DDL: the schema name passed ident(); nothing else is interpolated
        session.execute(text(f"CREATE SCHEMA IF NOT EXISTS {ident(schema())}"))
        # nosemgrep: avoid-sqlalchemy-text -- DDL: schema and view names passed ident(); no value
        session.execute(text(view_sql()))
        literal = "'" + COMMENT.replace("'", "''") + "'"
        session.connection().exec_driver_sql(f"COMMENT ON VIEW {qualified()} IS {literal}")
        session.commit()
        _ensured.add(key)


def forget() -> None:
    """Forget what was ensured (a schema was dropped)."""
    _ensured.clear()


def view() -> Any:
    """The view as a Core table clause, so a read builds no SQL text."""
    from sqlalchemy import DateTime, Float, Integer, column, table
    from sqlalchemy.dialects.postgresql import JSONB

    types = {
        "pr": Integer,
        "decided_at": DateTime(timezone=True),
        "ready_at": DateTime(timezone=True),
        "recorded_at": DateTime(timezone=True),
        "cost_usd": Float,
        "record": JSONB,
    }
    return table(VIEW, *(column(name, types.get(name)) for name in COLUMNS), schema=schema())


def records(
    *,
    repos: list[str] | tuple[str, ...] | None = None,
    since: datetime | None = None,
    session_factory: Any = None,
) -> list[DecisionRecord]:
    """The ledger's records read from gold, oldest first, optionally for some repositories and a window."""
    from sqlalchemy import select

    from axiom.extensions.builtins.release.lander.decision_db import session_scope

    v = view()
    stmt = select(v.c.record)
    if repos:
        stmt = stmt.where(v.c.repo.in_(list(repos)))
    if since is not None:
        stmt = stmt.where(v.c.decided_at >= since)
    stmt = stmt.order_by(v.c.decided_at, v.c.repo, v.c.pr, v.c.id)
    with (session_factory or session_scope)() as session:
        ensure(session)
        return [DecisionRecord.from_dict(row[0]) for row in session.execute(stmt).all()]


__all__ = ["COLUMNS", "VIEW", "ensure", "forget", "qualified", "records", "schema", "view", "view_sql"]
