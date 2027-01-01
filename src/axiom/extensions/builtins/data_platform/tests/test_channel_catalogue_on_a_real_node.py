# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""#2683 against a real Postgres: freshness and roles from the catalogue, and the upgrade path.

A throwaway container, never a developer's database. The node starts on the shape before this
change (the old freshness view over the readings, a catalogue without role, model_ref or
self-test), is upgraded by applying the new DDL, and is backfilled the way a conform pass does.

- R1  the new DDL replaces the deployed freshness view in place (same columns and types).
- R2  freshness from the catalogue equals the old view's answer on the same rows.
- R3  the backfill fills role, model_ref and self-test from each channel's newest reading,
      and a second backfill changes nothing.
- R4  the plan for freshness and for the role list never touches the readings table.
- R5  ``data.roles`` answers from the catalogue and holds a self-test channel out.
"""

from __future__ import annotations

import logging

import pytest

pytest.importorskip("psycopg")
pytest.importorskip("psycopg2")

import psycopg  # noqa: E402

from axiom.extensions.builtins.data_platform import read_target as rt  # noqa: E402
from axiom.extensions.builtins.data_platform.conformance import (  # noqa: E402
    GOLD_SIGNALS_DDL,
    SILVER_DDL,
    apply_conformance_ddl,
    catalogue,
)
from axiom.extensions.builtins.data_platform.skills import gold  # noqa: E402
from axiom.infra.skills import SkillContext, SkillRegistry  # noqa: E402

from . import timescale_container  # noqa: E402

pytestmark = pytest.mark.integration

#: The definition this change replaces, verbatim: the oracle and the deployed starting point.
OLD_FRESHNESS = """CREATE OR REPLACE VIEW gold.ingest_freshness AS
       SELECT site, feed,
              count(*)                AS points,
              count(DISTINCT channel) AS channels,
              min(ts)                 AS first_ts,
              max(ts)                 AS last_ts,
              now() - max(ts)         AS lag,
              CASE WHEN count(*) > 1
                   THEN (max(ts) - min(ts)) / (count(*) - 1)
                   ELSE NULL END      AS typical_gap,
              max(model_ref)          AS model_ref
       FROM silver.signals
       GROUP BY site, feed"""

_COLUMNS = "site, feed, points, channels, first_ts, last_ts, typical_gap, model_ref"


def _seed(cur) -> None:
    for site, feed, channel, role, model_ref, basis, start in (
        ("s1", "main", "A", "flow_rate", "m/1", "live", "2026-03-01"),
        ("s1", "main", "B", None, None, "live", "2026-03-02"),
        ("s1", "aux", "C", "level", None, "live", "2026-03-03"),
        ("s2", "main", "A", "flow_rate", "m/2", "live", "2026-03-04"),
        ("s2", "probe", "Z", "flow_rate", None, "selftest", "2026-03-05"),
    ):
        cur.execute(
            """INSERT INTO silver.signals (site, feed, channel, ts, value, unit, schema_ref, row_hash,
                                           role, model_ref, basis)
               SELECT %s, %s, %s, g, 1.0, 'u', 'x/v1', %s || g::text,
                      -- the oldest readings predate the channel map: no role on them
                      CASE WHEN g < %s::timestamptz + interval '1 hour' THEN NULL ELSE %s END, %s, %s
                 FROM generate_series(%s::timestamptz, %s::timestamptz + interval '1 day',
                                      interval '10 min') AS g""",
            (site, feed, channel, f"{site}{feed}{channel}", start, role, model_ref, basis, start, start),
        )


@pytest.fixture(scope="module")
def dsn():
    name, url = timescale_container.start()
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        apply_conformance_ddl(cur, SILVER_DDL + GOLD_SIGNALS_DDL)
        catalogue.ensure_schema(cur)
        _seed(cur)
        # The deployed shape before this change: the old view over the readings, and a
        # catalogue built before it carried role, model_ref and self-test.
        for site in ("s1", "s2"):
            catalogue.rebuild(cur, site)
        cur.execute("UPDATE gold.signal_catalogue SET role = NULL, model_ref = NULL, selftest = NULL")
        # The old view has fewer columns than the current one, and a view cannot lose columns in
        # place, so it is put back the way a node built it: dropped (with gold.ingest_stale over
        # it) and created anew. The upgrade below recreates both.
        cur.execute("DROP VIEW gold.ingest_freshness CASCADE")
        cur.execute(OLD_FRESHNESS)
        cur.execute(f"SELECT {_COLUMNS} FROM gold.ingest_freshness ORDER BY site, feed")
        old = cur.fetchall()
        # R1: the upgrade, as a deploy applies it.
        apply_conformance_ddl(cur, SILVER_DDL + GOLD_SIGNALS_DDL)
    yield url, old
    timescale_container.stop(name)


def test_r1_r2_freshness_from_the_catalogue_equals_the_old_view(dsn):
    url, old = dsn
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_get_viewdef('gold.ingest_freshness'::regclass)")
        assert "signal_catalogue" in cur.fetchone()[0]
        cur.execute(f"SELECT {_COLUMNS} FROM gold.ingest_freshness ORDER BY site, feed")
        new = cur.fetchall()
    # model_ref is filled by the backfill, so compare it after; everything else now.
    assert [r[:-1] for r in new] == [r[:-1] for r in old]


def test_r3_the_backfill_fills_each_channel_from_its_newest_reading_once(dsn):
    url, old = dsn
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        assert catalogue.backfill(cur) == 5
        cur.execute("SELECT site, feed, channel, role, model_ref, selftest FROM gold.signal_catalogue"
                    " ORDER BY 1, 2, 3")
        assert cur.fetchall() == [
            ("s1", "aux", "C", "level", None, False),
            ("s1", "main", "A", "flow_rate", "m/1", False),
            ("s1", "main", "B", None, None, False),
            ("s2", "main", "A", "flow_rate", "m/2", False),
            ("s2", "probe", "Z", "flow_rate", None, True),
        ]
        assert catalogue.backfill(cur) == 0
        cur.execute(f"SELECT {_COLUMNS} FROM gold.ingest_freshness ORDER BY site, feed")
        assert cur.fetchall() == old


@pytest.mark.parametrize("query", [
    "SELECT * FROM gold.ingest_freshness",
    "SELECT role, site, unit, sum(rows) FROM gold.signal_catalogue WHERE role IS NOT NULL GROUP BY 1, 2, 3",
])
def test_r4_the_plan_never_touches_the_readings(dsn, query):
    url, _ = dsn
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(f"EXPLAIN (FORMAT TEXT) {query}")
        plan = "\n".join(r[0] for r in cur.fetchall())
    assert "signal_catalogue" in plan
    assert "signals " not in plan.replace("signal_catalogue", "") and " readings" not in plan, plan


def test_r5_roles_from_the_catalogue_hold_a_selftest_out(dsn, monkeypatch, tmp_path):
    url, _ = dsn
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        catalogue.backfill(cur)
    monkeypatch.setenv("DP1_RAG_DSN", url)
    monkeypatch.setattr(gold, "_GUARD", None)
    monkeypatch.setattr(rt, "resolve_read_target", lambda: rt.ReadTarget("medallion"))
    ctx = SkillContext(registry=SkillRegistry(), state_dir=tmp_path, logger=logging.getLogger("t"),
                       surface="cli")
    result = gold.roles({}, ctx)
    assert result.ok, result.errors
    by = {r["role"]: r for r in result.value["data"]["roles"]}
    assert by["flow_rate"]["sites"] == ["s1", "s2"]
    assert by["flow_rate"]["rows"] == 2 * 145  # each channel's readings, the self-test held out
    assert by["level"]["sites"] == ["s1"]
    everything = gold.roles({"include_synthetic": True}, ctx)
    assert {r["role"]: r["rows"] for r in everything.value["data"]["roles"]}["flow_rate"] == 3 * 145
