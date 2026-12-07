# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The one place the silver reading tables are named for a write (ADR-265 step 1, #2137).

Silver is renamed in one gated migration (``silver.signals`` -> ``silver.readings``,
``silver.signal_uncertainty`` -> ``silver.readings_uncertainty``; see
``cutovers/silver_readings``), which leaves a read-only view under each old name for one
release. Every statement that writes rows (INSERT, UPSERT, UPDATE, DELETE, COPY), every DDL
statement and every catalogue lookup takes its table from :func:`names`, which asks the database
it is given which name the table has. So one release works on a node before the rename and after
it, and the cutover is: stop the writers, run the rename, restart the writers. No deploy in the
window.

The answer is remembered per database for the life of the process; the cutover forgets it in the
process that runs it. A writer that was not restarted keeps the old name, and the view under the
old name refuses its writes by name, so it fails loudly instead of writing to the wrong place.

A database with neither table (a new node) gets the old names, so ``CREATE TABLE IF NOT EXISTS``
behaves as it did before the rename existed.

The ADR-265 rename guard in ``tests/`` fails a write, DDL statement or catalogue lookup that names
the table literally anywhere else under ``src/``. Read-only SELECTs are not routed: the view under
the old name answers them through the release after the rename.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from typing import Any

SILVER_SCHEMA = "silver"

#: Rows a collapse removes from the readings table are kept here first. The rename leaves it.
SILVER_READINGS_AUDIT = f"{SILVER_SCHEMA}.signals_identity_audit"


@dataclass(frozen=True)
class SilverNames:
    """The reading tables' names in one database."""

    readings_name: str
    terms_name: str
    renamed: bool

    @property
    def readings(self) -> str:
        """The readings table, schema-qualified: a hypertable keyed on reading identity."""
        return f"{SILVER_SCHEMA}.{self.readings_name}"

    @property
    def terms(self) -> str:
        """The structured uncertainty terms, one row per (reading, symbol); same ``ts`` as its reading."""
        return f"{SILVER_SCHEMA}.{self.terms_name}"

    @property
    def audit(self) -> str:
        return SILVER_READINGS_AUDIT


#: Before the rename, and on a database with neither table.
BEFORE = SilverNames("signals", "signal_uncertainty", renamed=False)
#: After the rename.
AFTER = SilverNames("readings", "readings_uncertainty", renamed=True)

#: The names before the rename, kept for callers outside Axiom that read the table by name. A
#: writer inside Axiom takes :func:`names` instead (the rename guard enforces it).
SILVER_READINGS_NAME = BEFORE.readings_name
SILVER_READINGS = BEFORE.readings
SILVER_READING_TERMS_NAME = BEFORE.terms_name
SILVER_READING_TERMS = BEFORE.terms

_lock = threading.Lock()
_known: dict[tuple[Any, ...], SilverNames] = {}

_RENAMED = (
    "SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = %s AND c.relname = %s AND c.relkind IN ('r', 'p'))"
)


def _database(cur: Any) -> tuple[Any, ...] | None:
    """Which database ``cur`` (a cursor or a connection) talks to, or ``None`` when it cannot say."""
    try:
        conn = getattr(cur, "connection", None) or cur
        info = conn.info
        key = (info.host, info.port, info.dbname)
    except Exception:  # noqa: BLE001 - a stand-in in a unit test, or a driver without ``info``
        return None
    return key if all(isinstance(k, (str, int)) for k in key) else None


def names(cur: Any) -> SilverNames:
    """The reading tables' names in the database ``cur`` (a cursor or a connection) talks to.

    A stand-in that cannot name its database (a unit test's fake cursor) gets the names before the
    rename without being asked, so a test that records every statement sees no extra one.
    """
    key = _database(cur)
    if key is None:
        return BEFORE
    with _lock:
        hit = _known.get(key)
    if hit is not None:
        return hit
    res = cur.execute(_RENAMED, (SILVER_SCHEMA, AFTER.readings_name))
    row = (res if res is not None and hasattr(res, "fetchone") else cur).fetchone()
    found = AFTER if row and row[0] is True else BEFORE
    with _lock:
        _known[key] = found
    return found


_OLD = f"({BEFORE.readings_name}|{BEFORE.terms_name})"
_QUALIFIED = re.compile(rf"\b{SILVER_SCHEMA}\.{_OLD}\b")
_CATALOGUE = re.compile(rf"\b(table_name|tablename|hypertable_name|relname)(\s*=\s*)'{_OLD}'")


def bind(cur: Any, sql: Any) -> Any:
    """``sql``, written with the names before the rename, with the names this database has.

    Rewrites the schema-qualified tables (:data:`BEFORE`) and catalogue lookups that compare a
    table-name column to the bare name. Index, constraint and policy names (the primary key's, for
    one) and the audit table (:data:`SILVER_READINGS_AUDIT`) are left alone. ``cur``
    is a cursor or a connection; a composed statement (``psycopg.sql``) is rendered first.
    """
    n = names(cur)
    if not n.renamed:
        return sql
    if not isinstance(sql, str):
        sql = sql.as_string(cur)
    to = {BEFORE.readings_name: n.readings_name, BEFORE.terms_name: n.terms_name}
    sql = _QUALIFIED.sub(lambda m: f"silver.{to[m.group(1)]}", sql)
    return _CATALOGUE.sub(lambda m: f"{m.group(1)}{m.group(2)}'{to[m.group(3)]}'", sql)


def forget() -> None:
    """Drop every remembered answer: the cutover calls this after it renames or renames back."""
    with _lock:
        _known.clear()


__all__ = [
    "AFTER",
    "BEFORE",
    "SILVER_READINGS",
    "SILVER_READINGS_AUDIT",
    "SILVER_READINGS_NAME",
    "SILVER_READING_TERMS",
    "SILVER_READING_TERMS_NAME",
    "SILVER_SCHEMA",
    "SilverNames",
    "bind",
    "forget",
    "names",
]
