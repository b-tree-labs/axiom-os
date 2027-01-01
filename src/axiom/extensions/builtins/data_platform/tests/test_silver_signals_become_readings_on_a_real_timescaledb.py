# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""ADR-265 step 1 (#2137), the silver cutover, against a real TimescaleDB.

``silver.signals`` and ``silver.signal_uncertainty`` are hypertables written with
``INSERT ... ON CONFLICT``. The cutover renames them to ``silver.readings`` and
``silver.readings_uncertainty`` in one transaction and leaves a read-only view under
each old name for one release. Condition 4 on #2137: one migration, one transaction, and
a down-migration that restores the old name, tested.

The database here is built by the real DDL (``SILVER_DDL``, ``GOLD_SIGNALS_DDL``) and
converted by the real ``make_signals_time_partitioned``: hypertables, compressed chunks,
compression and retention jobs, gold views on top, and a read-only role holding grants.
A fake would answer none of what follows.

Skipped without Docker locally, failed without it on CI (``timescale_container``).
"""

from __future__ import annotations

import threading
import time
import uuid

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg2")

from axiom.extensions.builtins.data_platform.conformance import (  # noqa: E402
    GOLD_SIGNALS_DDL,
    SILVER_DDL,
    apply_conformance_ddl,
)
from axiom.extensions.builtins.data_platform.conformance.timeseries import (  # noqa: E402
    TimeseriesPolicy,
    make_signals_time_partitioned,
)
from axiom.extensions.builtins.data_platform.cutovers import silver_readings as cut  # noqa: E402

from . import timescale_container  # noqa: E402

pytestmark = pytest.mark.integration

OLD, NEW = "signals", "readings"
OLD_U, NEW_U = "signal_uncertainty", "readings_uncertainty"
READER = "cutover_reader"

#: A fixed window that spans compressed and uncompressed chunks.
WINDOW = ("2026-03-11 06:00+00", "2026-03-13 18:00+00")


@pytest.fixture(scope="module")
def server():
    name, url = timescale_container.start()
    yield url
    timescale_container.stop(name)


@pytest.fixture
def url(server, monkeypatch):
    """A fresh, seeded database per test, and the opt-in set."""
    dbname = f"cut_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(server, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{dbname}"')
    dsn = server.rsplit("/", 1)[0] + f"/{dbname}"
    _seed(dsn)
    monkeypatch.setenv(cut.OPT_IN_ENV, cut.OPT_IN_VALUE)
    return dsn


def _seed(dsn: str) -> None:
    with psycopg.connect(dsn, autocommit=True) as conn:
        with conn.cursor() as c:
            apply_conformance_ddl(c, SILVER_DDL)
        make_signals_time_partitioned(
            conn, TimeseriesPolicy(chunk_days=1, compress_after_days=2, retain_days=3650)
        )
        with conn.cursor() as c:
            apply_conformance_ddl(c, GOLD_SIGNALS_DDL)
            c.execute(
                """INSERT INTO silver.signals
                     (site, feed, channel, ts, value, unit, schema_ref, row_hash, uncertainty)
                   SELECT 'site-a', 'loop.main', ch, g, extract(epoch FROM g) / 3600 + i, 'degC',
                          'x/v1', ch || g::text, 0.5
                   FROM generate_series('2026-03-10'::timestamptz, '2026-03-14 23:00'::timestamptz,
                                        interval '1 hour') AS g,
                        unnest(ARRAY['T1', 'T2', 'P1']) WITH ORDINALITY AS u(ch, i)"""
            )
            c.execute(
                """INSERT INTO silver.signal_uncertainty (row_hash, channel, ts, symbol, coefficient, independent)
                   SELECT row_hash, channel, ts, 'site-a:tc:cal', 0.25, false
                   FROM silver.signals WHERE channel = 'T1'"""
            )
            # The contract compresses readings; the uncertainty companion is retained, not compressed.
            c.execute(
                "SELECT compress_chunk(ch) FROM show_chunks('silver.signals', "
                "older_than => '2026-03-12'::timestamptz) AS ch"
            )
            c.execute(
                f"DO $$ BEGIN CREATE ROLE {READER}; EXCEPTION WHEN duplicate_object THEN NULL; END $$"
            )
            c.execute(f"GRANT USAGE ON SCHEMA silver, gold TO {READER}")
            c.execute(f"GRANT SELECT ON silver.{OLD}, silver.{OLD_U} TO {READER}")


# --- what is compared -------------------------------------------------------------


def _rows(c, table: str) -> tuple:
    """Row count and a checksum over every row's text, in key order."""
    key = "row_hash, channel, ts" + (", symbol" if "uncertainty" in table else "")
    c.execute(
        f"SELECT count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY {key}), '')) "  # noqa: S608
        f"FROM silver.{table} t"
    )
    return c.fetchone()


def _window(c, table: str) -> list:
    c.execute(
        f"SELECT * FROM silver.{table} WHERE ts >= %s AND ts < %s "  # noqa: S608
        "ORDER BY row_hash, channel, ts",
        WINDOW,
    )
    return c.fetchall()


def _snapshot(c, table: str) -> dict:
    """Everything about a table that the round trip must give back exactly."""
    out: dict = {}
    c.execute(
        "SELECT cl.oid::bigint, cl.relkind, pg_get_userbyid(cl.relowner), cl.relacl::text, "
        "obj_description(cl.oid, 'pg_class') "
        "FROM pg_class cl JOIN pg_namespace n ON n.oid = cl.relnamespace "
        "WHERE n.nspname = 'silver' AND cl.relname = %s",
        (table,),
    )
    out["class"] = c.fetchone()
    reg = f"silver.{table}"
    c.execute(
        "SELECT attname, format_type(atttypid, atttypmod), attnotnull, pg_get_expr(d.adbin, d.adrelid), "
        "col_description(a.attrelid, a.attnum) "
        "FROM pg_attribute a LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum "
        "WHERE a.attrelid = %s::regclass AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum",
        (reg,),
    )
    out["columns"] = c.fetchall()
    c.execute(
        "SELECT indexrelid::regclass::text, pg_get_indexdef(indexrelid) FROM pg_index "
        "WHERE indrelid = %s::regclass ORDER BY 1",
        (reg,),
    )
    out["indexes"] = c.fetchall()
    c.execute(
        "SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = %s::regclass ORDER BY 1",
        (reg,),
    )
    out["constraints"] = c.fetchall()
    c.execute(
        "SELECT tgname, pg_get_triggerdef(oid) FROM pg_trigger WHERE tgrelid = %s::regclass ORDER BY 1",
        (reg,),
    )
    out["triggers"] = c.fetchall()
    c.execute(
        "SELECT h.id, h.table_name, h.compression_state, d.column_name, d.interval_length "
        "FROM _timescaledb_catalog.hypertable h JOIN _timescaledb_catalog.dimension d "
        "ON d.hypertable_id = h.id WHERE h.schema_name = 'silver' AND h.table_name = %s",
        (table,),
    )
    out["hypertable"] = c.fetchall()
    c.execute(
        "SELECT attname, segmentby_column_index, orderby_column_index, orderby_asc "
        "FROM timescaledb_information.compression_settings "
        "WHERE hypertable_schema = 'silver' AND hypertable_name = %s ORDER BY attname",
        (table,),
    )
    out["compression"] = c.fetchall()
    c.execute(
        "SELECT job_id, proc_name, config::text FROM timescaledb_information.jobs "
        "WHERE hypertable_schema = 'silver' AND hypertable_name = %s ORDER BY job_id",
        (table,),
    )
    out["jobs"] = c.fetchall()
    c.execute(
        "SELECT chunk_name, range_start, is_compressed FROM timescaledb_information.chunks "
        "WHERE hypertable_schema = 'silver' AND hypertable_name = %s ORDER BY range_start",
        (table,),
    )
    out["chunks"] = c.fetchall()
    return out


def _schema(c) -> dict:
    """The silver and gold schemas as a whole: no leftover view, function or trigger."""
    c.execute(
        "SELECT n.nspname, cl.relname, cl.relkind FROM pg_class cl JOIN pg_namespace n "
        "ON n.oid = cl.relnamespace WHERE n.nspname IN ('silver', 'gold') ORDER BY 1, 2"
    )
    relations = c.fetchall()
    c.execute(
        "SELECT p.proname FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
        "WHERE n.nspname IN ('silver', 'gold') ORDER BY 1"
    )
    functions = c.fetchall()
    c.execute(
        "SELECT cl.relname, pg_get_viewdef(cl.oid) FROM pg_class cl JOIN pg_namespace n "
        "ON n.oid = cl.relnamespace WHERE n.nspname = 'gold' AND cl.relkind = 'v' ORDER BY 1"
    )
    views = c.fetchall()
    return {"relations": relations, "functions": functions, "gold_views": views}


def _gold_window(c) -> dict:
    out = {}
    for view in ("signals", "readings", "signals_latest", "readings_latest"):
        c.execute(
            f"SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')), count(*) "  # noqa: S608
            f"FROM gold.{view} t WHERE ts >= %s AND ts < %s",
            WINDOW,
        )
        out[view] = c.fetchone()
    for view in ("signals_uncertainty", "readings_uncertainty"):  # keyed by reading, no ts
        c.execute(
            f"SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')), count(*) "  # noqa: S608
            f"FROM gold.{view} t"
        )
        out[view] = c.fetchone()
    return out


def _state(dsn: str) -> dict:
    with psycopg.connect(dsn) as conn, conn.cursor() as c:
        return {
            OLD: _snapshot(c, OLD),
            OLD_U: _snapshot(c, OLD_U),
            "rows": _rows(c, OLD),
            "rows_u": _rows(c, OLD_U),
            "schema": _schema(c),
            "gold": _gold_window(c),
        }


def _renamed(rows: list, new: str, old: str) -> list:
    """Definitions name their table; read them back under the old name to compare.

    Index and constraint NAMES are not rewritten: the cutover keeps them on purpose.
    """
    return [
        tuple(
            v.replace(f" ON silver.{new} ", f" ON silver.{old} ") if isinstance(v, str) else v
            for v in row
        )
        for row in rows
    ]


def _relkind(c, name: str) -> str | None:
    c.execute(
        "SELECT cl.relkind FROM pg_class cl JOIN pg_namespace n ON n.oid = cl.relnamespace "
        "WHERE n.nspname = 'silver' AND cl.relname = %s",
        (name,),
    )
    row = c.fetchone()
    return row[0] if row else None


#: Every way a writer still on the old name could try to write.
OLD_NAME_WRITES = [
    """INSERT INTO silver.signals (site, feed, channel, ts, value, schema_ref, row_hash)
       VALUES ('site-a', 'loop.main', 'T9', '2026-03-12 01:00+00', 1, 'x/v1', 'new-row')""",
    """INSERT INTO silver.signals (site, feed, channel, ts, value, schema_ref, row_hash)
       VALUES ('site-a', 'loop.main', 'T1', '2026-03-12 01:00+00', 1, 'x/v1', 'T12026-03-12 01:00:00+00')
       ON CONFLICT (row_hash, channel, ts) DO UPDATE SET value = excluded.value""",
    """INSERT INTO silver.signals (site, feed, channel, ts, value, schema_ref, row_hash)
       VALUES ('site-a', 'loop.main', 'T9', '2026-03-12 01:00+00', 1, 'x/v1', 'new-row')
       ON CONFLICT DO NOTHING""",
    "UPDATE silver.signals SET value = -1 WHERE channel = 'T1'",
    "DELETE FROM silver.signals WHERE channel = 'T1'",
    """INSERT INTO silver.signal_uncertainty (row_hash, channel, ts, symbol, coefficient)
       VALUES ('x', 'T1', '2026-03-12 01:00+00', 's', 1)""",
    "UPDATE silver.signal_uncertainty SET coefficient = 9",
    "DELETE FROM silver.signal_uncertainty",
]


# --- the round trip ----------------------------------------------------------------


def test_up_down_up_keeps_every_row_and_restores_the_schema_exactly(url):
    before = _state(url)
    with psycopg.connect(url) as conn, conn.cursor() as c:
        window_before = _window(c, OLD)
        window_u_before = _window(c, OLD_U)
    assert before["rows"][0] == 3 * 5 * 24 and before["rows_u"][0] == 5 * 24
    assert any(compressed for *_, compressed in before[OLD]["chunks"])

    cut.upgrade(url)

    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as c:
        # The new names are the same tables: same OID, every row, every policy.
        assert _relkind(c, NEW) == "r" and _relkind(c, NEW_U) == "r"
        assert _relkind(c, OLD) == "v" and _relkind(c, OLD_U) == "v"
        after_new = _snapshot(c, NEW)
        after_new_u = _snapshot(c, NEW_U)
        assert after_new["class"][0] == before[OLD]["class"][0]
        assert after_new_u["class"][0] == before[OLD_U]["class"][0]
        assert _rows(c, NEW) == before["rows"]
        assert _rows(c, NEW_U) == before["rows_u"]
        for key in (
            "columns",
            "indexes",
            "constraints",
            "triggers",
            "compression",
            "jobs",
            "chunks",
        ):
            assert _renamed(after_new[key], NEW, OLD) == before[OLD][key], key
            assert _renamed(after_new_u[key], NEW_U, OLD_U) == before[OLD_U][key], key
        assert [r[1] for r in after_new["hypertable"]] == [NEW]
        assert [r[1] for r in after_new_u["hypertable"]] == [NEW_U]
        # Grants on the table survive the rename.
        assert after_new["class"][3] == before[OLD]["class"][3]

        # The old names are views that read identical rows for a fixed window.
        assert _window(c, OLD) == window_before
        assert _window(c, OLD_U) == window_u_before
        assert _rows(c, OLD) == before["rows"]
        assert _gold_window(c) == before["gold"]

        # Writes through the old name fail, every kind, and change nothing.
        for statement in OLD_NAME_WRITES:
            with pytest.raises(psycopg.Error):
                c.execute(statement)
        assert _rows(c, NEW) == before["rows"]
        assert _rows(c, NEW_U) == before["rows_u"]

    # The read-only role can still read under both names.
    reader = url.replace("postgres:" + timescale_container.PASSWORD, f"{READER}:x")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"ALTER ROLE {READER} LOGIN PASSWORD 'x'")
    with psycopg.connect(reader) as conn, conn.cursor() as c:
        for name in (OLD, NEW, OLD_U, NEW_U):
            c.execute(f"SELECT count(*) FROM silver.{name}")  # noqa: S608 - fixed names
            assert c.fetchone()[0] > 0
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(f"ALTER ROLE {READER} NOLOGIN PASSWORD NULL")

    assert cut.current(url) == cut.REVISION

    cut.downgrade(url)
    after_down = _state(url)
    assert after_down == before
    with psycopg.connect(url) as conn, conn.cursor() as c:
        assert _window(c, OLD) == window_before
        assert _relkind(c, NEW) is None and _relkind(c, NEW_U) is None
    assert cut.current(url) == ""

    cut.upgrade(url)
    with psycopg.connect(url) as conn, conn.cursor() as c:
        assert _rows(c, NEW) == before["rows"]
        assert _rows(c, NEW_U) == before["rows_u"]
        assert _window(c, OLD) == window_before
    assert cut.current(url) == cut.REVISION


def test_the_new_name_takes_on_conflict_writes_after_the_cutover(url):
    cut.upgrade(url)
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as c:
        c.execute(
            """INSERT INTO silver.readings (site, feed, channel, ts, value, schema_ref, row_hash)
               VALUES ('site-a', 'loop.main', 'T1', '2026-03-14 01:00+00', -7, 'x/v1',
                       'T12026-03-14 01:00:00+00')
               ON CONFLICT (row_hash, channel, ts) DO UPDATE SET value = excluded.value"""
        )
        c.execute("SELECT value FROM silver.signals WHERE row_hash = 'T12026-03-14 01:00:00+00'")
        assert c.fetchone() == (-7,)


def test_a_failed_cutover_changes_nothing(url):
    """One transaction: when any step fails, no rename is left behind."""
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(
            "CREATE TABLE silver.readings_uncertainty (x int)"
        )  # in the way of the second rename
    before = _state(url)
    with pytest.raises(Exception):  # noqa: B017, PT011 - the refusal is Alembic's wrapper of ours
        cut.upgrade(url)
    assert _state(url) == before
    assert cut.current(url) == ""


def test_it_gives_up_rather_than_queue_behind_a_long_reader(url, monkeypatch):
    """A pending exclusive lock blocks every reader behind it; it waits a bounded time."""
    monkeypatch.setenv(cut.LOCK_TIMEOUT_ENV, "1s")
    before = _state(url)
    with psycopg.connect(url) as holder:
        holder.execute("SELECT count(*) FROM silver.signals")  # holds ACCESS SHARE in an open txn
        started = time.monotonic()
        with pytest.raises(Exception, match="lock timeout"):  # noqa: B017, PT011
            cut.upgrade(url)
        assert time.monotonic() - started < 15
        holder.rollback()
    assert _state(url) == before


# --- a writer running ON CONFLICT while the cutover runs ----------------------------


def _waiting(dsn: str, mode: str) -> bool:
    with psycopg.connect(dsn, autocommit=True) as conn:
        row = conn.execute(
            "SELECT count(*) FROM pg_locks WHERE NOT granted AND mode = %s AND relation IS NOT NULL",
            (mode,),
        ).fetchone()
    return row[0] > 0


def _wait_until(predicate, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting")
        time.sleep(0.05)


def _batch(n: int, tag: str) -> list[tuple]:
    """New readings, plus one that collides with a seeded reading (the update path)."""
    rows = [
        (
            "site-a",
            "loop.main",
            "W1",
            f"2026-03-14 {i // 60:02d}:{i % 60:02d}+00",
            float(i),
            "x/v1",
            f"{tag}-{i}",
        )
        for i in range(n)
    ]
    rows.append(
        (
            "site-a",
            "loop.main",
            "T1",
            "2026-03-14 05:00+00",
            -42.0,
            "x/v1",
            "T12026-03-14 05:00:00+00",
        )
    )
    return rows


def _write(conn, table: str, rows: list[tuple]) -> None:
    with conn.cursor() as c:
        c.executemany(
            f"""INSERT INTO silver.{table} (site, feed, channel, ts, value, schema_ref, row_hash)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (row_hash, channel, ts) DO UPDATE SET value = excluded.value""",  # noqa: S608
            rows,
        )


def _writer_target(conn) -> str:
    """What a writer that knows both names picks: the table, wherever it now is."""
    kind = conn.execute(
        "SELECT cl.relkind FROM pg_class cl JOIN pg_namespace n ON n.oid = cl.relnamespace "
        "WHERE n.nspname = 'silver' AND cl.relname = 'readings'"
    ).fetchone()
    return NEW if kind and kind[0] == "r" else OLD


def _assert_landed_once(dsn: str, rows: list[tuple], before_rows: int) -> None:
    with psycopg.connect(dsn) as conn, conn.cursor() as c:
        c.execute("SELECT count(*) FROM silver.readings WHERE channel = 'W1'")
        assert c.fetchone()[0] == len(rows) - 1
        c.execute("SELECT value FROM silver.readings WHERE row_hash = 'T12026-03-14 05:00:00+00'")
        assert c.fetchone() == (-42.0,)
        c.execute("SELECT count(*) FROM silver.readings")
        assert c.fetchone()[0] == before_rows + len(rows) - 1


def test_a_writer_that_commits_first_is_carried_across_by_the_rename(url):
    rows = _batch(50, "early")
    before_rows = _state(url)["rows"][0]
    errors: list[BaseException] = []
    with psycopg.connect(url) as writer:
        _write(writer, OLD, rows)  # open transaction holding ROW EXCLUSIVE on silver.signals

        def migrate():
            try:
                cut.upgrade(url)
            except BaseException as exc:  # noqa: BLE001 - surfaced below
                errors.append(exc)

        t = threading.Thread(target=migrate)
        t.start()
        _wait_until(lambda: _waiting(url, "AccessExclusiveLock"))
        writer.commit()
        t.join(30)
    assert not t.is_alive() and not errors, errors
    _assert_landed_once(url, rows, before_rows)


def test_a_writer_queued_behind_the_cutover_is_refused_loudly_then_lands_on_the_new_name(url):
    rows = _batch(50, "late")
    before_rows = _state(url)["rows"][0]
    outcome: dict = {"refused": [], "wrote_to": None}
    migrate_errors: list[BaseException] = []

    with psycopg.connect(url) as blocker:
        blocker.execute("SELECT 1 FROM silver.signals LIMIT 1")  # ACCESS SHARE: the cutover queues

        def migrate():
            try:
                cut.upgrade(url)
            except BaseException as exc:  # noqa: BLE001
                migrate_errors.append(exc)

        m = threading.Thread(target=migrate)
        m.start()
        _wait_until(lambda: _waiting(url, "AccessExclusiveLock"))

        def write():
            for _ in range(5):
                with psycopg.connect(url) as conn:
                    target = _writer_target(conn)
                    try:
                        _write(conn, target, rows)
                        conn.commit()
                        outcome["wrote_to"] = target
                        return
                    except psycopg.Error as exc:
                        conn.rollback()
                        outcome["refused"].append((target, type(exc).__name__))

        w = threading.Thread(target=write)
        w.start()
        _wait_until(lambda: _waiting(url, "RowExclusiveLock"))  # queued behind the cutover
        blocker.rollback()
        m.join(30)
        w.join(30)

    assert not m.is_alive() and not w.is_alive()
    assert not migrate_errors, migrate_errors
    # The write that started on the old name was refused, not silently diverted or lost,
    # and the retry found the table under its new name.
    assert outcome["wrote_to"] == NEW, outcome
    assert [t for t, _ in outcome["refused"]] == [OLD], outcome
    _assert_landed_once(url, rows, before_rows)
