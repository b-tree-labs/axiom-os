# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``gold.signals_latest`` / ``gold.readings_latest`` probe each channel, they do not scan the feed.

The old views computed the newest row per channel with ``count(*) OVER (... ts)`` over all of
silver, which reads every row of a feed (77M to 116M rows on a production node: a 60 s timeout).
The new definition is a LATERAL probe over ``gold.signal_catalogue``: one backward index scan per
catalogued (site, feed, channel), then the rows sharing that newest instant for the tie-break and
the ``ts_ambiguous`` flag.

Acceptance rows (the answer must equal the old view's, plus the one stated difference):

- L1  same rows and same columns as the old view: ties, several source classes, empty feed.
- L2  a tie at the newest instant: ``row_hash`` DESC wins and ``ts_ambiguous`` is true; an older
      tie does not set the flag.
- L3  a channel the catalogue does not list is not listed (the one behaviour change); a
      catalogue rebuild lists it.
- L4  holds on a plain table, on a hypertable, and on the post-cutover name (silver.readings
      with a compat view under the old name).
- L5  the plan never scans the feed: no sequential scan, and buffers stay far below the table.
- L6  applying the gold DDL alone creates the catalogue the view reads (no ordering trap).
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("psycopg")

import psycopg  # noqa: E402

from axiom.extensions.builtins.data_platform.conformance import (  # noqa: E402
    GOLD_SIGNALS_DDL,
    SILVER_DDL,
    apply_conformance_ddl,
    catalogue,
    latest_view_ddl,
)

from . import timescale_container  # noqa: E402

pytestmark = pytest.mark.integration

#: The definition this PR replaces, kept verbatim as the oracle.
OLD_VIEW = """CREATE VIEW ref.old_latest AS
   SELECT DISTINCT ON (site, feed, channel)
          site, feed, channel, ts, value, unit, quality, source_class, model_ref, basis,
          role, uncertainty, derivation, row_hash,
          count(*) OVER (PARTITION BY site, feed, channel, ts) > 1 AS ts_ambiguous,
          quality_reason
   FROM {table}
   ORDER BY site, feed, channel, ts DESC, row_hash DESC"""

_INSERT = (
    "INSERT INTO silver.signals (site, feed, channel, ts, value, unit, source_class,"
    " schema_ref, row_hash) VALUES (%s, %s, %s, %s, %s, 'u', %s, 'x/v1', %s)"
)

ROWS = [
    # A: two source classes tie at the newest instant; row_hash 'a-9' beats 'a-1'.
    ("s", "f", "A", "2026-03-01 00:00+00", 1, "measured", "a-0"),
    ("s", "f", "A", "2026-03-02 00:00+00", 2, "measured", "a-1"),
    ("s", "f", "A", "2026-03-02 00:00+00", 3, "modelled", "a-9"),
    # B: an OLDER tie only; the newest instant is unique, so not ambiguous.
    ("s", "f", "B", "2026-03-01 00:00+00", 1, "measured", "b-1"),
    ("s", "f", "B", "2026-03-01 00:00+00", 2, "modelled", "b-2"),
    ("s", "f", "B", "2026-03-03 00:00+00", 5, "measured", "b-0"),
    # C: a channel conform never recorded in the catalogue.
    ("s", "f", "C", "2026-03-01 00:00+00", 7, "measured", "c-1"),
    # D: classes at different instants; the newest wins whatever its class.
    ("s", "g", "D", "2026-03-01 00:00+00", 1, "modelled", "d-1"),
    ("s", "g", "D", "2026-03-05 00:00+00", 4, "measured", "d-2"),
    # Same channel name on another site stays its own channel.
    ("t", "f", "A", "2026-03-09 00:00+00", 8, "measured", "ta-1"),
]


def _make_hypertable(c):
    # The companion's foreign key needs the old key; a hypertable's key carries ts (the real
    # conversion drops it too). The gold views only need the companion to exist, so stand it up bare.
    c.execute("DROP TABLE IF EXISTS silver.signal_uncertainty CASCADE")
    c.execute(
        "CREATE TABLE silver.signal_uncertainty (row_hash text, channel text, symbol text,"
        " coefficient double precision, independent boolean)"
    )
    c.execute("ALTER TABLE silver.signals DROP CONSTRAINT signals_pkey")
    c.execute("ALTER TABLE silver.signals ADD PRIMARY KEY (row_hash, channel, ts)")
    c.execute("SELECT create_hypertable('silver.signals', 'ts', migrate_data => true)")


def _cut_over_name(c):
    """The #2449 end state: the table is silver.readings, the old name is a view."""
    c.execute("ALTER TABLE silver.signals RENAME TO readings")
    c.execute("CREATE VIEW silver.signals AS SELECT * FROM silver.readings")


@pytest.fixture(scope="module")
def conn():
    name, url = timescale_container.start()
    with psycopg.connect(url, autocommit=True) as c:
        yield c
    timescale_container.stop(name)


@pytest.fixture(params=["plain", "hypertable", "cutover"])
def node(request, conn):
    """A fresh silver and gold in the requested physical shape, with ROWS in it."""
    with conn.cursor() as c:
        c.execute("DROP SCHEMA IF EXISTS gold CASCADE")
        c.execute("DROP SCHEMA IF EXISTS silver CASCADE")
        c.execute("DROP SCHEMA IF EXISTS ref CASCADE")
        c.execute("CREATE SCHEMA ref")
        apply_conformance_ddl(c, SILVER_DDL)
        if request.param == "hypertable":
            _make_hypertable(c)
        for row in ROWS:
            c.execute(_INSERT, row)
        if request.param == "cutover":
            _cut_over_name(c)
        apply_conformance_ddl(c, GOLD_SIGNALS_DDL)
        catalogue.rebuild(c, "s")
        catalogue.rebuild(c, "t")
        table = "silver.readings" if request.param == "cutover" else "silver.signals"
        c.execute(OLD_VIEW.format(table=table))
    return request.param, table


def _rows(conn, sql):
    with conn.cursor() as c:
        c.execute(sql)
        cols = [d.name for d in c.description]
        return cols, sorted(c.fetchall(), key=lambda r: (r[0], r[1], r[2]))


def test_L1_the_new_view_equals_the_old_one(conn, node):
    """Every catalogued channel: same columns, same order, same values."""
    _, table = node
    old_cols, old = _rows(conn, "SELECT * FROM ref.old_latest")
    for view in ("gold.signals_latest", "gold.readings_latest"):
        cols, new = _rows(conn, f"SELECT * FROM {view}")
        assert cols == old_cols
        assert new == old


def test_L1_a_view_built_on_the_new_table_name_answers_the_same(conn, node):
    _, table = node
    with conn.cursor() as c:
        c.execute(latest_view_ddl("ref.probe_latest", table))
    _, old = _rows(conn, "SELECT * FROM ref.old_latest")
    _, new = _rows(conn, "SELECT * FROM ref.probe_latest")
    assert new == old


def test_L2_a_tie_at_the_newest_instant_is_broken_by_row_hash_and_flagged(conn, node):
    _, got = _rows(
        conn,
        "SELECT channel, row_hash, value, ts_ambiguous FROM gold.signals_latest WHERE site='s'",
    )
    by = {r[0] + ("" if r[0] != "D" else ""): r for r in got}
    assert by["A"][1:] == ("a-9", 3.0, True)


def test_L2_an_older_tie_does_not_make_the_current_value_ambiguous(conn, node):
    with conn.cursor() as c:
        c.execute("SELECT row_hash, ts_ambiguous FROM gold.signals_latest WHERE channel='B'")
        assert c.fetchall() == [("b-0", False)]


def test_L2_the_newest_row_wins_across_source_classes(conn, node):
    with conn.cursor() as c:
        c.execute("SELECT row_hash, source_class FROM gold.signals_latest WHERE channel='D'")
        assert c.fetchall() == [("d-2", "measured")]


def test_L3_a_channel_missing_from_the_catalogue_is_not_listed_until_rebuilt(conn, node):
    with conn.cursor() as c:
        c.execute("DELETE FROM gold.signal_catalogue WHERE channel = 'C'")
        c.execute("SELECT count(*) FROM gold.signals_latest WHERE channel = 'C'")
        assert c.fetchone() == (0,)
        c.execute("SELECT count(*) FROM ref.old_latest WHERE channel = 'C'")
        assert c.fetchone() == (1,)  # the one stated difference
        catalogue.rebuild(c, "s")
        c.execute("SELECT row_hash FROM gold.signals_latest WHERE channel = 'C'")
        assert c.fetchall() == [("c-1",)]


def test_L1_an_empty_feed_lists_nothing(conn, node):
    with conn.cursor() as c:
        c.execute(
            "INSERT INTO gold.signal_catalogue (site, feed, channel) VALUES ('s', 'empty', 'Z')"
        )
        c.execute("SELECT count(*) FROM gold.signals_latest WHERE feed = 'empty'")
        assert c.fetchone() == (0,)
        c.execute("SELECT count(*) FROM gold.signals_latest")
        assert c.fetchone()[0] == 5  # A, B, D on site s plus C; A on site t


def test_L6_gold_ddl_alone_creates_the_catalogue_the_view_reads(conn):
    # The views read silver, so silver is a precondition. Stand it up here rather than inherit it
    # from whichever test ran before on this worker: under ``-n auto`` this test can be the first
    # on a fresh container. The ordering trap L6 guards is inside the gold DDL (catalogue, then
    # the views that probe it), and gold is still applied alone, with no catalogue beforehand.
    with conn.cursor() as c:
        c.execute("DROP SCHEMA IF EXISTS gold CASCADE")
        c.execute("DROP SCHEMA IF EXISTS silver CASCADE")
        apply_conformance_ddl(c, SILVER_DDL)
        apply_conformance_ddl(c, GOLD_SIGNALS_DDL)
        c.execute("SELECT to_regclass('gold.signal_catalogue') IS NOT NULL")
        assert c.fetchone() == (True,)
        c.execute("SELECT count(*) FROM gold.signals_latest")
        assert c.fetchone() == (0,)


def _plan_nodes(plan):
    yield plan
    for child in plan.get("Plans", ()):
        yield from _plan_nodes(child)


@pytest.fixture(params=["plain", "hypertable"])
def big(request, conn):
    """200k rows over four channels, so a scan of the feed is visibly different from a probe."""
    with conn.cursor() as c:
        c.execute("DROP SCHEMA IF EXISTS gold CASCADE")
        c.execute("DROP SCHEMA IF EXISTS silver CASCADE")
        apply_conformance_ddl(c, SILVER_DDL)
        if request.param == "hypertable":
            _make_hypertable(c)
        c.execute(
            """INSERT INTO silver.signals (site, feed, channel, ts, value, schema_ref, row_hash)
               SELECT 's', 'f', 'c' || ch, '2026-01-01'::timestamptz + g * interval '1 minute',
                      g, 'x/v1', ch || '-' || g
                 FROM generate_series(1, 50000) g, generate_series(1, 4) ch"""
        )
        apply_conformance_ddl(c, GOLD_SIGNALS_DDL)
        catalogue.rebuild(c, "s")
        c.execute("ANALYZE silver.signals")
        c.execute("ANALYZE gold.signal_catalogue")
    return request.param


@pytest.mark.parametrize("view", ["gold.signals_latest", "gold.readings_latest"])
def test_L5_the_plan_does_not_scan_the_feed(conn, big, view):
    with conn.cursor() as c:
        c.execute(f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) SELECT * FROM {view}")  # noqa: S608
        doc = c.fetchone()[0]
        doc = doc if isinstance(doc, list) else json.loads(doc)
        plan = doc[0]["Plan"]
        c.execute("SELECT count(*) FROM gold.signals_latest")
        assert c.fetchone() == (4,)
        c.execute("SELECT pg_relation_size('silver.signals') / 8192")
        pages = c.fetchone()[0] if big == "plain" else 1000
    # The catalogue is a few rows and is rightly read in full; the feed never is.
    scans = [
        (n["Node Type"], n.get("Relation Name"))
        for n in _plan_nodes(plan)
        if "Scan" in n["Node Type"] and n.get("Relation Name") != "signal_catalogue"
    ]
    assert not any(t in ("Seq Scan", "Bitmap Heap Scan") for t, _ in scans), scans
    touched = plan.get("Shared Hit Blocks", 0) + plan.get("Shared Read Blocks", 0)
    assert touched < pages / 10, (touched, pages)
