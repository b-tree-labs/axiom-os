# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What a site holds, maintained where it changes rather than counted on read.

Asking "what channels does this site have, in what units, over what span" was a
`GROUP BY` over every row the site owns. On a site with 29.5 million of them
that is a parallel sequential scan reading two million buffers: **8.9 seconds**,
paid by whoever opened a page, every five minutes, for an answer that changes
only when something is conformed.

So it is written when it changes. Conform knows exactly which
`(site, feed, channel)` it touched and what it wrote, and updating one row per
channel there costs nothing measurable against the work it is already doing.

## What it is not

Not a cache. A cache is allowed to be wrong for a while and is rebuilt from the
truth; this IS the truth about a site's shape, with the same standing as the
rows it summarises. What makes that safe is that it is only ever written by the
thing that writes the rows, and that a full rebuild is always available and
always agrees.

## Why the counts are what they are

`rows` is a count of what conform wrote, accumulated. It is exact after a
rebuild and exact after any sequence of conform passes, because a pass reports
what it actually inserted rather than what it was handed — an idempotent
re-run inserts nothing and adds nothing.

`first` and `last` widen; they never narrow. A channel whose oldest reading was
deleted would keep the old `first` until a rebuild, which is the right trade: a
span that is too wide is visibly a span, and a span that silently narrows hides
that data went missing.

## The revision, and why everything downstream wants it

Every write stamps `computed_at`. The newest stamp for a site is its
**revision**, and reading it is one row. That is what lets a cache anywhere —
in the serving process, in a browser — hold an answer indefinitely and check
whether it is still current for almost nothing. Without it every layer has to
guess with a timer, and a timer is either too slow to be correct or too fast to
be a cache.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

__all__ = [
    "CATALOGUE_TABLE",
    "CatalogueRow",
    "backfill",
    "ensure_schema",
    "is_present",
    "read",
    "rebuild",
    "record",
    "revision",
]

CATALOGUE_TABLE = "gold.signal_catalogue"

_DDL = f"""
CREATE SCHEMA IF NOT EXISTS gold;
CREATE TABLE IF NOT EXISTS {CATALOGUE_TABLE} (
    site         text        NOT NULL,
    feed         text        NOT NULL,
    channel      text        NOT NULL,
    unit         text,
    rows         bigint      NOT NULL DEFAULT 0,
    first_ts     timestamptz,
    last_ts      timestamptz,
    computed_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (site, feed, channel)
);
CREATE INDEX IF NOT EXISTS signal_catalogue_site_computed
    ON {CATALOGUE_TABLE} (site, computed_at DESC);
-- `stream` became `feed` on 2026-09-28. A deployed catalogue still carries the
-- old name, and CREATE TABLE IF NOT EXISTS is a no-op over it, so the rename
-- has to be said out loud. Metadata only: the primary key follows the column
-- by identity rather than by name.
DO $$ BEGIN
  IF EXISTS (SELECT 1 FROM information_schema.columns
              WHERE table_schema = 'gold' AND table_name = 'signal_catalogue'
                AND column_name = 'stream')
     AND NOT EXISTS (SELECT 1 FROM information_schema.columns
              WHERE table_schema = 'gold' AND table_name = 'signal_catalogue'
                AND column_name = 'feed')
  THEN ALTER TABLE gold.signal_catalogue RENAME COLUMN stream TO feed;
  END IF;
END $$;
-- What a channel means, which model produced it, and whether it is a self-test. Read by the
-- role list, the channel listing and ingest freshness, so none of them groups the readings
-- (#2683). Nullable and added, never altered: expand-only (ADR-182). NULL `selftest` marks a
-- row catalogued before these columns existed; `backfill` fills it once.
ALTER TABLE gold.signal_catalogue ADD COLUMN IF NOT EXISTS role text;
ALTER TABLE gold.signal_catalogue ADD COLUMN IF NOT EXISTS model_ref text;
ALTER TABLE gold.signal_catalogue ADD COLUMN IF NOT EXISTS selftest boolean;
-- When rows last LANDED for a channel, and how long it usually goes between deliveries. A
-- reading's own time says how often the source measures; these say how often it is delivered,
-- which for a nightly batch is a day although it measures every minute. Written by `record`
-- only (a rebuild is not a delivery). Nullable and added: expand-only (ADR-182).
ALTER TABLE gold.signal_catalogue ADD COLUMN IF NOT EXISTS delivered_at timestamptz;
ALTER TABLE gold.signal_catalogue ADD COLUMN IF NOT EXISTS delivery_started_at timestamptz;
ALTER TABLE gold.signal_catalogue ADD COLUMN IF NOT EXISTS delivery_gap interval;
"""

#: The table and the column rename, without the index. The gold latest views read the table, and a
#: deploy applies statements that build an index only after the views, so the views need this part
#: on its own (the index is on ``computed_at`` and no view reads it).
_INDEX_AT = _DDL.index("CREATE INDEX")
_INDEX_END = _DDL.index(";", _INDEX_AT) + 1
TABLE_DDL = (_DDL[:_INDEX_AT] + _DDL[_INDEX_END:]).strip()


#: Writes closer together than this are one delivery: a batch conform takes in over a few passes.
#: The freshness sweep runs daily and its shortest limit is an hour, so nothing finer can be acted on.
SAME_DELIVERY = "interval '1 hour'"

#: How a write moves the delivery columns, in the ON CONFLICT of :func:`record` (``T`` is the
#: catalogue row as it stood). Only a write that landed rows is a delivery.
#:
#: - A write within :data:`SAME_DELIVERY` of the last continues that delivery. One that has run
#:   for longer than that is continuous, not a batch, and ``delivery_gap`` becomes zero.
#: - A write after a longer quiet starts a new delivery, and the quiet joins ``delivery_gap``: the
#:   first one as measured, later ones as a running average (a quarter weight), each capped at four
#:   times the average. A missed batch moves it, a months-long outage of a live feed cannot make
#:   it look like a monthly batch.
#:
#: ``delivery_gap`` is NULL until a second delivery has been seen, and zero for a continuous feed.
_DELIVERY_SET = f"""
                delivery_gap = CASE
                    WHEN EXCLUDED.rows <= 0 OR {CATALOGUE_TABLE}.delivered_at IS NULL
                        THEN {CATALOGUE_TABLE}.delivery_gap
                    WHEN now() - {CATALOGUE_TABLE}.delivered_at < {SAME_DELIVERY}
                        THEN CASE WHEN now() - COALESCE({CATALOGUE_TABLE}.delivery_started_at,
                                                        {CATALOGUE_TABLE}.delivered_at) >= {SAME_DELIVERY}
                                  THEN interval '0' ELSE {CATALOGUE_TABLE}.delivery_gap END
                    WHEN {CATALOGUE_TABLE}.delivery_gap IS NULL OR {CATALOGUE_TABLE}.delivery_gap = interval '0'
                        THEN now() - {CATALOGUE_TABLE}.delivered_at
                    ELSE {CATALOGUE_TABLE}.delivery_gap * 0.75
                         + LEAST(now() - {CATALOGUE_TABLE}.delivered_at, {CATALOGUE_TABLE}.delivery_gap * 4) * 0.25
                END,
                delivery_started_at = CASE
                    WHEN EXCLUDED.rows <= 0 THEN {CATALOGUE_TABLE}.delivery_started_at
                    WHEN {CATALOGUE_TABLE}.delivered_at IS NULL
                         OR now() - {CATALOGUE_TABLE}.delivered_at >= {SAME_DELIVERY} THEN now()
                    ELSE COALESCE({CATALOGUE_TABLE}.delivery_started_at, {CATALOGUE_TABLE}.delivered_at)
                END,
                delivered_at = CASE WHEN EXCLUDED.rows > 0 THEN now() ELSE {CATALOGUE_TABLE}.delivered_at END,"""


@dataclass(frozen=True)
class CatalogueRow:
    site: str
    feed: str
    channel: str
    unit: str
    rows: int
    first: str
    last: str
    computed_at: str

    def as_document(self) -> dict[str, Any]:
        """The shape a serving lane hands out."""
        return {
            "feed": self.feed,
            "channel": self.channel,
            "unit": self.unit or "",
            "rows": self.rows,
            "first": self.first,
            "last": self.last,
        }


def ensure_schema(cur) -> None:
    """Create the table if it is not there. Safe to call on every pass."""
    cur.execute(_DDL)


def is_present(cur) -> bool:
    """Whether the catalogue exists in its current shape, asked without a lock.

    ``to_regclass`` and ``information_schema`` take no lock on the table, where
    :func:`ensure_schema` takes SHARE even when it changes nothing. A caller that
    cannot commit soon (a dry run) uses this to skip a step with nothing to do.
    """
    cur.execute(
        "SELECT to_regclass(%s) IS NOT NULL AND EXISTS ("
        " SELECT 1 FROM information_schema.columns"
        " WHERE table_schema = 'gold' AND table_name = 'signal_catalogue'"
        " AND column_name = 'feed')",
        (CATALOGUE_TABLE,),
    )
    try:
        row = cur.fetchone()
    except AttributeError:
        # A cursor that cannot be read from (a test double) proves nothing, so
        # the caller runs the ordinary ensure.
        return False
    return bool(row and row[0])


def record(cur, site: str, written: Iterable[Mapping[str, Any]]) -> int:
    """Fold what a conform pass wrote into the catalogue. Returns rows touched.

    *written* is one mapping per channel the pass actually inserted for:
    ``{"feed", "channel", "unit", "rows", "first", "last"}``, and optionally ``role``,
    ``model_ref`` and ``selftest``. A pass that
    inserted nothing passes nothing and the revision does not move, which is
    what keeps an idempotent re-run from busting every cache downstream.
    """
    touched = 0
    for entry in written:
        if not entry.get("rows") and not entry.get("touched"):
            continue
        cur.execute(
            f"""
            INSERT INTO {CATALOGUE_TABLE}
                   (site, feed, channel, unit, rows, first_ts, last_ts, computed_at,
                    role, model_ref, selftest, delivered_at, delivery_started_at)
            VALUES (%(site)s, %(feed)s, %(channel)s, %(unit)s, %(rows)s,
                    %(first)s, %(last)s, now(), %(role)s, %(model_ref)s, %(selftest)s,
                    CASE WHEN %(rows)s > 0 THEN now() END, CASE WHEN %(rows)s > 0 THEN now() END)
            ON CONFLICT (site, feed, channel) DO UPDATE SET
                -- A unit only ever ARRIVES here. A pass that wrote rows with no
                -- unit must not erase a unit an earlier pass established, or a
                -- single un-declared batch would silently un-declare a channel.
                unit  = COALESCE(EXCLUDED.unit, {CATALOGUE_TABLE}.unit),
                rows  = {CATALOGUE_TABLE}.rows + EXCLUDED.rows,
                -- Widen, never narrow. A span that is too wide is visibly a
                -- span; one that silently narrows hides that data went missing.
                first_ts = LEAST({CATALOGUE_TABLE}.first_ts, EXCLUDED.first_ts),
                last_ts  = GREATEST({CATALOGUE_TABLE}.last_ts, EXCLUDED.last_ts),
                -- Like a unit: a pass whose rows carry none keeps what an earlier pass said.
                role = COALESCE(EXCLUDED.role, {CATALOGUE_TABLE}.role),
                model_ref = COALESCE(EXCLUDED.model_ref, {CATALOGUE_TABLE}.model_ref),
                selftest = COALESCE(EXCLUDED.selftest, {CATALOGUE_TABLE}.selftest),
                {_DELIVERY_SET}
                computed_at = now()
            """,
            {
                "site": site,
                **{
                    k: entry.get(k)
                    for k in ("feed", "channel", "unit", "rows", "first", "last", "role", "model_ref", "selftest")
                },
            },
        )
        touched += 1
    return touched


def rebuild(cur, site: str) -> int:
    """Recompute a site from its rows. The expensive, always-correct path.

    The only thing that repairs a count after rows are deleted outside conform,
    and the thing a new site needs once. Everything else folds in as it writes.
    """
    cur.execute(
        f"""
        INSERT INTO {CATALOGUE_TABLE}
               (site, feed, channel, unit, rows, first_ts, last_ts, computed_at,
                role, model_ref, selftest)
        SELECT site, feed, channel, min(unit), count(*), min(ts), max(ts), now(),
               max(role), max(model_ref), bool_and(basis = 'selftest')
          FROM silver.signals
         WHERE site = %s
         GROUP BY site, feed, channel
        ON CONFLICT (site, feed, channel) DO UPDATE SET
            unit = EXCLUDED.unit,
            rows = EXCLUDED.rows,
            first_ts = EXCLUDED.first_ts,
            last_ts = EXCLUDED.last_ts,
            role = EXCLUDED.role,
            model_ref = EXCLUDED.model_ref,
            selftest = EXCLUDED.selftest,
            computed_at = now()
        """,
        (site,),
    )
    rebuilt = cur.rowcount
    # A channel that no longer has rows is no longer a channel. Left behind it
    # would offer a picker something that draws nothing.
    cur.execute(
        f"""
        DELETE FROM {CATALOGUE_TABLE} c
         WHERE c.site = %s
           AND NOT EXISTS (SELECT 1 FROM silver.signals s
                            WHERE s.site = c.site AND s.feed = c.feed
                              AND s.channel = c.channel)
        """,
        (site,),
    )
    return rebuilt


def backfill(cur) -> int:
    """Fill ``role``, ``model_ref`` and ``selftest`` for channels catalogued before they existed.

    One probe per unfilled channel: its newest reading, by a backward scan of the
    (site, feed, channel, ts) index, the same probe the latest views make. Never a group over
    the readings. ``selftest IS NULL`` is the marker: every probe sets it (``false`` for a
    channel with no readings left), so a filled channel is never probed again and a pass with
    nothing to fill reads only the catalogue. ``role`` and ``model_ref`` are filled only where
    the catalogue has none, so a value conform recorded is never overwritten.

    The newest reading's role is the channel's role: roles come from the site's channel map,
    so readings older than the map carry none and the newest carries the current one. A
    channel that never had one stays NULL, which is the truth.
    """
    from ..silver_names import SILVER_READINGS

    cur.execute(
        f"""
        UPDATE {CATALOGUE_TABLE} c
           SET (role, model_ref, selftest) = (
                SELECT COALESCE(c.role, m.role),
                       COALESCE(c.model_ref, m.model_ref),
                       COALESCE(m.basis = 'selftest', false)
                  FROM (SELECT 1) AS one
                  LEFT JOIN LATERAL (
                        SELECT s.role, s.model_ref, s.basis
                          FROM {SILVER_READINGS} s
                         WHERE s.site = c.site AND s.feed = c.feed AND s.channel = c.channel
                         ORDER BY s.ts DESC LIMIT 1) m ON true)
         WHERE c.selftest IS NULL
        """
    )
    return max(int(getattr(cur, "rowcount", 0) or 0), 0)


def read(cur, site: str) -> list[CatalogueRow]:
    """A site's channels, from the catalogue. One index range."""
    cur.execute(
        f"""SELECT site, feed, channel, unit, rows, first_ts, last_ts, computed_at
              FROM {CATALOGUE_TABLE} WHERE site = %s
             ORDER BY feed, channel""",
        (site,),
    )
    return [
        CatalogueRow(
            site=r[0],
            feed=r[1],
            channel=r[2],
            unit=r[3] or "",
            rows=int(r[4]),
            first=r[5].isoformat() if r[5] else "",
            last=r[6].isoformat() if r[6] else "",
            computed_at=r[7].isoformat() if r[7] else "",
        )
        for r in cur.fetchall()
    ]


def revision(cur, site: str) -> str:
    """This site's revision: the newest stamp in its catalogue, or "".

    One row, by index. This is what every cache downstream checks instead of
    guessing with a timer — a timer is either too slow to be correct or too
    fast to be a cache.
    """
    cur.execute(f"SELECT max(computed_at) FROM {CATALOGUE_TABLE} WHERE site = %s", (site,))
    got = cur.fetchone()
    return got[0].isoformat() if got and got[0] else ""
