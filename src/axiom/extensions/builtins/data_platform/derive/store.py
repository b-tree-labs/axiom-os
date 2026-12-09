# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Where derived events live, and the rule that a run replaces its span (D5).

``silver.derived_events`` holds every event a detector wrote. Its identity is
``(site, subject, transform, transform_version, start_at, kind)``: not the
source and not where the readings were read, so the same event derived again
is the same row. :func:`replace_chunk` writes what one transform found for
one chunk and **retires** what it (in any version) had written there and no
longer finds, with the run that retired it. Nothing is deleted.

``gold.derived_events`` is the read: the events not retired, in the columns a
timeline-events family reads (ADR-20261204-1902's source contract), plus
``provisional`` and ``transform`` so a family can pick its transform's rows.

The runner's own bookkeeping is beside it, in ``data_platform``: one cursor
per transform, version, site and feed; the saved state at each chunk
boundary; and the failures, by chunk.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from . import DerivedEvent

EVENTS_TABLE = "silver.derived_events"
EVENTS_VIEW = "gold.derived_events"
CURSORS_TABLE = "data_platform.derive_cursors"
CHECKPOINTS_TABLE = "data_platform.derive_checkpoints"
FAILURES_TABLE = "data_platform.derive_failures"

_DDL = (
    "CREATE SCHEMA IF NOT EXISTS silver",
    "CREATE SCHEMA IF NOT EXISTS gold",
    "CREATE SCHEMA IF NOT EXISTS data_platform",
    f"""CREATE TABLE IF NOT EXISTS {EVENTS_TABLE} (
        event_id text PRIMARY KEY,
        site text NOT NULL,
        subject text NOT NULL,
        source_class text NOT NULL,
        transform text NOT NULL,
        transform_version text NOT NULL,
        family text NOT NULL,
        start_at timestamptz NOT NULL,
        end_at timestamptz,
        open boolean NOT NULL DEFAULT false,
        kind text NOT NULL,
        channels text[] NOT NULL DEFAULT '{{}}',
        label text NOT NULL DEFAULT '',
        confidence double precision,
        attributes jsonb NOT NULL DEFAULT '{{}}',
        provisional boolean NOT NULL DEFAULT false,
        derivation jsonb NOT NULL DEFAULT '{{}}',
        run_id text NOT NULL,
        written_at timestamptz NOT NULL DEFAULT now(),
        retired_at timestamptz,
        retired_by_run text
    )""",
    f"CREATE INDEX IF NOT EXISTS derived_events_span ON {EVENTS_TABLE} "
    "(site, transform, subject, start_at)",
    f"CREATE INDEX IF NOT EXISTS derived_events_family ON {EVENTS_TABLE} "
    "(site, family, start_at) WHERE retired_at IS NULL",
    f"""CREATE OR REPLACE VIEW {EVENTS_VIEW} AS
        SELECT event_id, site, start_at, end_at, open, kind, subject AS feed, channels,
               NULLIF(label, '') AS label, confidence,
               transform || '@' || transform_version AS basis,
               attributes || jsonb_build_object('provisional', provisional) AS attributes,
               provisional, transform, family
          FROM {EVENTS_TABLE}
         WHERE retired_at IS NULL""",
    f"""CREATE TABLE IF NOT EXISTS {CURSORS_TABLE} (
        transform text NOT NULL,
        transform_version text NOT NULL,
        site text NOT NULL,
        feed text NOT NULL,
        source_class text NOT NULL,
        last_seq bigint NOT NULL DEFAULT 0,
        derived_through timestamptz,
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (transform, transform_version, site, feed, source_class)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {CHECKPOINTS_TABLE} (
        transform text NOT NULL,
        transform_version text NOT NULL,
        site text NOT NULL,
        feed text NOT NULL,
        source_class text NOT NULL,
        at timestamptz NOT NULL,
        state jsonb,
        PRIMARY KEY (transform, transform_version, site, feed, source_class, at)
    )""",
    f"""CREATE TABLE IF NOT EXISTS {FAILURES_TABLE} (
        transform text NOT NULL,
        transform_version text NOT NULL,
        site text NOT NULL,
        feed text NOT NULL,
        source_class text NOT NULL,
        chunk_start timestamptz NOT NULL,
        error text NOT NULL,
        attempts integer NOT NULL DEFAULT 1,
        failed_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (transform, transform_version, site, feed, source_class, chunk_start)
    )""",
)


def ensure_schema(cur) -> None:
    for stmt in _DDL:
        cur.execute(stmt)


def is_present(cur) -> bool:
    cur.execute(
        "SELECT to_regclass(%s) IS NOT NULL AND to_regclass(%s) IS NOT NULL "
        "AND to_regclass(%s) IS NOT NULL",
        (EVENTS_TABLE, CURSORS_TABLE, EVENTS_VIEW),
    )
    return bool(cur.fetchone()[0])


def event_id(
    site: str, subject: str, transform: str, version: str, start: datetime, kind: str
) -> str:
    """The event's identity (D5), as one stable id. No source, no backend."""
    raw = "|".join((site, subject, transform, version, start.isoformat(), kind))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


_UPSERT = f"""INSERT INTO {EVENTS_TABLE}
    (event_id, site, subject, source_class, transform, transform_version, family, start_at,
     end_at, open, kind, channels, label, confidence, attributes, provisional, derivation, run_id)
VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s)
ON CONFLICT (event_id) DO UPDATE SET
    end_at = EXCLUDED.end_at, open = EXCLUDED.open, channels = EXCLUDED.channels,
    label = EXCLUDED.label, confidence = EXCLUDED.confidence, attributes = EXCLUDED.attributes,
    provisional = EXCLUDED.provisional, derivation = EXCLUDED.derivation, run_id = EXCLUDED.run_id,
    written_at = now(), retired_at = NULL, retired_by_run = NULL"""


def replace_chunk(
    cur,
    *,
    site: str,
    subject: str,
    source_class: str,
    transform: str,
    version: str,
    family: str,
    start: datetime,
    end: datetime,
    events: Iterable[DerivedEvent],
    still_running_is_open: bool,
    provisional: bool,
    derivation: dict[str, Any],
    run_id: str,
) -> dict[str, int]:
    """Write what one transform found for ``[start, end)`` and retire what it no longer finds.

    An event returned with a start before the chunk (one that was running when
    the chunk began) is written by its identity, so a later chunk closes the
    event an earlier one opened. Retired: events of this transform, in any
    version, that started in the chunk and are not in ``events``.
    """
    kept: list[str] = []
    written = 0
    for ev in events:
        eid = event_id(site, subject, transform, version, ev.start, ev.kind)
        kept.append(eid)
        cur.execute(
            _UPSERT,
            (
                eid, site, subject, source_class, transform, version, family, ev.start, ev.end,
                ev.end is None and still_running_is_open, ev.kind, list(ev.channels), ev.label,
                ev.confidence, json.dumps(dict(ev.attributes), default=str), provisional,
                json.dumps(derivation, default=str), run_id,
            ),
        )  # fmt: skip
        written += 1
    cur.execute(
        f"""UPDATE {EVENTS_TABLE} SET retired_at = now(), retired_by_run = %s
             WHERE site = %s AND subject = %s AND transform = %s
               AND start_at >= %s AND start_at < %s
               AND retired_at IS NULL AND NOT (event_id = ANY(%s))""",
        (run_id, site, subject, transform, start, end, kept),
    )
    retired = max(cur.rowcount or 0, 0)
    # An event left running by an earlier chunk is this chunk's to account for:
    # returned again (closed, or still running) it was upserted above; not
    # returned, the transform no longer finds it as it was.
    cur.execute(
        f"""UPDATE {EVENTS_TABLE} SET retired_at = now(), retired_by_run = %s
             WHERE site = %s AND subject = %s AND transform = %s
               AND start_at < %s AND end_at IS NULL
               AND retired_at IS NULL AND NOT (event_id = ANY(%s))""",
        (run_id, site, subject, transform, start, kept),
    )
    return {"written": written, "retired": retired + max(cur.rowcount or 0, 0)}


__all__ = [
    "CHECKPOINTS_TABLE",
    "CURSORS_TABLE",
    "EVENTS_TABLE",
    "EVENTS_VIEW",
    "FAILURES_TABLE",
    "ensure_schema",
    "event_id",
    "is_present",
    "replace_chunk",
]
