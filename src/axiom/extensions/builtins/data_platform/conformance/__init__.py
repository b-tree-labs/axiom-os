# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0
"""ADR-023 conformance: bronze ``_rows`` → canonical ``silver.signals``.

The edge already normalizes transport (every allowed batch row lands in
``<root>/<connector>/_rows/<day>/<item>.jsonl`` fully annotated with
``schema_ref``, ``row_hash``, and provenance). This module owns the next hop:
a **schema_ref-keyed normalizer registry** (same pattern as the DAQ provider
registry) dispatches each line to a pure normalizer that yields canonical
signal rows — one per channel — and an idempotent upsert lands them in
``silver.signals`` keyed by ``(row_hash, channel)``.

Placement: these mechanics are domain-agnostic and live here; domain
normalizers live in downstream platform extensions; deployments contribute
configuration (their connector → site mapping), never pipeline python.
"""

from __future__ import annotations

from ..silver_names import bind as _silver_bind
import json
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..silver_names import SILVER_READING_TERMS, SILVER_READINGS, SILVER_READINGS_NAME
from . import catalogue
from .reading_identity import (
    CONTENT_COLUMNS,
    IDENTITY_COLUMNS,
    IDENTITY_INDEX,
    IDENTITY_INDEX_DDL,
    REPLACE_COLUMNS,
)

log = logging.getLogger(__name__)

Normalizer = Callable[[dict[str, Any]], Iterable[dict[str, Any]]]

#: Canonical silver DDL — one narrow conformed shape for every plant.
SILVER_SIGNALS_DDL = [
    "CREATE SCHEMA IF NOT EXISTS silver",
    f"""CREATE TABLE IF NOT EXISTS {SILVER_READINGS} (
         site         text NOT NULL,
         feed         text NOT NULL,
         channel      text NOT NULL,
         ts           timestamptz NOT NULL,
         value        double precision,
         unit         text,
         quality      text NOT NULL DEFAULT 'ok',
         source_class text NOT NULL DEFAULT 'measured',
         schema_ref   text NOT NULL,
         row_hash     text NOT NULL,
         model_ref    text,
         basis        text NOT NULL DEFAULT 'live',
         uncertainty  double precision,
         role         text,
         derivation   text,
         quality_reason text,
         PRIMARY KEY (row_hash, channel)
       )""",
    # `stream` became `feed`, 2026-09-28. One thing with two names — the store
    # said `feed`, every surface said "feed" — is what a terminology ledger
    # exists to prevent, and the noun people actually use won.
    #
    # A column rename in Postgres is a catalogue edit: no table rewrite, no
    # lock held for the length of one, instant on a table of any size. Indexes
    # and constraints follow the column by identity rather than by name, so the
    # existing index keeps working and only its NAME is stale. That is renamed
    # below for the same reason: a `signals_site_stream_channel_ts` sitting
    # over `(site, feed, channel, ts)` is a small lie a reader will trust.
    #
    # Guarded both ways so it is idempotent and so it cannot fire on a table
    # that already has both, which would mean something else is going on and is
    # not this migration's business to resolve.
    f"""DO $$ BEGIN
         IF EXISTS (SELECT 1 FROM information_schema.columns
                     WHERE table_schema = 'silver' AND table_name = '{SILVER_READINGS_NAME}'
                       AND column_name = 'stream')
            AND NOT EXISTS (SELECT 1 FROM information_schema.columns
                     WHERE table_schema = 'silver' AND table_name = '{SILVER_READINGS_NAME}'
                       AND column_name = 'feed')
         THEN ALTER TABLE {SILVER_READINGS} RENAME COLUMN stream TO feed;
         END IF;
       END $$""",
    """DO $$ BEGIN
         IF EXISTS (SELECT 1 FROM pg_indexes
                     WHERE schemaname = 'silver'
                       AND indexname = 'signals_site_stream_channel_ts')
         THEN ALTER INDEX silver.signals_site_stream_channel_ts
              RENAME TO signals_site_feed_channel_ts;
         END IF;
       END $$""",
    # deployed tables migrate in place (idempotent)
    f"ALTER TABLE {SILVER_READINGS} ADD COLUMN IF NOT EXISTS model_ref text",
    f"ALTER TABLE {SILVER_READINGS} ADD COLUMN IF NOT EXISTS basis text NOT NULL DEFAULT 'live'",
    # `uncertainty` is carried in the SAME unit as `value`, deliberately without
    # a unit column of its own. Upstream state objects keep value_units and
    # uncertainty_units separately, which is right at the edge where a source
    # may report a percentage; conforming is where that becomes one convention.
    # Two unit columns would let them drift and would force every reader —
    # every chart, every comparison — to check which it got before it could
    # draw an error bar. NULL means the source did not report one, which is a
    # different fact from zero: zero is a claim of perfect precision.
    f"ALTER TABLE {SILVER_READINGS} ADD COLUMN IF NOT EXISTS uncertainty double precision",
    # ADR-132 splits ONE question that a single column was carrying badly.
    # `quality` is the CLOSED consumer contract — good/suspect/bad/saturated/
    # stale — and never grows, because a consumer switching on it must be able
    # to enumerate it. `quality_reason` is the OPEN producer diagnosis and is
    # free to grow: `company.zero_while_companion_warm`, `range.declared`,
    # `device.fault_code`.
    #
    # They must not share a field, and until now only the first had a column,
    # so the VALIDATE stage could say a reading was bad and not say why. The
    # reasons went to a run report nobody keeps.
    #
    # NULLABLE with no default, unlike `quality`. A row with no reason is the
    # normal case — most readings are simply fine — and a default here would
    # put a diagnosis on every one of seventy million rows that nothing
    # diagnosed. `quality` gets a default because every row needs a verdict;
    # the reason only exists when there is something to say.
    f"ALTER TABLE {SILVER_READINGS} ADD COLUMN IF NOT EXISTS quality_reason text",
    # And the default nobody meant. `quality` was declared
    # `NOT NULL DEFAULT 'ok'`, and `ok` is not in ADR-132's vocabulary at all —
    # the emitter contract validates against ("good","uncertain","bad") and
    # REFUSES anything else, so the platform's own default was a value its own
    # published contract would reject. `pg_upsert` passes 'good' explicitly so
    # it surfaced as exactly one row in seventy million, which is how long a
    # fourth vocabulary member stayed invisible. Setting the default does not
    # rewrite a single existing row; it stops the next inserter that omits the
    # column from writing an invalid one.
    f"ALTER TABLE {SILVER_READINGS} ALTER COLUMN quality SET DEFAULT 'good'",
    # `role` is what a channel MEANS — fluid_temperature, wall_temperature,
    # flow_rate — as distinct from what it is CALLED. Names stay exactly as
    # acquired, because a rename is a decision the raw record cannot justify and
    # the identity of a channel belongs to the site. But PROST's STC1 and FANGIO's
    # Tc_1 are the same measurement under two vocabularies, and without a shared
    # axis a comparison between peer loops has nothing to group by. Supplied by
    # the site's own channel map, as data.
    f"ALTER TABLE {SILVER_READINGS} ADD COLUMN IF NOT EXISTS role text",
    # `derivation` is HOW a value was obtained — 'raw' from an instrument, or
    # 'derived' by computing it from other channels. Distinct from `role`
    # (what it means) and from `source_class` (what kind of thing it is), and
    # kept separate for the same reason those are: a log-mean temperature
    # difference has the role of a temperature difference, is measured rather
    # than modelled, and is still not an independent sensor.
    #
    # It matters arithmetically. A loop that reports T_lm and dT alongside the
    # sensors they were computed from will double-count them in any
    # rollup that treats every channel as independent — the ingest contract
    # calls this out by name and silver simply never carried the flag.
    #
    # NULL means unstated, which is honest for the many channels whose maps
    # predate this; it is not the same as a positive claim of 'raw'.
    f"ALTER TABLE {SILVER_READINGS} ADD COLUMN IF NOT EXISTS derivation text",
    f"""CREATE INDEX IF NOT EXISTS signals_role_ts
       ON {SILVER_READINGS} (role, ts) WHERE role IS NOT NULL""",
    # ADR-206: silver's identity is the READING. Three stamps every conform
    # write records, nullable with no default so adding them is a catalogue
    # edit on a table of any size (expand-then-contract, ADR-182): the hash of
    # the reading's content, the version of the logic that produced it, and
    # when. NULL on every row written before this release, which is true.
    f"ALTER TABLE {SILVER_READINGS} ADD COLUMN IF NOT EXISTS content_hash text",
    f"ALTER TABLE {SILVER_READINGS} ADD COLUMN IF NOT EXISTS conform_version text",
    f"ALTER TABLE {SILVER_READINGS} ADD COLUMN IF NOT EXISTS conformed_at timestamptz",
    # The identity key itself, on a FRESH install only. A populated node takes
    # the operator path (axi data reading-identity preflight / collapse /
    # build-index): a deploy never builds a unique index over hundreds of
    # millions of rows, and the writer keeps the legacy key until it exists.
    IDENTITY_INDEX_DDL,
    # (site, feed, channel, ts) is a strict leading prefix of the reading
    # identity index (site, feed, channel, ts, source_class), so where that
    # exists this one only costs space and write time (measured: ~115 GB of
    # a 201 GB table was indexes). Built only on a table without the identity
    # key; `axi data readings-hypertable` drops it where both exist.
    f"""DO $$ BEGIN
     IF to_regclass('silver.{IDENTITY_INDEX}') IS NULL THEN
       CREATE INDEX IF NOT EXISTS signals_site_feed_channel_ts
         ON {SILVER_READINGS} (site, feed, channel, ts);
     END IF;
   END $$""",
    f"COMMENT ON TABLE {SILVER_READINGS} IS "
    "'Canonical conformed signals — every site, every plant type, one shape (ADR-023)'",
]

#: Structured uncertainty — the companion table ADR-136 D7 calls for.
#:
#: A scalar `silver.signals.uncertainty` is a MAGNITUDE with no correlation
#: structure, so every aggregate over it can only be a bound. This table
#: carries the structure: one row per (signal, source), which is what turns
#: that bound into an exact figure.
#:
#: It is a companion rather than more columns for two reasons. The gold view
#: order is frozen and `CREATE OR REPLACE VIEW` may only append, so a row
#: cannot grow an open-ended set of sources. And the cardinality is wrong for
#: columns anyway: one value has many sources.
SILVER_SIGNAL_UNCERTAINTY_DDL = [
    f"""CREATE TABLE IF NOT EXISTS {SILVER_READING_TERMS} (
         row_hash    text NOT NULL,
         channel     text NOT NULL,
         symbol      text NOT NULL,
         coefficient double precision NOT NULL,
         independent boolean NOT NULL DEFAULT false,
         PRIMARY KEY (row_hash, channel, symbol),
         FOREIGN KEY (row_hash, channel)
           REFERENCES {SILVER_READINGS} (row_hash, channel) ON DELETE CASCADE
       )""",
    # No `ALTER TABLE ... ADD COLUMN independent` here. This table is new in
    # the release that introduced it, so there is no earlier shape to migrate
    # from, and an idempotent ALTER for a state that never shipped is not
    # harmless: `ensure_schema` reports every ADD COLUMN it runs, so it would
    # announce a column added on a database that was already current.
    #
    # `independent` is the load-bearing field and the easy one to get
    # backwards, so the DEFAULT is the safe direction.
    #
    # FALSE means the source is SHARED across rows — a calibration offset, a
    # reference junction, a common supply. Averaging a thousand readings does
    # NOT average it away, and the arithmetic has to reflect that: shared
    # coefficients SUM, so a mean keeps the whole offset.
    #
    # TRUE means a fresh independent draw per row — per-reading repeatability,
    # quantisation noise. Those DO average away, contributing in quadrature.
    #
    # Defaulting to FALSE is deliberate. Defaulting to TRUE would make every
    # undeclared source average away, which is the overconfident direction and
    # the one nobody would notice. A wrong `false` is a bound that is too wide;
    # a wrong `true` is a number that is confidently incorrect.
    f"""CREATE INDEX IF NOT EXISTS signal_uncertainty_symbol
       ON {SILVER_READING_TERMS} (symbol)""",
    f"COMMENT ON TABLE {SILVER_READING_TERMS} IS "
    "'Structured uncertainty sources per conformed signal (ADR-136 D7)'",
    "COMMENT ON COLUMN silver.signal_uncertainty.independent IS "
    "'false = shared systematic across rows (sums); true = per-reading draw "
    "(adds in quadrature). Default false: a wrong false is merely wide, a "
    "wrong true is confidently incorrect.'",
]

#: The budget registry — metadata, and deliberately NOT load-bearing.
#:
#: ADR-136 D4: composition never consults this. The coefficients in the
#: companion table are sufficient to compose, so a map stays computable when
#: the declaring extension is absent, uninstalled, or newer than this node.
#: What lives here is what makes a number AUDITABLE rather than computable:
#: the measurand without which an uncertainty is undefined, how it was
#: evaluated, what it traces to, and over what it is valid.
SILVER_UNCERTAINTY_BUDGET_DDL = [
    """CREATE TABLE IF NOT EXISTS silver.uncertainty_budget (
         symbol       text PRIMARY KEY,
         measurand    text NOT NULL,
         kind         text NOT NULL DEFAULT 'B',
         standard     double precision,
         traceable_to text NOT NULL DEFAULT 'unstated',
         valid_over   text NOT NULL DEFAULT 'unstated',
         note         text,
         declared_by  text,
         declared_at  timestamptz NOT NULL DEFAULT now(),
         -- 'A' = evaluated statistically from repeated observation, 'B' = by
         -- any other means. GUM's distinction, and it is about HOW YOU KNOW
         -- rather than about quality. Inline rather than a later ALTER:
         -- ADD CONSTRAINT has no IF NOT EXISTS in Postgres, so a second
         -- ensure_schema run would fail on "constraint already exists" --
         -- which makes the whole DDL non-idempotent, and this DDL is applied
         -- on every deploy AND by the nightly conformance run.
         CHECK (kind IN ('A', 'B'))
       )""",
    "COMMENT ON TABLE silver.uncertainty_budget IS "
    "'Uncertainty source metadata — auditability, never arithmetic (ADR-136 D4)'",
]

#: Every silver statement, in dependency order — the companion's foreign key
#: needs `silver.signals` to exist first.
#:
#: This constant exists because the DDL is applied from more than one place
#: (`skills/ensure_schema.py` and `conformance/runner.py`), and a new list that
#: one applier picked up and the other did not would give two installs
#: different schemas from the same release. `test_every_ddl_list_is_applied`
#: fails if a list is added and left unreachable from here.
SILVER_DDL = [
    *SILVER_SIGNALS_DDL,
    *SILVER_SIGNAL_UNCERTAINTY_DDL,
    *SILVER_UNCERTAINTY_BUDGET_DDL,
]

#: The uniform view layer (dbt takes these over per ADR-023 §3; shipped as
#: plain views so the uniform surface exists from day one).
#: The gold views as they exist on every install that predates the semantic
#: columns. ``CREATE OR REPLACE VIEW`` may only **append** columns — it cannot
#: insert, reorder or rename one — so this order is frozen, and anything new
#: goes after it.
#:
#: Learned the hard way: ``role``/``uncertainty``/``derivation`` were originally
#: written interleaved (``channel, role, ts, ...``), which reads better and is
#: unusable. Postgres refused with ``cannot change name of view column "ts" to
#: "role"`` and the deploy stopped, correctly, before restarting services.
#:
#: ``stream`` became ``feed`` here on 2026-09-28, which is the one thing the
#: paragraph above says cannot be done. It is done by :func:`apply_conformance_ddl`,
#: which catches exactly this refusal and drops and recreates the view: a
#: rename keeps the column COUNT and the types, so it is a reshape rather than
#: a downgrade, and the downgrade guard beside it still refuses the dangerous
#: case. The position is unchanged, which is what keeps it a rename.
GOLD_SIGNALS_BASE_COLUMNS = (
    "site",
    "feed",
    "channel",
    "ts",
    "value",
    "unit",
    "quality",
    "source_class",
    "model_ref",
    "basis",
)

#: Appended after the frozen base, in the order they were added. Never inserted.
#: `row_hash` joins the structured-uncertainty companion. Without it on the
#: served view the companion is unreachable from gold, and the whole point of
#: the companion is that a READER can compose exactly rather than being handed
#: a bound. `quality_reason` follows it because `row_hash` is already deployed
#: and CREATE OR REPLACE VIEW may only append.
GOLD_SIGNALS_APPENDED_COLUMNS = (
    "role",
    "uncertainty",
    "derivation",
    "row_hash",
    "quality_reason",
)

GOLD_SIGNALS_COLUMNS = GOLD_SIGNALS_BASE_COLUMNS + GOLD_SIGNALS_APPENDED_COLUMNS

_GOLD_SELECT = ", ".join(GOLD_SIGNALS_COLUMNS)

#: What `signals_latest` selects BEFORE its own `ts_ambiguous`.
#:
#: It cannot simply reuse `_GOLD_SELECT`, and the reason is a Postgres rule
#: worth knowing: `CREATE OR REPLACE VIEW` may add columns only at the END of
#: the list — it cannot rename, retype or reorder an existing one. `signals_latest`
#: grew `ts_ambiguous` before `quality_reason` existed, so slotting the new
#: column into the shared select would move `ts_ambiguous` and the replace
#: would be refused on every install that already has the view.
#:
#: So the two views' tails differ on purpose: `gold.signals` ends
#: `… derivation, quality_reason`, and `signals_latest` ends
#: `… derivation, ts_ambiguous, quality_reason`. Appending is the only
#: direction that is safe forever, which is also why the comment above says
#: never inserted.
#: `row_hash` is in here because it is DEPLOYED: `signals_latest` on main
#: selects the whole contract, which already ends with it. `ts_ambiguous`
#: and `quality_reason` are both new, so they append after it and the
#: replace is legal.
_LATEST_COLUMNS = GOLD_SIGNALS_BASE_COLUMNS + ("role", "uncertainty", "derivation", "row_hash")
_LATEST_SELECT = ", ".join(_LATEST_COLUMNS)

def latest_view_ddl(view: str, table: str = SILVER_READINGS, comment: str | None = None) -> str:
    """The newest row per catalogued (site, feed, channel), as a probe rather than a scan.

    The old definition was ``DISTINCT ON (site, feed, channel) ... count(*) OVER (PARTITION BY
    site, feed, channel, ts)`` over all of silver, so it read every row of a feed (77M to 116M
    rows on a production node: a 60 s timeout, and a 310M-row sequential scan unfiltered). This
    asks each channel for its answer instead:

    1. ``m``: one backward index scan per catalogued channel for the newest ``ts`` (LIMIT 1) on
       the (site, feed, channel, ts[, source_class]) index. Either silver index serves it.
    2. ``t``: the rows AT that instant, which is where ``row_hash DESC`` breaks a tie and where
       ``ts_ambiguous`` is read (more than one row shares the instant). That is an equality probe
       on the same index: a handful of rows, so the window is cheap.

    Output columns, their order and their meaning are exactly the old view's, so this is
    ``CREATE OR REPLACE`` over the deployed view (ADR-182: expand-only, no column moves).

    The one semantic difference: a channel appears only if ``gold.signal_catalogue`` lists it.
    Conform records every channel it writes there, ``catalogue.rebuild`` repairs the rest.

    *table* is the silver readings table, so the cutover to ``silver.readings`` (#2449) is one
    argument; it may also be a plain or a hypertable table, or a view over one.
    """
    inner = ", ".join(f"s.{c}" for c in (*_LATEST_COLUMNS, "quality_reason"))
    outer = ", ".join(f"t.{c}" for c in _LATEST_COLUMNS)
    return f"""CREATE OR REPLACE VIEW {view} AS
       SELECT {outer},
              t.ts_rows > 1 AS ts_ambiguous,
              t.quality_reason
       FROM {catalogue.CATALOGUE_TABLE} c
       CROSS JOIN LATERAL (
              SELECT s.ts FROM {table} s
               WHERE s.site = c.site AND s.feed = c.feed AND s.channel = c.channel
               ORDER BY s.ts DESC LIMIT 1) m
       CROSS JOIN LATERAL (
              SELECT {inner}, count(*) OVER () AS ts_rows
                FROM {table} s
               WHERE s.site = c.site AND s.feed = c.feed AND s.channel = c.channel
                 AND s.ts = m.ts
               ORDER BY s.row_hash DESC LIMIT 1) t"""


GOLD_SIGNALS_DDL = [
    "CREATE SCHEMA IF NOT EXISTS gold",
    # The latest views probe the catalogue, so it must exist before them. Idempotent, and a
    # no-op on every install that has it (the stamp in schema_state skips this whole list).
    catalogue.TABLE_DDL,
    f"""CREATE OR REPLACE VIEW gold.signals AS
       SELECT {_GOLD_SELECT}
       FROM silver.signals""",
    "COMMENT ON VIEW gold.signals IS 'Uniform signal surface over canonical silver (ADR-023)'",
    # `ts DESC` alone leaves the tie UNBROKEN when two rows share the latest
    # instant, and Postgres is then free to return either. On a live install
    # that is not hypothetical: one channel has 370,889 instants carrying two
    # or three different values, so "the current value" could change between
    # two runs of the same query with no change in the data.
    #
    # `row_hash` breaks it deterministically. That makes the answer STABLE; it
    # does not make it RIGHT, because neither row is more correct than the
    # other — they are two readings the time axis could not separate. So the
    # view also says when it had to choose, in `ts_ambiguous`, appended after
    # the frozen columns. A consumer that ignores it is no worse off than
    # today; one that reads it can say "two readings at this instant" instead
    # of picking one and sounding certain.
    latest_view_ddl("gold.signals_latest"),
    "COMMENT ON VIEW gold.signals_latest IS 'Newest value per site/feed/channel (ADR-023)'",
    # --- structured uncertainty, served ---------------------------------------
    # Named `<table>_uncertainty` and keyed by everything except the term
    # itself, which is the convention `gold_query` discovers a companion by:
    # join keys = the companion's columns minus (symbol, coefficient,
    # independent). Nothing is hardcoded, so a future conformed shape gets a
    # companion by following the same naming.
    """CREATE OR REPLACE VIEW gold.signals_uncertainty AS
       SELECT row_hash, channel, symbol, coefficient, independent
       FROM silver.signal_uncertainty""",
    "COMMENT ON VIEW gold.signals_uncertainty IS "
    "'Structured uncertainty sources per served signal — join on (row_hash, "
    "channel). Shared sources (independent=false) sum; per-reading sources "
    "add in quadrature (ADR-136 D7)'",
    """CREATE OR REPLACE VIEW gold.uncertainty_budget AS
       SELECT symbol, measurand, kind, standard, traceable_to, valid_over,
              note, declared_by, declared_at
       FROM silver.uncertainty_budget""",
    # --- is the uncertainty surface actually populated? -----------------------
    # A conformed row CAN carry an uncertainty and a companion row CAN carry
    # its sources, and until something upstream declares them the whole
    # apparatus serves `claimable: false` on every read while looking
    # perfectly healthy. That is the channel-map failure one level down: a map
    # can be complete and match nothing, and a bound can be correct and cover
    # no rows.
    #
    # So coverage is a SURFACE rather than something a reader has to go
    # counting for themselves. The companion is pre-aggregated to one row per
    # signal before the join, because a plain LEFT JOIN against it multiplies
    # a signal by its source count and would inflate `points`.
    """CREATE OR REPLACE VIEW gold.uncertainty_coverage AS
       SELECT s.site,
              s.feed,
              -- Rows that carry a VALUE, not every row. A row whose value was
              -- WITHHELD -- a device-asserted fault, where the fault travels
              -- as `quality` and the reading is NULL so SQL aggregates
              -- self-correct -- has nothing to be uncertain about. Counting it
              -- here reported it as an uncharacterised measurement, which is a
              -- third thing it is not: it is not a measurement at all.
              --
              -- This also keeps the surface consistent with the serving path,
              -- which already scopes its statistics to `value IS NOT NULL`.
              -- Two different denominators for one question would make the
              -- coverage figure disagree with the aggregate it describes.
              count(s.value)                                AS points,
              count(DISTINCT s.channel)                      AS channels,
              count(s.uncertainty)                           AS with_magnitude,
              count(su.sources)                              AS with_structure,
              count(s.value) - count(s.uncertainty)          AS silent,
              min(s.ts)                                      AS first_ts,
              max(s.ts)                                      AS last_ts
       FROM silver.signals s
       LEFT JOIN (SELECT row_hash, channel, count(*) AS sources
                  FROM silver.signal_uncertainty
                  GROUP BY row_hash, channel) su
              ON su.row_hash = s.row_hash AND su.channel = s.channel
       GROUP BY s.site, s.feed""",
    "COMMENT ON VIEW gold.uncertainty_coverage IS "
    "'Per-(site,feed) uncertainty coverage — how many served points carry a "
    "magnitude, how many carry their sources, how many carry neither. An "
    "uncertainty apparatus with no declarations behind it serves "
    "claimable:false and looks healthy; this is what makes that visible "
    "(ADR-136)'",
    # The inventory: WHICH sources exist, and whether each is shared or
    # per-reading. `independent` is the field that decides whether an error
    # averages away, so a source declared with the wrong one is a served
    # number that is confidently incorrect -- and this is where a human can
    # see the declaration and say so.
    """CREATE OR REPLACE VIEW gold.uncertainty_sources AS
       SELECT s.site,
              s.feed,
              su.symbol,
              su.independent,
              count(*)                  AS points,
              count(DISTINCT s.channel) AS channels,
              min(su.coefficient)       AS min_coefficient,
              max(su.coefficient)       AS max_coefficient
       FROM silver.signal_uncertainty su
       JOIN silver.signals s
         ON s.row_hash = su.row_hash AND s.channel = su.channel
       GROUP BY s.site, s.feed, su.symbol, su.independent""",
    "COMMENT ON VIEW gold.uncertainty_sources IS "
    "'Declared uncertainty sources per (site,feed) with shared-versus-"
    "per-reading and the coefficient range. The inventory a human reviews to "
    "catch an `independent` flag set the wrong way (ADR-136 D7)'",
    "COMMENT ON VIEW gold.uncertainty_budget IS "
    "'What each uncertainty source MEANS — auditability, never arithmetic. "
    "Composition does not read this, so a map stays computable when the "
    "declaring extension is absent (ADR-136 D4)'",
    # --- always-up-to-date status: ingest freshness every loop inherits -------
    # A feed appears here the moment its connector conforms — no per-site SQL.
    # This is the reference status surface a new loop (SENNA/PROST/FANGIO) gets for
    # free once its push connector is registered with a --site.
    #
    # Read from the catalogue, one row per (site, feed, channel) that conform keeps current,
    # never from the readings (#2683). The same columns in the same order with the same types,
    # so CREATE OR REPLACE is legal (ADR-182, expand-only). Grouping the readings took 51.6 s at
    # about 20 million rows and hit the statement timeout; this reads a few hundred rows.
    f"""CREATE OR REPLACE VIEW gold.ingest_freshness AS
       SELECT site, feed,
              sum(rows)::bigint       AS points,
              count(*)                AS channels,
              min(first_ts)           AS first_ts,
              max(last_ts)            AS last_ts,
              now() - max(last_ts)    AS lag,
              CASE WHEN sum(rows) > 1
                   THEN (max(last_ts) - min(first_ts)) / (sum(rows) - 1)::double precision
                   ELSE NULL END      AS typical_gap,
              max(model_ref)          AS model_ref,
              -- Appended after the frozen columns (expand-only). When rows last landed, and
              -- the shortest usual quiet between deliveries across the feed's channels: zero
              -- when any channel is delivered continuously, NULL before a second delivery.
              max(delivered_at)       AS last_delivery,
              min(delivery_gap)       AS delivery_gap
       FROM {catalogue.CATALOGUE_TABLE}
       GROUP BY site, feed""",
    "COMMENT ON VIEW gold.ingest_freshness IS "
    "'Per-(site,feed) ingest freshness — last arrival, lag, and self-calibrating "
    "typical cadence, from the per-channel catalogue conform keeps current. The always-up-to-date status surface "
    "every loop inherits the moment its connector conforms (ADR-023)'",
    # A feed is stale relative to ITS OWN cadence, not one global threshold, so
    # a 1/min feed trips after ~4 min and a daily feed after ~4 days. This
    # avoids the cry-wolf failure of a fixed timeout on mixed-cadence feeds.
    # A feed delivered in batches is judged by its delivery cadence when that is
    # slower: minute readings delivered nightly are a day old every morning, and
    # stale only after two delivery gaps (`data.ingest_freshness` uses the same rule).
    """CREATE OR REPLACE VIEW gold.ingest_stale AS
       SELECT site, feed, last_ts, lag, typical_gap, points
       FROM gold.ingest_freshness
       WHERE typical_gap IS NOT NULL
         AND lag > GREATEST(4 * typical_gap, 2 * COALESCE(delivery_gap, interval '0'))
       ORDER BY lag DESC""",
    "COMMENT ON VIEW gold.ingest_stale IS "
    "'Streams whose lag exceeds 4x their own typical cadence, or 2x their delivery "
    "cadence when they arrive in batches; no per-feed threshold to maintain (ADR-023)'",
    # --- the served readings by their new name (ADR-265 D9, expand-first) -----
    # The same three views under the name readers are moving to. Built from the
    # same column lists, straight from silver rather than over the old views, so
    # the old ones can be dropped later without touching these. The old names
    # stay one release: a client older than this asks a node for the old name.
    f"""CREATE OR REPLACE VIEW gold.readings AS
       SELECT {_GOLD_SELECT}
       FROM silver.signals""",
    "COMMENT ON VIEW gold.readings IS 'Every served reading over canonical silver (ADR-023, ADR-265)'",
    latest_view_ddl("gold.readings_latest"),
    "COMMENT ON VIEW gold.readings_latest IS 'Newest reading per site/feed/channel (ADR-023, ADR-265)'",
    """CREATE OR REPLACE VIEW gold.readings_uncertainty AS
       SELECT row_hash, channel, symbol, coefficient, independent
       FROM silver.signal_uncertainty""",
    "COMMENT ON VIEW gold.readings_uncertainty IS "
    "'Structured uncertainty sources per served reading; join on (row_hash, channel) (ADR-136 D7)'",
]


def _version_of(registry: Any, ref: str, fn: Any) -> str | None:
    """The conform version stamped on a row, memoized per registry and ref."""
    cache = registry.__dict__.setdefault("_versions", {})
    if ref not in cache:
        from .reading_identity import normalizer_version

        cache[ref] = normalizer_version(fn)
    return cache[ref]


class NormalizerRegistry:
    """schema_ref → normalizer. Mirrors the DAQ ProviderRegistry contract."""

    def __init__(self) -> None:
        self._by_ref: dict[str, Normalizer] = {}

    def register(self, schema_ref: str, fn: Normalizer) -> None:
        if schema_ref in self._by_ref:
            raise ValueError(f"normalizer already registered for {schema_ref!r}")
        self._by_ref[schema_ref] = fn

    def get(self, schema_ref: str) -> Normalizer | None:
        return self._by_ref.get(schema_ref)

    def refs(self) -> list[str]:
        return sorted(self._by_ref)


def conform_rows(
    root: Path | str,
    registry: NormalizerRegistry,
    site_by_connector: dict[str, str],
    *,
    upsert: Callable[[dict[str, Any]], None],
    watermarks: Any | None = None,
    checkpoint: Callable[[], None] | None = None,
    checkpoint_every: int = 0,
    read_all: bool = False,
    day_floor: str | None = None,
    name_deposits: bool = False,
) -> dict[str, Any]:
    """Walk every connector's ``_rows`` and dispatch by ``schema_ref``.

    ``upsert`` receives one canonical row dict at a time (the DB flavor binds
    it to an INSERT .. ON CONFLICT DO NOTHING; tests collect into a list).
    Returns a funnel: rows_in/rows_out/errored/unknown_schema/unmapped.

    Files are **streamed**, a line at a time, never read whole: the pass's
    memory does not grow with the largest file. With ``watermarks`` (a
    :class:`~.watermarks.FileWatermarks`) only the bytes not yet conformed
    are read, and ``checkpoint`` is called every ``checkpoint_every`` lines
    so the caller can flush, persist the watermarks and commit together; a
    pass cut short then resumes at its last checkpoint. A trailing line
    without its newline is a record still being written and is left for the
    next pass. A malformed line is counted in ``errored`` and skipped: one
    bad line must not sink the run. ``read_all`` reads every file from the
    start whatever the watermarks say (a re-derive must reach rows already
    written) and still advances them. ``day_floor`` (an ISO date) skips dated
    directories older than it, for a pass scoped to a window: a row lands under
    the day it was fetched, so an older directory cannot hold a reading in it.
    ``name_deposits`` stamps each row with ``_deposit``, the file it came from
    (relative to the root), for the change feed; it is not a column.
    """
    root = Path(root).expanduser()
    stats: dict[str, Any] = {
        "rows_in": 0,
        "rows_out": 0,
        "errored": 0,
        "unknown_schema": {},
        "unmapped_connectors": [],
        # What the walk actually found, so an empty pass can say WHY it was
        # empty. A doubled folder (``.../bronze/bronze``) used to read exactly
        # like a quiet day: 0 rows in, 0 out, "clean" (C-51).
        "bronze_root": str(root),
        "root_missing": not root.is_dir(),
        "connectors_with_rows": [],
        "nested_roots": [],
        "files_seen": 0,
        "files_read": 0,
    }
    if not root.is_dir():
        log.warning("conform: bronze root %s does not exist; nothing to conform", root)
        return stats
    state = {"since_checkpoint": 0, "name_deposits": bool(name_deposits)}
    for connector in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("_")):
        rows_dir = connector / "_rows"
        if not rows_dir.is_dir():
            # A folder with no `_rows` whose own children have them is a whole
            # bronze root one level down: the configured path stops short.
            if any((c / "_rows").is_dir() for c in connector.iterdir() if c.is_dir()):
                stats["nested_roots"].append(str(connector))
            continue
        site = site_by_connector.get(connector.name)
        if site is None:
            stats["unmapped_connectors"].append(connector.name)
            continue
        # A registry that holds per-site normalizers (a kit's code, ADR-20261207-1637) is
        # asked for this connector's site, so one site's code never reads another's records.
        for_site = getattr(registry, "for_site", None)
        site_registry = for_site(site) if callable(for_site) else registry
        before = stats["rows_in"]
        # One dated directory at a time, never one list of every file under
        # the root: a connector lands hundreds of thousands of files a day,
        # and both the file list and the watermarks are bounded by a
        # directory's worth rather than the archive's.
        for day_dir in sorted(p for p in rows_dir.iterdir() if p.is_dir()):
            if day_floor is not None and _is_iso_day(day_dir.name) and day_dir.name < day_floor:
                stats["days_skipped_by_scope"] = stats.get("days_skipped_by_scope", 0) + 1
                continue
            # A sealed directory (watermarks.py, "Sealed directories") is
            # skipped on one stat of the directory: its files are not listed
            # or stat-ed, and it has no per-file rows to make them look new.
            sealing = watermarks is not None and not read_all and hasattr(watermarks, "is_sealed")
            if sealing and watermarks.is_sealed(day_dir):
                continue
            if watermarks is not None:
                watermarks.enter_dir(day_dir)
            for jsonl in sorted(day_dir.glob("*.jsonl")):
                _conform_file(
                    jsonl, site, stats, state, registry=site_registry, upsert=upsert,
                    watermarks=watermarks, checkpoint=checkpoint,
                    checkpoint_every=checkpoint_every, read_all=read_all,
                )
            if sealing:
                watermarks.consider_seal(day_dir)
        if stats["rows_in"] > before:
            stats["connectors_with_rows"].append(connector.name)
    if watermarks is not None:
        stats.update(watermarks.stats())
    return stats


def _missing_identity(row: dict[str, Any]) -> str | None:
    """The first identity field a normalized reading lacks, or None.

    ``site`` is set by the walker; ``source_class`` has a column default. A
    blank ``feed`` was the case that cost something: a normalizer that read
    ``feed`` from a frame that still said ``stream`` wrote 27.3M readings with
    ``feed = ''`` on a rebuild, and every chart asking by feed found nothing.
    """
    for field in ("feed", "channel"):
        if not str(row.get(field) or "").strip():
            return field
    if row.get("ts") in (None, ""):
        return "ts"
    return None


def _is_iso_day(name: str) -> bool:
    from datetime import date

    try:
        date.fromisoformat(name)
    except ValueError:
        return False
    return len(name) == 10


def _conform_file(
    jsonl: Path,
    site: str,
    stats: dict[str, Any],
    state: dict[str, int],
    *,
    registry: NormalizerRegistry,
    upsert: Callable[[dict[str, Any]], None],
    watermarks: Any | None,
    checkpoint: Callable[[], None] | None,
    checkpoint_every: int,
    read_all: bool,
) -> None:
    """Conform one bronze file from its watermark (or from its start).

    ``state["since_checkpoint"]`` carries the line count between checkpoints
    across files, so a checkpoint falls every ``checkpoint_every`` lines of
    the pass rather than of the file.
    """
    from .watermarks import head_of, read_lines

    stats["files_seen"] += 1
    st = jsonl.stat()
    start = 0
    plan = None
    if watermarks is not None and not read_all:
        plan = watermarks.plan(jsonl, st)
        if plan.reason == "unchanged":
            return
        start = plan.start
    head = head_of(jsonl) if watermarks is not None else b""
    consumed, last_line, rows_in_file = start, b"", 0
    deposit = "/".join(jsonl.parts[-4:]) if state.get("name_deposits") else None
    #: Where the watermark stops when a row had no normalizer: just before the
    #: first such row (its offset, the line before it, the rows before it). A
    #: row dropped for want of a normalizer is not "seen": installing the
    #: normalizer must reach it without a rebuild (#1344). Rows after it are
    #: read again then; the silver insert is idempotent, so that costs a read.
    hold: tuple[int, bytes, int] | None = None

    def mark() -> None:
        if watermarks is not None:
            offset, last, rows = hold if hold is not None else (consumed, last_line, rows_in_file)
            if hold is not None and 0 < offset == start:
                return  # no progress this pass: the existing watermark already says so
            watermarks.advance(
                jsonl, offset=offset, stat=st, head=head, last_line=last,
                rows_read=rows, bytes_read=offset - start,
            )

    for raw, end in read_lines(jsonl, start):
        line_start, line_before = consumed, last_line
        consumed, last_line = end, raw
        try:
            line = raw.decode("utf-8")
        except UnicodeDecodeError:
            stats["errored"] += 1
            continue
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            stats["errored"] += 1
            continue
        stats["rows_in"] += 1
        rows_in_file += 1
        state["since_checkpoint"] += 1
        ref = str(rec.get("schema_ref", ""))
        fn = registry.get(ref)
        if fn is None:
            stats["unknown_schema"][ref] = stats["unknown_schema"].get(ref, 0) + 1
            if hold is None:
                hold = (line_start, line_before, rows_in_file - 1)
                stats["files_held_for_unknown_schema"] = stats.get("files_held_for_unknown_schema", 0) + 1
        else:
            try:
                signals = list(fn(rec))
            except Exception as exc:  # noqa: BLE001 — one bad line must not sink the run
                log.warning("normalizer %s failed on %s: %s", ref, rec.get("item_id"), exc)
                stats["errored"] += 1
                signals = []
            version = _version_of(registry, ref, fn)
            for sig in signals:
                out = dict(sig)
                out.setdefault("site", site)
                out.setdefault("schema_ref", ref)
                out.setdefault("row_hash", rec.get("row_hash"))
                out.setdefault("conform_version", version)
                if deposit is not None:
                    out["_deposit"] = deposit
                missing = _missing_identity(out)
                if missing:
                    # A reading with no feed (or channel, or time) is not a
                    # reading anything can ask for, and on an identity-keyed
                    # table it is a DIFFERENT reading from the one it should
                    # have been. Refused and counted, never written.
                    key = f"{ref} (no {missing})"
                    bucket = stats.setdefault("missing_identity", {})
                    bucket[key] = bucket.get(key, 0) + 1
                    continue
                upsert(out)
                stats["rows_out"] += 1
        if checkpoint is not None and checkpoint_every > 0 and state["since_checkpoint"] >= checkpoint_every:
            mark()
            checkpoint()
            state["since_checkpoint"] = 0
    if watermarks is not None and (consumed > start or plan is None or plan.reason in ("new", "rewritten")):
        mark()
    if consumed > start:
        stats["files_read"] += 1


#: What a RE-DERIVE may change: the fields conform computes from a
#: declaration rather than reads from the producer's bytes.
#:
#: A site fills in a unit, declares a fault code, corrects a role — and until
#: now none of that could ever reach a row already written, because the insert
#: was ``DO NOTHING`` and ``row_hash`` hashes the SOURCE ROW, which does not
#: change when a channel map does. So a correction only ever applied to future
#: data, and the 544 GB of bronze we retain specifically so we can re-derive
#: was unreachable.
#:
#: ``value`` is in the list because a quality verdict withholds it (ADR-132
#: D3: a ``bad`` reading has ``value = NULL``, raw retained). That makes a
#: re-derive able to change a number, which is exactly why the skill that
#: drives it is dry-run by default.
#:
#: NOT in the list, and deliberately: ``site``, ``feed``, ``channel``,
#: ``ts``, ``row_hash``. Those are the row's identity. If a re-derive produced
#: different ones it would not be the same reading, and silently rewriting
#: them would mask a normalizer change rather than apply a declaration.
REDERIVABLE_COLUMNS = (
    "value",
    "unit",
    "quality",
    # Paired with `quality`, and for the same reason: a site that refines a rule
    # needs the corrected DIAGNOSIS to reach history too, or the row says `bad`
    # for a reason nobody can look up any more.
    "quality_reason",
    "source_class",
    "schema_ref",
    "model_ref",
    "basis",
    "uncertainty",
    "role",
    "derivation",
)

_REDERIVE_SET = ", ".join(f"{c} = excluded.{c}" for c in REDERIVABLE_COLUMNS)
_REDERIVE_MINE = ", ".join(f"{SILVER_READINGS}.{c}" for c in REDERIVABLE_COLUMNS)
_REDERIVE_THEIRS = ", ".join(f"excluded.{c}" for c in REDERIVABLE_COLUMNS)

#: The guard that makes a re-derive affordable.
#:
#: Postgres writes a NEW TUPLE for every row an UPDATE touches, even one that
#: sets a column to the value it already held. Without this clause, re-deriving
#: a 17-million-row site would rewrite all 17 million and the table would
#: double. With it, only rows a declaration actually changed are written, and a
#: re-derive over an unchanged site costs a read.
#:
#: ``IS DISTINCT FROM`` rather than ``<>`` because NULL is a real state here —
#: an absent unit, a withheld value — and ``NULL <> NULL`` is NULL, which would
#: skip exactly the rows this exists to fix.
_REDERIVE_CONFLICT = (
    f"ON CONFLICT (row_hash, channel) DO UPDATE SET {_REDERIVE_SET} "
    f"WHERE ({_REDERIVE_MINE}) IS DISTINCT FROM ({_REDERIVE_THEIRS})"
)

#: The default. A conform pass re-reads bronze it has already seen every time
#: it runs, so skipping what is already there is what makes an ordinary run
#: cheap.
_INSERT_CONFLICT = "ON CONFLICT (row_hash, channel) DO NOTHING"


def _channels_named_by(rules) -> set[str]:
    """Every channel name a rule mentions, whatever kind of rule it is.

    Read off the rule objects rather than the declaration, so a new rule kind
    cannot quietly escape the never-fired check by not being listed here.
    """
    out: set[str] = set()
    for rule in rules or ():
        for attr in ("zero", "companion", "all_zero"):
            out.update(getattr(rule, attr, ()) or ())
        for attr in ("subject", "twin"):
            value = getattr(rule, attr, "")
            if value:
                out.add(value)
    return out


def validating_upsert(inner, *, rules=None, rules_for=None, declared=None):
    """Wrap an upsert so a whole INSTANT is judged before any of it is written.

    Returns ``(upsert, report)``. The upsert has a ``flush()`` that must be
    called at the end of a run, because the last instant is still buffered when
    the input ends.

    ## Rules are looked up PER SITE

    ``rules_for`` is ``site -> rules`` and is the real interface; ``rules`` is a
    convenience for a single-site caller and a test.

    One conform pass reads every tenant's bronze in one interpreter. A flat rule
    list would judge every site by whichever declaration happened to be loaded —
    one institution's physics applied to another institution's instrument. That
    is the same reasoning the normalizer discovery boundary rests on: the process
    is shared, so nothing site-specific may be global inside it.

    A lookup that raises is counted in ``report["unreadable"]`` and that site's
    rows are written unjudged. One site's malformed declaration must not stop
    every other site's rows from conforming, and a pass that half-wrote would be
    worse than one that wrote honestly and said which site it could not judge.

    ## Why this has to buffer

    Conform writes one channel at a time, and the faults worth catching are only
    visible across channels at one instant: a temperature sensor reading exactly
    0 degC is a fine temperature until you notice the pool beside it is at 20.
    See :mod:`..company`. So rows are held until the instant completes.

    ## Why buffering ONE instant is enough

    ``conform_rows`` does ``signals = list(fn(rec))`` and upserts them in a tight
    loop, so a bronze record's channels arrive together. One instant's worth is
    the whole frame.

    That is an assumption about somebody else's loop, so it is **checked rather
    than trusted**: a key that reopens after being flushed is counted in
    ``report["reopened"]``. If that is ever non-zero the frames were judged with
    only the channels seen so far — under-judging, and invisible without the
    counter.

    ## The frame key includes the feed

    Two instruments reading at the same moment are not in each other's company.
    A rule about one quantity must not be satisfied by a channel from another
    feed that happens to share a timestamp.

    ## What it writes, and what it cannot

    ``value`` (NULL on a ``bad`` verdict) and ``quality``, both already in
    :data:`REDERIVABLE_COLUMNS` so a re-derive can apply a corrected declaration
    to history. It does **not** write ``quality_reason``: ADR-132 splits the
    closed consumer contract from the open producer diagnosis precisely so they
    never share a field, and ``silver.signals`` has a column only for the first.
    The reasons go in the report instead of being squeezed into ``quality``.

    There is no ``raw_value`` column and none is needed. Bronze is the raw
    record — retained specifically so a re-derive can reach it — and every row
    carries the ``row_hash`` that addresses it. Nulling a value in silver
    discards nothing.
    """
    from ..company import judge
    from ..validate import Declared

    declared = declared or Declared()
    if rules_for is None:
        fixed = list(rules or [])

        def rules_for(_site):  # noqa: E306 — a default lookup, not a redefinition
            return fixed

    report: dict[str, Any] = {
        "frames": 0,
        "nulled": 0,
        "flagged": 0,
        "held": 0,
        "reopened": 0,
        "reasons": {},
        "unreadable": {},
        "never_seen": [],
    }
    # Channels the rules NAME, against channels any frame actually carried. A
    # name in the first set and never in the second is a rule that cannot fire,
    # and nothing else detects it: the declaration loads, validates, exports and
    # deploys, and matches nothing. Measured once already — a site declared
    # `WaterTemp` where its store says `PoolTemp`, so a rule guarding 24,812
    # fabricated readings quietly guarded none of them.
    named: set[str] = set()
    seen: set[str] = set()
    held: list[dict[str, Any]] = []
    key: tuple[Any, ...] | None = None
    done: set[tuple[Any, ...]] = set()

    def _emit() -> None:
        nonlocal held, key
        if not held:
            return
        from ..company import Reading

        site = held[0].get("site")
        try:
            site_rules = list(rules_for(site) or [])
        except Exception as exc:  # noqa: BLE001 — see the docstring
            report["unreadable"][site] = str(exc)
            site_rules = []
        named.update(_channels_named_by(site_rules))
        frame = {r.get("channel"): Reading(r.get("channel"), r.get("value")) for r in held}
        seen.update(k for k in frame if k)
        verdicts = {v.channel: v for v in judge(frame, site_rules)} if site_rules else {}
        if verdicts:
            report["frames"] += 1
        for row in held:
            v = verdicts.get(row.get("channel"))
            # A row an earlier stage already marked `bad` (a declared
            # expectation) keeps that verdict: worst wins, as in `judge`, so a
            # frame rule cannot soften a no-reading value to `suspect`.
            if v is not None and row.get("quality") != "bad":
                row["quality"] = v.quality
                row["quality_reason"] = v.reason
                if v.quality == "bad":
                    # ADR-132 D3. The reading is not deleted — the row stays and
                    # the number goes, so SQL's own `avg` excludes it and a
                    # renderer draws the gap it actually is.
                    row["value"] = None
                    report["nulled"] += 1
                else:
                    report["flagged"] += 1
                report["reasons"][v.reason] = report["reasons"].get(v.reason, 0) + 1
            inner(row)
        if key is not None:
            done.add(key)
        held = []
        report["held"] = 0

    def _do(row: dict[str, Any]) -> None:
        nonlocal key
        this = (row.get("site"), row.get("feed"), row.get("ts"))
        if key is not None and this != key:
            _emit()
            if this in done:
                # The contiguity assumption above is violated. Counted, not
                # raised: refusing mid-run would abandon a conform pass over
                # otherwise good data, and a silent partial judgement is the
                # thing that must not happen quietly.
                report["reopened"] += 1
        key = this
        held.append(row)
        report["held"] = len(held)

    def _flush() -> None:
        _emit()
        # Reported at the end, because a channel missing from one frame is
        # normal — instruments report at different cadences. Only a channel
        # missing from EVERY frame is evidence the name is wrong.
        report["never_seen"] = sorted(named - seen)

    _do.flush = _flush  # type: ignore[attr-defined]
    return _do, report


#: What an unstated column means when a normalizer leaves it out.
_SIGNAL_DEFAULTS: dict[str, Any] = {
    "unit": None,
    # ADR-132: the emitter contract validates quality against
    # ("good", "uncertain", "bad") and refuses anything else,
    # so the platform defaulting to 'ok' was writing a value
    # its own published contract would reject. It surfaced as
    # exactly one row in seventy million.
    "quality": "good",
    "source_class": "measured",
    "model_ref": None,
    "basis": "live",
    # Absent, not zero. Zero uncertainty is a claim of perfect
    # precision; a source that said nothing made no claim.
    "uncertainty": None,
    "role": None,
    # Unstated, not a positive claim of 'raw'.
    "derivation": None,
    # NULL is the normal case: most readings have nothing
    # diagnosed about them, and a default here would put a
    # diagnosis on seventy million rows nobody diagnosed.
    "quality_reason": None,
}

_SIGNAL_COLUMNS = (
    "site, feed, channel, ts, value, unit, quality, source_class, schema_ref, "
    "row_hash, model_ref, basis, uncertainty, role, derivation, quality_reason"
)
_SIGNAL_VALUES = (
    "%(site)s, %(feed)s, %(channel)s, %(ts)s, %(value)s, %(unit)s, "
    "%(quality)s, %(source_class)s, %(schema_ref)s, %(row_hash)s, "
    "%(model_ref)s, %(basis)s, %(uncertainty)s, %(role)s, %(derivation)s, "
    "%(quality_reason)s"
)

_SIGNAL_INSERT = f"""INSERT INTO {SILVER_READINGS}
       ({_SIGNAL_COLUMNS})
       VALUES ({_SIGNAL_VALUES})
       """

#: The same insert with the conform's stamps (ADR-206): the content hash, the
#: version of the logic that produced the row, and when it was written. The
#: stamps are written whenever the columns exist, before the identity index
#: does, so a node that later collapses duplicates has a real "newest conform"
#: to keep for every row written from this release on.
_STAMPED_INSERT = f"""INSERT INTO {SILVER_READINGS}
       ({_SIGNAL_COLUMNS}, content_hash, conform_version, conformed_at)
       VALUES ({_SIGNAL_VALUES}, %(content_hash)s, %(conform_version)s, now())
       """

_STAMP_SET = ", content_hash = excluded.content_hash, conform_version = excluded.conform_version, conformed_at = excluded.conformed_at"

#: The upsert on READING IDENTITY (ADR-206), once the index exists.
#:
#: ``DO UPDATE ... WHERE`` writes only a reading whose content differs, so an
#: identical re-conform writes no tuple, and a corrected one replaces the row in
#: place. The content comparison is column by column for rows that predate the
#: ``content_hash`` column (NULL there), and also by hash once a row has one,
#: which is what catches a change in the structured uncertainty terms that no
#: column carries.
#:
#: ``row_hash`` is never in the SET: it names the bronze row the reading first
#: arrived as, the companion table joins on it, and it is still the (legacy)
#: primary key. ``RETURNING (xmax = 0)`` tells an insert from a replace; an
#: unchanged reading returns no row at all.
_IDENTITY_CONFLICT = (
    f"ON CONFLICT ({', '.join(IDENTITY_COLUMNS)}) DO UPDATE SET "
    + ", ".join(f"{c} = excluded.{c}" for c in REPLACE_COLUMNS)
    + " WHERE ("
    + ", ".join(f"{SILVER_READINGS}.{c}" for c in CONTENT_COLUMNS)
    + ") IS DISTINCT FROM ("
    + ", ".join(f"excluded.{c}" for c in CONTENT_COLUMNS)
    + f") OR ({SILVER_READINGS}.content_hash IS NOT NULL"
    f" AND {SILVER_READINGS}.content_hash IS DISTINCT FROM excluded.content_hash)"
    " RETURNING (xmax = 0) AS inserted, row_hash"
)

#: A rebuild whose logic moved a bronze reading to a different identity (a feed
#: renamed, a source_class corrected) would otherwise collide on the legacy
#: transport key: same ``row_hash`` and channel, different reading. The old row
#: is the same bronze reading under its old identity, so it goes, and the new
#: one is inserted. Only on a rebuild, and only an index probe per row.
#
# contract: delete with the transport key, when signals_pkey is dropped.
_REIDENTIFY_PARTITIONED = (
    f"DELETE FROM {SILVER_READINGS} WHERE row_hash = %(row_hash)s AND channel = %(channel)s "
    "AND ts = %(ts)s::timestamptz AND (site, feed, source_class) IS DISTINCT FROM "
    "(%(site)s::text, %(feed)s::text, %(source_class)s::text)"
)
_REIDENTIFY_PLAIN = (
    f"DELETE FROM {SILVER_READINGS} WHERE row_hash = %(row_hash)s AND channel = %(channel)s "
    "AND (site, feed, ts, source_class) IS DISTINCT FROM "
    "(%(site)s::text, %(feed)s::text, %(ts)s::timestamptz, %(source_class)s::text)"
)


@dataclass(frozen=True)
class _Binding:
    """How this cursor's writes are shaped: which key, which layout."""

    sql: str
    partitioned: bool
    identity: bool
    stamped: bool
    reidentify: str | None = None


def _bind(
    cur, *, rederive: bool, time_partitioned: bool | None, identity: bool | None = None
) -> _Binding:
    """Probe the table once and return the statement for every write."""
    from . import reading_identity as _ri

    partitioned = time_partitioned
    probe = None
    connection = getattr(cur, "connection", None)
    if connection is not None:
        probe = connection.cursor()
    if partitioned is None:
        from .timeseries import is_time_partitioned

        partitioned = is_time_partitioned(probe) if probe is not None else False
    if identity is None:
        identity = _ri.has_identity_key(probe) if probe is not None else False
    stamped = identity or (_ri.has_stamp_columns(probe) if probe is not None else False)
    if identity:
        return _Binding(
            sql=_STAMPED_INSERT + _IDENTITY_CONFLICT,
            partitioned=bool(partitioned),
            identity=True,
            stamped=True,
            reidentify=(_REIDENTIFY_PARTITIONED if partitioned else _REIDENTIFY_PLAIN) if rederive else None,
        )
    # Legacy: the transport key, exactly as before reading identity. A
    # time-partitioned table (timeseries.py) keys on (row_hash, channel, ts):
    # TimescaleDB requires the partition column in every unique index. Same
    # uniqueness, since row_hash hashes the row's ts.
    conflict = _REDERIVE_CONFLICT if rederive else _INSERT_CONFLICT
    if rederive and stamped:
        conflict = conflict.replace(" WHERE (", _STAMP_SET + " WHERE (", 1)
    if partitioned:
        conflict = conflict.replace(
            "ON CONFLICT (row_hash, channel)", "ON CONFLICT (row_hash, channel, ts)", 1
        )
    insert = _STAMPED_INSERT if stamped else _SIGNAL_INSERT
    return _Binding(sql=insert + conflict, partitioned=bool(partitioned), identity=False, stamped=stamped)


def _bind_signals(cur, *, rederive: bool, time_partitioned: bool | None) -> tuple[str, bool]:
    """The INSERT for silver.signals and whether the table is time-partitioned."""
    b = _bind(cur, rederive=rederive, time_partitioned=time_partitioned)
    return b.sql, b.partitioned


def _params(row: dict[str, Any], binding: _Binding) -> dict[str, Any]:
    params = {**_SIGNAL_DEFAULTS, **row}
    if binding.stamped:
        from .reading_identity import content_hash

        params.setdefault("conform_version", None)
        params["content_hash"] = content_hash(params)
    return params


def _companion_has_rows(cur) -> bool:
    try:
        connection = getattr(cur, "connection", None)
        probe = connection.cursor() if connection is not None else cur
        probe.execute(_silver_bind(probe, f"SELECT to_regclass('{SILVER_READING_TERMS}') IS NOT NULL"))
        if not probe.fetchone()[0]:
            return False
        probe.execute(_silver_bind(probe, "SELECT EXISTS (SELECT 1 FROM silver.signal_uncertainty)"))
        return bool(probe.fetchone()[0])
    except Exception:  # noqa: BLE001 - no companion means nothing to clear
        return False


def _clear_terms(cur, row: dict[str, Any], *, with_ts: bool) -> None:
    """A replaced reading's old terms go, so its new ones are the only ones."""
    if with_ts:
        cur.execute(
            _silver_bind(cur, f"DELETE FROM {SILVER_READING_TERMS} WHERE row_hash = %s AND channel = %s AND ts = %s"),
            (row.get("row_hash"), row.get("channel"), row.get("ts")),
        )
    else:
        cur.execute(
            _silver_bind(cur, f"DELETE FROM {SILVER_READING_TERMS} WHERE row_hash = %s AND channel = %s"),
            (row.get("row_hash"), row.get("channel")),
        )


def _after_identity_write(
    cur, row: dict[str, Any], result: Any, binding: _Binding, counts: dict[str, int], companion: bool
) -> str:
    """Count one identity upsert and keep its uncertainty terms consistent."""
    if result is None:
        counts["unchanged"] += 1
        return "unchanged"
    inserted, stored_hash = bool(result[0]), result[1]
    kind = "inserted" if inserted else "replaced"
    counts[kind] += 1
    # The terms join on the row_hash silver STORED, which on a replace is the
    # first arrival's, not this row's.
    stored = {**row, "row_hash": stored_hash}
    if not inserted and companion:
        _clear_terms(cur, stored, with_ts=binding.partitioned)
    _write_terms(cur, stored, with_ts=binding.partitioned)
    return kind


def _new_counts() -> dict[str, int]:
    return {"inserted": 0, "replaced": 0, "unchanged": 0, "reidentified": 0}


def pg_upsert(
    cur, *, rederive: bool = False, time_partitioned: bool | None = None
) -> Callable[[dict[str, Any]], None]:
    """Bind ``upsert`` to a psycopg cursor.

    With the reading-identity index (ADR-206) every write is an upsert on
    ``(site, feed, channel, ts, source_class)``: inserted, replaced when the
    content differs, untouched when identical. ``rederive`` then only adds the
    re-identify step a rebuild needs. The returned callable carries ``counts``.

    Without it (a populated node before its migration), the legacy transport
    key: ``rederive=False`` skips a row already present; ``rederive=True``
    applies the declarations again to rows already written, changing only
    :data:`REDERIVABLE_COLUMNS` and only where something actually differs.

    One statement per reading; for volume use :func:`pg_upsert_batched`.
    """
    binding = _bind(cur, rederive=rederive, time_partitioned=time_partitioned)
    counts = _new_counts()
    companion = binding.identity and _companion_has_rows(cur)

    def _do(row: dict[str, Any]) -> None:
        params = _params(row, binding)
        if binding.reidentify:
            cur.execute(_silver_bind(cur, binding.reidentify), params)
            counts["reidentified"] += max(cur.rowcount or 0, 0)
        cur.execute(_silver_bind(cur, binding.sql), params)
        if binding.identity:
            result = cur.fetchone()
            _after_identity_write(cur, params, result, binding, counts, companion)
            # `rowcount` is what the counting wrapper reads; keep it honest
            # after the term writes above changed it.
            _do.last_changed = result is not None  # type: ignore[attr-defined]
        else:
            _write_terms(cur, row, with_ts=binding.partitioned)

    _do.counts = counts  # type: ignore[attr-defined]
    _do.binding = binding  # type: ignore[attr-defined]
    return _do


class _BatchedUpsert:
    """Callable like :func:`pg_upsert`'s result; writes every ``size`` rows.

    Call :meth:`flush` at the end: rows still buffered are not written until
    then. Measured 2026-10-08 against a local TimescaleDB: one statement per
    reading ran at about 1,770 readings/s, ``executemany`` in batches at about
    26,000/s, so a producing site's day conforms in under a minute instead of
    about seven.
    """

    def __init__(
        self,
        cur,
        binding: _Binding,
        size: int,
        on_changed: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.cur, self.binding = cur, binding
        self.partitioned = binding.partitioned
        self.size = max(1, int(size))
        self.on_changed = on_changed
        self.counts = _new_counts()
        self._companion = binding.identity and _companion_has_rows(cur)
        if binding.identity:
            self.sql = binding.sql  # already RETURNING
        else:
            # One rowcount covers a whole batch, so which rows changed comes from
            # RETURNING: a row is returned only when inserted, or re-derived and
            # actually different.
            self.sql = binding.sql + " RETURNING row_hash, channel" if on_changed else binding.sql
        self._rows: list[dict[str, Any]] = []

    def __call__(self, row: dict[str, Any]) -> None:
        self._rows.append(row)
        if len(self._rows) >= self.size:
            self.flush()

    def flush(self) -> None:
        rows, self._rows = self._rows, []
        if not rows:
            return
        params = [_params(r, self.binding) for r in rows]
        if self.binding.identity:
            self._flush_identity(rows, params)
            return
        if self.on_changed is None:
            self.cur.executemany(_silver_bind(self.cur, self.sql), params)
        else:
            self.cur.executemany(_silver_bind(self.cur, self.sql), params, returning=True)
            changed: set[tuple[Any, Any]] = set()
            while True:
                changed.update((h, c) for h, c in self.cur.fetchall())
                if not self.cur.nextset():
                    break
            for r in rows:
                key = (r.get("row_hash"), r.get("channel"))
                if key in changed:
                    # once per key: the same reading twice in one batch was
                    # written once
                    changed.discard(key)
                    self.on_changed({**r, "_write": "inserted"})
        # After the signals: the terms' foreign key needs them to exist.
        for r in rows:
            _write_terms(self.cur, r, with_ts=self.partitioned)

    def _flush_identity(self, rows: list[dict[str, Any]], params: list[dict[str, Any]]) -> None:
        if self.binding.reidentify:
            self.cur.executemany(_silver_bind(self.cur, self.binding.reidentify), params)
            self.counts["reidentified"] += max(self.cur.rowcount or 0, 0)
        # One result per row, in order: a row back means inserted or replaced,
        # none means the reading was already there with identical content.
        self.cur.executemany(_silver_bind(self.cur, self.sql), params, returning=True)
        results: list[Any] = []
        while True:
            results.append(self.cur.fetchone())
            if not self.cur.nextset():
                break
        for p, result in zip(params, results, strict=True):
            kind = _after_identity_write(
                self.cur, p, result, self.binding, self.counts, self._companion
            )
            if kind != "unchanged" and self.on_changed is not None:
                self.on_changed({**p, "_write": kind})


def pg_upsert_batched(
    cur,
    *,
    size: int = 2000,
    rederive: bool = False,
    time_partitioned: bool | None = None,
    on_changed: Callable[[dict[str, Any]], None] | None = None,
) -> _BatchedUpsert:
    """:func:`pg_upsert` that sends ``size`` rows per round trip.

    Same statement, conflict key and uncertainty terms. The caller must call
    ``.flush()`` before committing. ``on_changed`` is called, at flush, with
    each row the database actually inserted or replaced (``row["_write"]``
    says which); ``.counts`` holds inserted / replaced / unchanged.
    """
    binding = _bind(cur, rederive=rederive, time_partitioned=time_partitioned)
    return _BatchedUpsert(cur, binding, size, on_changed)


def _write_terms(cur, row: dict[str, Any], *, with_ts: bool = False) -> None:
    """Write a normalizer's structured uncertainty sources, if it declared any.

    A normalizer supplies ``uncertainty_terms`` as a mapping of symbol to
    coefficient, or to ``(coefficient, independent)`` when the source is a
    per-reading draw rather than a shared systematic.

    Silent when absent, which is the overwhelming majority: this is additive
    and no existing normalizer changes. A normalizer that declares nothing
    still gets the scalar column and the bound that follows from it.

    ``DO NOTHING`` on conflict, matching the signal row. Re-conforming the
    same bronze record is idempotent, and correcting a term is a DECLARATION
    rather than an update — silver is rebuildable from bronze and provenance
    is immutable (ADR-027), so an in-place edit here would be the one write
    in this path with no audit trail.
    """
    terms = row.get("uncertainty_terms")
    if not terms:
        return
    row_hash = row.get("row_hash")
    channel = row.get("channel")
    if row_hash is None or channel is None:
        # Unreachable through conform_rows, which sets both. A term with no
        # signal to attach to is dropped rather than orphaned, because the
        # foreign key would refuse it anyway and the refusal would sink the
        # whole record.
        return
    for symbol, spec in terms.items():
        if isinstance(spec, (tuple, list)):
            coefficient, independent = spec[0], bool(spec[1]) if len(spec) > 1 else False
        elif isinstance(spec, dict):
            coefficient = spec.get("coefficient")
            independent = bool(spec.get("independent", False))
        else:
            coefficient, independent = spec, False
        if coefficient is None:
            # A declared symbol with no magnitude is not a zero-magnitude
            # source. Skipping it leaves the row's scalar to speak, which is
            # honest; writing 0.0 would claim the source contributes nothing.
            continue
        if with_ts:
            cur.execute(
                _silver_bind(cur, f"""INSERT INTO {SILVER_READING_TERMS}
                   (row_hash, channel, ts, symbol, coefficient, independent)
                   VALUES (%s, %s, %s, %s, %s, %s)
                   ON CONFLICT (row_hash, channel, ts, symbol) DO NOTHING"""),
                (row_hash, channel, row.get("ts"), str(symbol), float(coefficient), independent),
            )
            continue
        cur.execute(
            _silver_bind(cur, f"""INSERT INTO {SILVER_READING_TERMS}
               (row_hash, channel, symbol, coefficient, independent)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (row_hash, channel, symbol) DO NOTHING"""),
            (row_hash, channel, str(symbol), float(coefficient), independent),
        )


from .discovery import (  # noqa: E402 — re-export after the module's own defs
    NORMALIZER_GROUP,
    PORTFOLIO_GROUP,
    portfolio_distributions,
    register_discovered,
)

# --- applying the DDL safely -------------------------------------------------
#
# `CREATE OR REPLACE VIEW` can only APPEND columns. Postgres refuses any other
# reshape, and it refuses in three different ways depending on what changed.
# The recovery is the same for all three — drop the view and create it again —
# and it lived inside one skill, so the site's nightly conformance, which
# applies this DDL directly, never reached it. That is how a live node spent
# three consecutive nights failing on:
#
#     psycopg.errors.InvalidTableDefinition: cannot drop columns from view
#
# while the code that knows how to recover sat one import away.

#: Reshapes that are safe to repair by dropping and recreating the view: the
#: new definition has the same columns in a different order, or renamed. No
#: column disappears, so nothing downstream loses a field it was reading.
VIEW_REPAIRABLE_REFUSALS = ("cannot change name of view column",)

#: Reshapes that must NOT be repaired automatically. Both mean the incoming
#: definition has LESS in it than the view already deployed, and the usual
#: cause is not drift — it is an older platform version writing over a view a
#: newer one created.
#:
#: Observed live: a node's nightly conformance ran on axiom 0.47.0 while the
#: gold view had been created by 0.58.x. 0.47.0's definition carries the ten
#: base columns; the live view carries thirteen. Dropping and recreating would
#: have silently removed `role`, `uncertainty` and `derivation` from a view the
#: dashboards read, and the nightly job would have fought the serving version
#: for the view's shape indefinitely.
VIEW_DOWNGRADE_REFUSALS = (
    "cannot drop columns from view",
    "cannot change data type of view column",
)

#: Every refusal, for callers that only need to know it was a shape conflict.
VIEW_RESHAPE_REFUSALS = VIEW_REPAIRABLE_REFUSALS + VIEW_DOWNGRADE_REFUSALS


class ViewDowngradeRefused(RuntimeError):
    """A view would lose columns if recreated — refused rather than repaired."""


def is_view_reshape_conflict(message: str) -> bool:
    """Is this Postgres saying "I cannot replace that view in place"?"""
    return any(n in str(message) for n in VIEW_RESHAPE_REFUSALS)


def is_view_downgrade(message: str) -> bool:
    """Would recreating lose something the live view has?

    The distinction is the whole point. A reorder is a repair; a narrowing is
    an older version overwriting a newer one, and the right response is to stop
    and say so rather than to make the error go away.
    """
    return any(n in str(message) for n in VIEW_DOWNGRADE_REFUSALS)


def view_name_of(stmt: str) -> str | None:
    """``gold.signals`` out of a CREATE OR REPLACE VIEW statement."""
    import re

    m = re.search(r"CREATE\s+OR\s+REPLACE\s+VIEW\s+([A-Za-z0-9_.\"]+)", stmt, re.I)
    return m.group(1) if m else None


class ViewDependencyRefused(RuntimeError):
    """A view had to be recreated and something outside this DDL reads it."""


_DEPENDENT_VIEWS = """
WITH RECURSIVE dep AS (
    SELECT c.oid, 0 AS depth
      FROM pg_class c
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = %s AND c.relname = %s
    UNION ALL
    SELECT r.ev_class, dep.depth + 1
      FROM dep
      JOIN pg_depend d  ON d.refobjid = dep.oid
      JOIN pg_rewrite r ON r.oid = d.objid
     WHERE r.ev_class <> dep.oid AND dep.depth < 10
)
SELECT n.nspname || '.' || c.relname AS qualified, max(dep.depth) AS depth
  FROM dep
  JOIN pg_class c     ON c.oid = dep.oid
  JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE c.relkind = 'v' AND dep.depth > 0
 GROUP BY 1
 ORDER BY depth DESC
"""

_PRIVILEGES = """
SELECT CASE WHEN a.grantee = 0 THEN 'PUBLIC'
            ELSE quote_ident(pg_get_userbyid(a.grantee)) END,
       a.privilege_type,
       a.is_grantable
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  CROSS JOIN LATERAL aclexplode(c.relacl) a
 WHERE n.nspname = %s AND c.relname = %s
"""


def _split(qualified: str) -> tuple[str, str]:
    schema, _, name = qualified.partition(".")
    return schema.strip('"'), name.strip('"')


def dependent_views(cur, qualified: str) -> list[str]:
    """Views that read this one, the furthest downstream first.

    Which is also the order they have to be dropped in, and the reverse of the
    order they come back.
    """
    cur.execute(_silver_bind(cur, _DEPENDENT_VIEWS), _split(qualified))
    return [r[0] for r in cur.fetchall()]


def privileges_of(cur, qualified: str) -> list[tuple[str, str, bool]]:
    """``(grantee, privilege, grantable)`` as currently granted."""
    cur.execute(_silver_bind(cur, _PRIVILEGES), _split(qualified))
    return [(r[0], r[1], bool(r[2])) for r in cur.fetchall()]


def restore_privileges(cur, qualified: str, privileges) -> None:
    """Re-grant what a dropped relation had.

    A view's ACL dies with the view, and nothing in Postgres brings it back.
    On an install with a read-only role this is the difference between a
    migration and an outage for every reader of that role, and it would show
    up as "permission denied" somewhere else entirely, hours later.
    """
    for grantee, privilege, grantable in privileges:
        cur.execute(
            _silver_bind(cur, f"GRANT {privilege} ON {qualified} TO {grantee}"
            + (" WITH GRANT OPTION" if grantable else ""))
        )


def apply_conformance_ddl(cur, statements) -> list[str]:
    """Execute conformance DDL, recreating any view that cannot be replaced.

    Returns the views that had to be dropped and recreated, so a caller can
    report it — a silent drop-and-recreate of a view is indistinguishable from
    a bug the first time someone notices the dependent objects went away.

    **A drop is only ever attempted for a reshape refusal.** Any other error
    propagates: dropping a view in response to, say, a permission error would
    turn a visible failure into data loss.

    **The drop is never CASCADE.** A view that something else depends on is
    dropped only when this same DDL run is going to recreate that dependent
    too, which it can check because every statement names the view it creates.
    Anything else is a migration decision for a human and is refused by name.
    Proven by `feed` becoming `feed`: `gold.ingest_stale` reads
    `gold.ingest_freshness`, so recreating the second means recreating the
    first, and CASCADE would have deleted it silently.

    **Privileges are carried across the drop.** A view's ACL dies with the
    view and nothing brings it back. An install with a read-only role would
    have lost every grant on the recreated views, and found out as "permission
    denied" somewhere else entirely, hours later.
    """
    planned = {view_name_of(s) for s in statements}
    planned.discard(None)
    recreated: list[str] = []
    held: dict[str, list[tuple[str, str, bool]]] = {}

    for stmt in statements:
        try:
            cur.execute(_silver_bind(cur, stmt))
        except Exception as exc:  # noqa: BLE001 — re-raised unless it is a repairable reshape
            name = view_name_of(stmt)
            if not name or not is_view_reshape_conflict(exc):
                raise
            if is_view_downgrade(exc):
                raise ViewDowngradeRefused(
                    f"refusing to recreate {name}: the definition being applied has "
                    f"fewer or differently-typed columns than the view already "
                    f"deployed, so dropping and recreating would REMOVE fields that "
                    f"downstream consumers read. This is normally version skew — an "
                    f"older platform version applying DDL over a view a newer one "
                    f"created. Upgrade the caller to the version that owns this "
                    f"schema rather than letting it narrow the view. "
                    f"Postgres said: {exc}"
                ) from exc

            dependents = dependent_views(cur, name)
            unplanned = [d for d in dependents if d not in planned]
            if unplanned:
                raise ViewDependencyRefused(
                    f"refusing to recreate {name}: {', '.join(unplanned)} read(s) it "
                    f"and nothing in this DDL recreates them, so dropping it would "
                    f"delete them. Add them to the conformance DDL, or migrate them "
                    f"by hand first. Postgres said: {exc}"
                ) from exc

            for target in [name, *dependents]:
                held.setdefault(target, privileges_of(cur, target))
            # Furthest downstream first, which is the only order Postgres will
            # accept without CASCADE. They come back further down this same
            # list, which is what `planned` just established.
            for dependent in dependents:
                cur.execute(_silver_bind(cur, f"DROP VIEW IF EXISTS {dependent}"))
            cur.execute(_silver_bind(cur, f"DROP VIEW IF EXISTS {name}"))
            cur.execute(_silver_bind(cur, stmt))
            recreated.append(name)

    for target, privileges in held.items():
        restore_privileges(cur, target, privileges)
    return recreated


from . import schema_state  # noqa: E402,F401

__all__ = [
    "schema_state",
    "pg_upsert_batched",
    "GOLD_SIGNALS_APPENDED_COLUMNS",
    "GOLD_SIGNALS_BASE_COLUMNS",
    "GOLD_SIGNALS_COLUMNS",
    "GOLD_SIGNALS_DDL",
    "NORMALIZER_GROUP",
    "Normalizer",
    "NormalizerRegistry",
    "PORTFOLIO_GROUP",
    "SILVER_DDL",
    "SILVER_SIGNALS_DDL",
    "SILVER_SIGNAL_UNCERTAINTY_DDL",
    "SILVER_UNCERTAINTY_BUDGET_DDL",
    "VIEW_DOWNGRADE_REFUSALS",
    "VIEW_REPAIRABLE_REFUSALS",
    "VIEW_RESHAPE_REFUSALS",
    "ViewDependencyRefused",
    "ViewDowngradeRefused",
    "apply_conformance_ddl",
    "conform_rows",
    "is_view_downgrade",
    "is_view_reshape_conflict",
    "view_name_of",
    "pg_upsert",
    "portfolio_distributions",
    "register_discovered",
]
