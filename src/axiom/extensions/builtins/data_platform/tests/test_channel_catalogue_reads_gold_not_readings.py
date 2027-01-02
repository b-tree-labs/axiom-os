# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The channel catalogue, the role list and ingest freshness read a small gold table (#2683).

On a node with about 20 million readings, ``gold.ingest_freshness`` took 51.6 s because it
computed ``count(*)`` and ``count(DISTINCT channel)`` over every reading per site and feed;
``data.roles`` grouped every reading that carries a role; and ``data.channels`` read each
channel's role from a window of readings. All three hit the statement timeout, so a chat
question failed at its first step. Each now reads ``gold.signal_catalogue``: one row per
(site, feed, channel), kept current by the conform pass.

Acceptance rows:

- C1  ``gold.ingest_freshness`` reads the catalogue, never the readings, with the same columns.
- C2  the catalogue gains ``role``, ``model_ref`` and ``selftest`` by adding nullable columns
      only (expand-only; no drop, rename or NOT NULL).
- C3  a conform pass records each channel's role, model_ref and self-test flag; a later pass
      that carries none keeps the earlier value.
- C4  a conform pass fills those columns once for channels catalogued before they existed
      (one newest-row probe per channel, never a scan).
- C5  ``data.roles`` reads the catalogue, never the readings, and still holds self-tests out.
- C6  ``data.channels`` (with and without a role) reads no readings at all.
- C7  a data verb whose query hits the statement timeout logs a WARNING naming the verb and
      its elapsed time.
"""

from __future__ import annotations

import logging
import re

import pytest

from axiom.extensions.builtins.data_platform import read_target as rt
from axiom.extensions.builtins.data_platform.conformance import GOLD_SIGNALS_DDL, catalogue
from axiom.extensions.builtins.data_platform.conformance import runner
from axiom.extensions.builtins.data_platform.gold_query import roles
from axiom.extensions.builtins.data_platform.skills import friendly, gold
from axiom.infra.skills import SkillContext, SkillRegistry

from .fake_node import SITE, FakeNode

READINGS = re.compile(r"\bsilver\.(signals|readings)\b")


def _freshness_view() -> str:
    return next(s for s in GOLD_SIGNALS_DDL if "VIEW gold.ingest_freshness AS" in s)


class Cursor:
    """Records SQL; answers each execute with the next queued result."""

    def __init__(self, results=()):
        self.results = list(results)
        self.sql: list[str] = []
        self.params: list = []
        self._current: list = []
        self.rowcount = 0

    def execute(self, sql, params=None):
        self.sql.append(" ".join(str(sql).split()))
        self.params.append(params)
        self._current = self.results.pop(0) if self.results else []

    def fetchall(self):
        return self._current

    def fetchone(self):
        return self._current[0] if self._current else None


# --------------------------------------------------------------------------- C1


def test_c1_freshness_reads_the_catalogue_not_the_readings():
    view = _freshness_view()
    assert catalogue.CATALOGUE_TABLE in view
    assert not READINGS.search(view), "gold.ingest_freshness must not scan the readings"


def test_c1_freshness_keeps_its_columns_in_order():
    """CREATE OR REPLACE VIEW may not rename or reorder a column (ADR-182, expand-only).

    New columns are appended after the frozen ones (the delivery cadence, for batch feeds)."""
    view = _freshness_view()
    named = re.findall(r"\bAS\s+([a-z_]+)\s*(?:,|\s+FROM)", view)
    assert named[:7] == ["points", "channels", "first_ts", "last_ts", "lag", "typical_gap", "model_ref"]


# --------------------------------------------------------------------------- C2


def test_c2_the_catalogue_gains_its_columns_by_adding_only():
    ddl = catalogue.TABLE_DDL
    for column in ("role", "model_ref", "selftest"):
        assert re.search(
            rf"ALTER TABLE {re.escape(catalogue.CATALOGUE_TABLE)} ADD COLUMN IF NOT EXISTS {column} ", ddl
        ), column
    assert "NOT NULL" not in ddl.split("ADD COLUMN IF NOT EXISTS role", 1)[1].split(";", 1)[0]
    for contracting in ("DROP COLUMN", "DROP TABLE", "SET NOT NULL"):
        assert contracting not in ddl.upper()


# --------------------------------------------------------------------------- C3


def test_c3_conform_records_role_model_ref_and_selftest():
    counts = {"changed": 0, "channels": {}}
    runner._tally(counts, {"site": "s", "feed": "f", "channel": "c", "unit": "u", "ts": "2026-03-01T00:00:00Z",
                           "role": None, "model_ref": None, "basis": "live"})
    runner._tally(counts, {"site": "s", "feed": "f", "channel": "c", "unit": "u", "ts": "2026-03-02T00:00:00Z",
                           "role": "flow_rate", "model_ref": "m/1", "basis": "live"})
    entry = counts["channels"][("s", "f", "c")]
    assert (entry["role"], entry["model_ref"], entry["selftest"]) == ("flow_rate", "m/1", False)

    cur = Cursor()
    catalogue.record(cur, "s", [entry])
    sql, params = cur.sql[0], cur.params[0]
    assert (params["role"], params["model_ref"], params["selftest"]) == ("flow_rate", "m/1", False)
    for column in ("role", "model_ref", "selftest"):
        assert f"{column} = COALESCE(EXCLUDED.{column}, {catalogue.CATALOGUE_TABLE}.{column})" in sql


def test_c3_a_selftest_row_marks_the_channel():
    counts = {"changed": 0, "channels": {}}
    runner._tally(counts, {"site": "s", "feed": "f", "channel": "c", "ts": "2026-03-01T00:00:00Z",
                           "basis": "selftest"})
    assert counts["channels"][("s", "f", "c")]["selftest"] is True


# --------------------------------------------------------------------------- C4


def test_c4_the_backfill_probes_each_unfilled_channel_and_never_groups_readings():
    cur = Cursor()
    catalogue.backfill(cur)
    sql = " ".join(cur.sql)
    assert "selftest IS NULL" in sql
    assert "ORDER BY s.ts DESC LIMIT 1" in sql
    assert "GROUP BY" not in sql.upper() and "count(" not in sql.lower()


def test_c4_the_conform_pass_runs_the_backfill():
    import inspect

    assert "catalogue.backfill(cur)" in inspect.getsource(runner)


# --------------------------------------------------------------------------- C5


CATALOGUE_COLUMNS = [(n, "text") for n in ("site", "feed", "channel", "unit", "rows", "first_ts", "last_ts",
                                           "computed_at", "role", "model_ref", "selftest")]


def test_c5_roles_reads_the_catalogue_not_the_readings():
    cur = Cursor([CATALOGUE_COLUMNS, [("flow_rate", "s", "kg/s", 40)]])
    out = roles(cur)
    query = cur.sql[-1]
    assert catalogue.CATALOGUE_TABLE.split(".")[1] in query and '"signals"' not in query
    assert "count(*)" not in query.lower()
    assert out["data"]["roles"][0]["rows"] == 40
    assert "selftest" in query


def test_c5_roles_can_still_include_selftests():
    cur = Cursor([CATALOGUE_COLUMNS, []])
    roles(cur, include_synthetic=True)
    assert "selftest" not in cur.sql[-1]


# --------------------------------------------------------------------------- C6


@pytest.fixture
def node(monkeypatch):
    fake = FakeNode.standard()
    monkeypatch.setattr(gold, "_GUARD", None)
    monkeypatch.setattr(rt, "ask", fake.ask)
    monkeypatch.setattr(
        rt, "resolve_read_target",
        lambda: rt.ReadTarget("binding", site=SITE, face_url="https://node.example"),
    )
    monkeypatch.setattr(rt, "current_binding", lambda: (SITE, "https://node.example"))
    friendly.reset_role_cache()
    yield fake
    friendly.reset_role_cache()


@pytest.fixture
def ctx(tmp_path):
    return SkillContext(registry=SkillRegistry(), state_dir=tmp_path,
                        logger=logging.getLogger("test"), surface="cli")


def test_c6_channels_reads_no_readings(node, ctx):
    result = friendly.channels({}, ctx)
    assert result.ok, result.errors
    by = {c["channel"]: c["role"] for c in result.value["data"]["channels"]}
    assert by["T1"] == "fluid_temperature" and by["Old1"] is None
    assert node.signal_reads() == []
    assert node.calls and all(p.get("table") == "signal_catalogue" for _, p in node.calls)


def test_c6_channels_by_role_reads_no_readings(node, ctx):
    result = friendly.channels({"role": "fluid_temperature"}, ctx)
    assert result.ok, result.errors
    assert sorted(c["channel"] for c in result.value["data"]["channels"]) == ["T1", "T2"]
    missing = friendly.channels({"role": "line_presure"}, ctx)
    assert missing.errors == [f"no role 'line_presure' at {SITE}; did you mean line_pressure?"]
    assert node.signal_reads() == []
    assert all(verb == "data.aggregate" for verb, _ in node.calls)


# --------------------------------------------------------------------------- C7


class QueryCanceled(Exception):
    """Named as psycopg2 names the statement-timeout error."""


def test_c7_a_timed_out_data_verb_logs_a_warning_with_its_elapsed_time(monkeypatch, ctx, caplog):
    import sys
    import types

    from axiom.extensions.builtins.data_platform import _dsn

    class _Conn:
        def set_session(self, **kw):
            pass

        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def close(self):
            pass

    monkeypatch.setitem(sys.modules, "psycopg2", types.SimpleNamespace(connect=lambda *a, **k: _Conn()))
    monkeypatch.setattr(_dsn, "resolve_dsn", lambda *a, **k: "postgresql://example/none")
    monkeypatch.setattr(rt, "resolve_read_target", lambda: rt.ReadTarget("medallion"))
    monkeypatch.setattr(gold, "_GUARD", None)

    def slow(cur):
        raise QueryCanceled("canceling statement due to statement timeout")

    with caplog.at_level(logging.WARNING):
        result = gold._run({"table": "signals"}, ctx, slow, verb="data.channels", cost_class="lookup")
    assert not result.ok
    warned = [r for r in caplog.records if r.levelno == logging.WARNING and "timed out" in r.getMessage()]
    assert warned, caplog.text
    message = warned[0].getMessage()
    assert "data.channels" in message
    assert re.search(r"after \d+\.\d+ s", message)


def test_c7_freshness_logs_its_timeout_too(monkeypatch, ctx, caplog):
    from types import SimpleNamespace

    from axiom.extensions.builtins.data_platform.skills import ingest_freshness

    class _Conn:
        def execute(self, sql, params=None):
            raise QueryCanceled("canceling statement due to statement timeout")

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr("axiom.infra.db.engine_for", lambda ext: SimpleNamespace(connect=lambda: _Conn()))
    with caplog.at_level(logging.WARNING):
        result = ingest_freshness.run({}, ctx)
    assert not result.ok
    assert any("data.ingest_freshness" in r.getMessage() and "timed out" in r.getMessage()
               for r in caplog.records if r.levelno == logging.WARNING), caplog.text
