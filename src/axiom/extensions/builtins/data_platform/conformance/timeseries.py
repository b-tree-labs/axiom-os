# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Make ``silver.signals`` a compressed, retained TimescaleDB hypertable.

Opt-in, for a node whose database has TimescaleDB (a producing site's local
medallion, ADR-180). A node that never calls this keeps the plain table and is
unaffected: the conform upsert detects which layout it is writing to.

Why the unique key changes. The plain table's key is ``(row_hash, channel)``.
TimescaleDB requires the partitioning column in every unique index, so the key
becomes ``(row_hash, channel, ts)``. That changes nothing about what is unique:
``row_hash`` hashes the whole bronze row, ``ts`` included, so one ``row_hash``
has one ``ts``. ``silver.signal_uncertainty`` gains ``ts`` so its foreign key
still points at exactly one reading.

Measured on a real one-day export (718,708 readings, 94 channels), 2026-10-08:

=========================  ================
layout                     bytes per reading
=========================  ================
plain table                501
hypertable, uncompressed   553
hypertable, compressed     77
=========================  ================

Compression segments by ``(site, feed, channel)`` and orders by ``ts``
descending, which is how readings are queried: one channel over a time window.
The compression settings and the policies are the generic time-series contract
(:mod:`..timeseries.contract`, ADR-189); only the key rewrite and the companion
table are silver's own.
"""

from __future__ import annotations

from .. import silver_names
from ..silver_names import bind as _silver_bind
from dataclasses import dataclass
from datetime import timedelta

from ..silver_names import (
    SILVER_READING_TERMS,
    SILVER_READINGS,
    SILVER_READINGS_NAME,
    SILVER_SCHEMA,
)
from ..timeseries.contract import TimeseriesContract
from ..timeseries.contract import apply as apply_contract


@dataclass(frozen=True)
class TimeseriesPolicy:
    #: Chunks are this many days wide.
    chunk_days: int = 1
    #: A chunk is compressed once its newest reading is this many days old.
    #: Seven, not two: longer than the longest normal conform delay (a
    #: producer's backlog after an outage, a weekend without a pass, the
    #: platform-wide contract default), so writes rarely land in a
    #: compressed chunk, which TimescaleDB accepts but at a cost.
    compress_after_days: int = 7
    #: Readings older than this many days are dropped. ``None`` keeps everything,
    #: which is the default: deleting a site's history is never implicit.
    retain_days: int | None = None


def is_time_partitioned(cur) -> bool:
    """True when ``silver.signals`` is a TimescaleDB hypertable."""
    try:
        cur.execute(
            _silver_bind(cur, "SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")
        )
        if cur.fetchone() is None:
            return False
        cur.execute(
            _silver_bind(cur, "SELECT 1 FROM timescaledb_information.hypertables "
            f"WHERE hypertable_schema = 'silver' AND hypertable_name = '{SILVER_READINGS_NAME}'")
        )
        return cur.fetchone() is not None
    except Exception:  # noqa: BLE001 - an unreadable catalogue means "plain"
        return False


def _has_table(conn, schema: str, table: str) -> bool:
    return conn.execute(
        _silver_bind(conn, "SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s"),
        (schema, table),
    ).fetchone() is not None


def make_signals_time_partitioned(conn, policy: TimeseriesPolicy) -> list[str]:
    """Convert ``silver.signals`` in place and install the policy. Idempotent.

    ``conn`` must be in autocommit mode (TimescaleDB policy calls cannot run
    inside a caller's transaction). Existing rows are kept. Returns the steps
    it actually took, for the caller to report.
    """
    steps: list[str] = []
    conn.execute(_silver_bind(conn, "CREATE EXTENSION IF NOT EXISTS timescaledb"))
    has_uncertainty = _has_table(conn, "silver", "signal_uncertainty")

    if not is_time_partitioned(conn.cursor()):
        if has_uncertainty:
            conn.execute(_silver_bind(conn, f"ALTER TABLE {SILVER_READING_TERMS} ADD COLUMN IF NOT EXISTS ts timestamptz"))
            # ADR-128 E4: the schema manager converting the tier in place.
            conn.execute(
                _silver_bind(conn, f"UPDATE {SILVER_READING_TERMS} u SET ts = s.ts FROM {SILVER_READINGS} s "
                "WHERE u.ts IS NULL AND u.row_hash = s.row_hash AND u.channel = s.channel")
            )
            conn.execute(
                _silver_bind(conn, f"ALTER TABLE {SILVER_READING_TERMS} "
                "DROP CONSTRAINT IF EXISTS signal_uncertainty_row_hash_channel_fkey")
            )
            conn.execute(
                _silver_bind(conn, f"ALTER TABLE {SILVER_READING_TERMS} "
                "DROP CONSTRAINT IF EXISTS signal_uncertainty_pkey")
            )
            conn.execute(_silver_bind(conn, f"ALTER TABLE {SILVER_READING_TERMS} ALTER COLUMN ts SET NOT NULL"))
            conn.execute(
                _silver_bind(conn, f"ALTER TABLE {SILVER_READING_TERMS} "
                "ADD PRIMARY KEY (row_hash, channel, ts, symbol)")
            )
            steps.append("signal_uncertainty now carries ts")
        conn.execute(_silver_bind(conn, f"ALTER TABLE {SILVER_READINGS} DROP CONSTRAINT IF EXISTS signals_pkey"))
        conn.execute(_silver_bind(conn, f"ALTER TABLE {SILVER_READINGS} ADD PRIMARY KEY (row_hash, channel, ts)"))
        conn.execute(
            _silver_bind(conn, f"SELECT create_hypertable('{SILVER_READINGS}', 'ts', "
            "chunk_time_interval => make_interval(days => %s), migrate_data => true)"),
            (policy.chunk_days,),
        )
        steps.append(f"silver.signals is a hypertable ({policy.chunk_days}-day chunks)")
        if has_uncertainty:
            # No foreign key into the hypertable. TimescaleDB 2.17.2 checks one
            # wrongly under a generic plan, which PostgreSQL picks after five
            # executions, so the sixth reading with terms in a session was
            # refused although its reading was there (reproduced 2026-10-08).
            # The terms table is partitioned and retained on the same ts
            # instead, so a reading's terms age out with it; conform writes a
            # reading's terms right after the reading, in the same transaction.
            conn.execute(
                _silver_bind(conn, f"SELECT create_hypertable('{SILVER_READING_TERMS}', 'ts', "
                "chunk_time_interval => make_interval(days => %s), migrate_data => true)"),
                (policy.chunk_days,),
            )
            steps.append("silver.signal_uncertainty is a hypertable on the same ts")

    # Compression and the policies are the generic contract's job, so silver
    # converges to the same declaration every other time-series table does
    # (segment by identity, order by time descending, compress after N days,
    # retain only when asked). Only the key rewrite and the companion table
    # above are silver's own.
    steps.extend(apply_contract(conn, readings_contract(policy)))
    if policy.retain_days is not None and has_uncertainty:
        conn.execute(
            _silver_bind(conn, f"SELECT add_retention_policy('{SILVER_READING_TERMS}', "
            "make_interval(days => %s), if_not_exists => true)"),
            (policy.retain_days,),
        )
        steps.append(f"drop a reading's uncertainty terms with it after {policy.retain_days} days")
    return steps


def ensure_readings_storage(conn, policy: TimeseriesPolicy | None = None) -> list[str]:
    """Give a FRESH install a compressed hypertable for ``silver.signals``.

    Called after the conformance DDL. Does nothing (and returns ``[]``) unless
    TimescaleDB is already installed in the database: a plain Postgres, and
    the SQLite-backed tests, keep the plain table. On a hypertable it
    re-applies the contract (idempotent; installs a missing compression
    policy). On a populated plain table it changes nothing and says so: that
    conversion is an operator step, ``axi data readings-hypertable``
    (:mod:`.readings_migration`), never a side effect of a deploy.
    ``conn`` must be in autocommit mode.
    """
    policy = policy or TimeseriesPolicy()
    try:
        if conn.execute(_silver_bind(conn, "SELECT 1 FROM pg_extension WHERE extname = 'timescaledb'")).fetchone() is None:
            return []
        table = silver_names.names(conn).readings_name
        if not _has_table(conn, SILVER_SCHEMA, table):
            return []
    except Exception:  # noqa: BLE001 - not a Postgres we can read: leave it alone
        return []
    if is_time_partitioned(conn.cursor()):
        return apply_contract(conn, readings_contract(policy, table=table))
    if conn.execute(_silver_bind(conn, f"SELECT 1 FROM {SILVER_READINGS} LIMIT 1")).fetchone() is not None:
        return [
            f"{SILVER_READINGS} is a populated plain table: not converted here; "
            "run `axi data readings-hypertable` in a maintenance window"
        ]
    return make_signals_time_partitioned(conn, policy)


def readings_contract(policy: TimeseriesPolicy, *, table: str = SILVER_READINGS_NAME) -> TimeseriesContract:
    """The readings table as a time-series contract: identity ``(site, feed,
    channel)``, which is how readings are queried (one channel over a window).
    ``table`` is the name this database has (:func:`..silver_names.names`)."""
    return TimeseriesContract(
        schema=SILVER_SCHEMA,
        table=table,
        identity=("site", "feed", "channel"),
        chunk_interval=timedelta(days=policy.chunk_days),
        compress_after=timedelta(days=policy.compress_after_days),
        retain=timedelta(days=policy.retain_days) if policy.retain_days is not None else None,
    )


__all__ = ["TimeseriesPolicy", "ensure_readings_storage", "is_time_partitioned", "make_signals_time_partitioned", "readings_contract"]
