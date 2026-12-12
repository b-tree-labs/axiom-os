# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""One release writes to the readings table before the ADR-265 rename and after it.

The rename (``cutovers/silver_readings``) leaves a view under the old name that refuses every
write. Axiom asks each database which name its table has, so the cutover is: stop the writers,
run the rename, restart them. No deploy in the window (Ben, 2026-12-04, option 2).
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform import silver_names as sn


class _Info:
    host, port = "h", 5432

    def __init__(self, db):
        self.dbname = db


class _Conn:
    def __init__(self, db):
        self.info = _Info(db)


class _Cur:
    def __init__(self, renamed, db="d1"):
        self.renamed, self.asked = renamed, 0
        self.connection = _Conn(db)

    def execute(self, sql, params=()):
        assert params == ("silver", "readings")
        self.asked += 1

    def fetchone(self):
        return (self.renamed,)


@pytest.fixture(autouse=True)
def _clean():
    sn.forget()
    yield
    sn.forget()


def test_a_database_before_the_rename_keeps_the_old_names():
    n = sn.names(_Cur(False))
    assert (n.readings, n.terms, n.renamed) == ("silver.signals", "silver.signal_uncertainty", False)


def test_a_renamed_database_gets_the_new_names():
    n = sn.names(_Cur(True))
    assert (n.readings, n.terms, n.renamed) == ("silver.readings", "silver.readings_uncertainty", True)
    assert n.audit == "silver.signals_identity_audit"


def test_the_answer_is_remembered_per_database_until_forgotten():
    a = _Cur(False, db="d1")
    sn.names(a), sn.names(a)
    assert a.asked == 1
    b = _Cur(True, db="d2")
    assert sn.names(b).renamed and not sn.names(a).renamed
    sn.forget()
    sn.names(a)
    assert a.asked == 2


def test_a_stand_in_that_cannot_name_its_database_is_never_asked():
    c = _Cur(True)
    c.connection = None
    assert sn.names(c) is sn.BEFORE and c.asked == 0


def test_bind_leaves_sql_alone_before_the_rename():
    sql = "INSERT INTO silver.signals (a) VALUES (1)"
    assert sn.bind(_Cur(False), sql) is sql


@pytest.mark.parametrize(
    "before,after",
    [
        ("INSERT INTO silver.signals (a) VALUES (1)", "INSERT INTO silver.readings (a) VALUES (1)"),
        ("DELETE FROM silver.signal_uncertainty WHERE x", "DELETE FROM silver.readings_uncertainty WHERE x"),
        ("SELECT to_regclass('silver.signals')", "SELECT to_regclass('silver.readings')"),
        ("... WHERE silver.signals.content_hash IS NULL", "... WHERE silver.readings.content_hash IS NULL"),
        ("hypertable_name = 'signals'", "hypertable_name = 'readings'"),
        ("tablename='signal_uncertainty'", "tablename='readings_uncertainty'"),
        ("AND table_name = 'signals' AND", "AND table_name = 'readings' AND"),
        # left alone: the audit table (not renamed), index and constraint names, other text
        ("INSERT INTO silver.signals_identity_audit", "INSERT INTO silver.signals_identity_audit"),
        ("ALTER INDEX silver.signals_pkey RENAME", "ALTER INDEX silver.signals_pkey RENAME"),
        ("WHERE feed = 'signals'", "WHERE feed = 'signals'"),
        ("gold.signals_latest", "gold.signals_latest"),
    ],
)
def test_bind_rewrites_the_tables_and_nothing_else(before, after):
    assert sn.bind(_Cur(True), before) == after
