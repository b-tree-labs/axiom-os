# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The same release writes readings before the ADR-265 rename and after it (option 2, 2026-12-04).

The cutover is: stop the writers, run the rename, restart them. A restarted writer (a fresh
process, here: the names forgotten) asks the database and writes ``silver.readings``. A writer
left running keeps the old name, and the view under it refuses the write by name.

Against a real TimescaleDB, seeded by the real DDL and renamed by the real cutover.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

psycopg = pytest.importorskip("psycopg")
pytest.importorskip("psycopg2")

from axiom.extensions.builtins.data_platform import silver_names  # noqa: E402
from axiom.extensions.builtins.data_platform.conformance import pg_upsert  # noqa: E402
from axiom.extensions.builtins.data_platform.cutovers import silver_readings as cut  # noqa: E402

from .test_silver_signals_become_readings_on_a_real_timescaledb import server, url  # noqa: E402,F401

pytestmark = pytest.mark.integration


def _row(ch: str, hour: int) -> dict:
    ts = datetime(2026, 3, 20, hour, tzinfo=UTC)
    return {
        "site": "site-a",
        "feed": "loop.main",
        "channel": ch,
        "ts": ts,
        "value": float(hour),
        "unit": "degC",
        "schema_ref": "x/v1",
        "row_hash": f"{ch}-{ts.isoformat()}",
        "uncertainty_terms": {"site-a:tc:cal": 0.25},
    }


def _write(dsn: str, row: dict) -> None:
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        pg_upsert(cur)(row)


def _count(dsn: str, table: str, row_hash: str) -> int:
    with psycopg.connect(dsn) as conn:
        return conn.execute(
            f"SELECT count(*) FROM silver.{table} WHERE row_hash = %s",  # noqa: S608
            (row_hash,),
        ).fetchone()[0]


@pytest.fixture(autouse=True)
def _fresh_names():
    silver_names.forget()
    yield
    silver_names.forget()


def test_a_restarted_writer_writes_the_renamed_table(url):  # noqa: F811
    before = _row("T9", 1)
    _write(url, before)
    assert _count(url, "signals", before["row_hash"]) == 1

    cut.upgrade(url)  # forgets the names in this process, as a restart would

    after = _row("T9", 2)
    _write(url, after)
    assert _count(url, "readings", after["row_hash"]) == 1
    assert _count(url, "readings_uncertainty", after["row_hash"]) == 1
    with psycopg.connect(url) as conn:
        assert conn.execute(
            "SELECT relkind FROM pg_class WHERE oid = 'silver.signals'::regclass"
        ).fetchone()[0] == "v"


def test_a_writer_left_running_through_the_rename_fails_loudly(url):  # noqa: F811
    _write(url, _row("T8", 1))
    cut.upgrade(url)
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        # A process that started before the rename still holds the old answer.
        silver_names._known[silver_names._database(cur)] = silver_names.BEFORE
        with pytest.raises(psycopg.Error):
            pg_upsert(cur)(_row("T8", 2))
    assert _count(url, "readings", _row("T8", 2)["row_hash"]) == 0


def test_after_the_rename_the_batched_writer_and_the_storage_contract_follow(url):  # noqa: F811
    from axiom.extensions.builtins.data_platform.conformance import pg_upsert_batched
    from axiom.extensions.builtins.data_platform.conformance.timeseries import (
        TimeseriesPolicy,
        ensure_readings_storage,
        is_time_partitioned,
    )

    cut.upgrade(url)
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        assert is_time_partitioned(cur)
        write = pg_upsert_batched(cur, size=2)
        rows = [_row("T7", h) for h in (3, 4, 5)]
        for r in rows:
            write(r)
        write.flush()
    assert sum(_count(url, "readings", r["row_hash"]) for r in rows) == 3
    with psycopg.connect(url, autocommit=True) as conn:
        notes = ensure_readings_storage(
            conn, TimeseriesPolicy(chunk_days=1, compress_after_days=2, retain_days=3650)
        )
        assert not any("populated plain table" in n for n in notes), notes
        jobs = conn.execute(
            "SELECT proc_name FROM timescaledb_information.jobs "
            "WHERE hypertable_schema = 'silver' AND hypertable_name = 'readings' ORDER BY 1"
        ).fetchall()
    assert ("policy_compression",) in jobs
