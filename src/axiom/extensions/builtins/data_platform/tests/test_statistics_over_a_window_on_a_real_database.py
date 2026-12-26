# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The read behind ``data.stats`` on a real database: valid SQL, the right rows, and an index plan.

WS-10's other half. The unit test inspects the generated query with a recording cursor, which
accepts SQL Postgres would refuse. Here the same function runs against gold over a real silver:
it returns the readings of the named channels in the span with their declared sources, and its
plan reads the readings through an index, never a sequential scan.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

pytest.importorskip("psycopg")

import psycopg  # noqa: E402

from axiom.extensions.builtins.data_platform import gold_query as gq  # noqa: E402
from axiom.extensions.builtins.data_platform.conformance import (  # noqa: E402
    GOLD_SIGNALS_DDL,
    SILVER_DDL,
    apply_conformance_ddl,
)
from axiom.infra.site_authority import ReadScope  # noqa: E402

from . import timescale_container  # noqa: E402

pytestmark = pytest.mark.integration

T0 = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def cur():
    name, url = timescale_container.start()
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as c:
        apply_conformance_ddl(c, SILVER_DDL)
        apply_conformance_ddl(c, GOLD_SIGNALS_DDL)
        c.execute(
            "INSERT INTO silver.signals (site, feed, channel, ts, value, unit, source_class, schema_ref,"
            " row_hash, uncertainty, derivation)"
            " SELECT s.site, 'loop.main', ch, %s::timestamptz + (i || ' seconds')::interval, 20 + i * 0.5,"
            "        'degC', 'measured', 'x/v1', s.site || ch || i, 0.3, 'raw'"
            " FROM generate_series(0, 5999) i, unnest(ARRAY['T1','T2','Other']) ch,"
            "      unnest(ARRAY['site-a','site-b']) AS s(site)", [T0])
        c.execute(
            "INSERT INTO silver.signal_uncertainty (row_hash, channel, symbol, coefficient, independent)"
            " SELECT 'site-aT1' || i, 'T1', 'example:bath-a:offset', 0.5, false FROM generate_series(0, 59) i")
        c.execute("ANALYZE silver.signals")
        yield c
    timescale_container.stop(name)


def _read(cur, **over):
    kwargs = {"feeds": ["loop.main"], "channels": ["T1", "T2"], "start": T0,
              "end": T0 + timedelta(seconds=60), "limit": 1000, "site_scope": ReadScope(asked="site-a"), **over}
    return gq.window_readings(cur, **kwargs)


def test_ws_10_the_read_returns_the_spans_readings_with_their_declared_sources(cur):
    read = _read(cur)
    rows = read["readings"]
    assert len(rows) == 120 and {r["channel"] for r in rows} == {"T1", "T2"}
    assert all(T0 <= r["ts"] < T0 + timedelta(seconds=60) for r in rows)
    assert {r["derivation"] for r in rows} == {"raw"} and {r["uncertainty"] for r in rows} == {0.3}
    keys = {r["key"] for r in rows if r["channel"] == "T1"}
    assert len(read["terms"]) == 60 and {t["key"] for t in read["terms"]} == keys
    assert read["source"] == "gold.signals"
    # One more than the limit comes back, so the caller can refuse instead of cutting short.
    assert len(_read(cur, limit=50)["readings"]) == 51


def test_ws_10_the_plan_reads_the_readings_through_an_index(cur):
    seen: list[tuple[str, list]] = []

    class Recording:
        def execute(self, sql, params=None):
            seen.append((sql, list(params or [])))
            return cur.execute(sql, params)

        def fetchall(self):
            return cur.fetchall()

        def fetchone(self):
            return cur.fetchone()

    _read(Recording())
    sql, params = next((s, p) for s, p in seen if 'FROM "gold"."signals"' in s and "LIMIT" in s)
    cur.execute("EXPLAIN " + sql, params)
    plan = "\n".join(r[0] for r in cur.fetchall())
    assert "Index" in plan and "Seq Scan" not in plan, plan
