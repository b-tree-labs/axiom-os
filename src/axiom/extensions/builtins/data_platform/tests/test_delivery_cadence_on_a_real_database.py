# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""B6 on a real database: conform's delivery bookkeeping and the gold columns that publish it.

Time is moved by rewriting the stamps between passes, so the quiet before each pass is exact.

- D1  a feed delivered once a day has a delivery gap of a day, and gold's stale list leaves it
      out 33 h after its newest reading.
- D2  a batch conform takes in over two passes minutes apart is one delivery.
- D3  a feed whose writes keep coming for over an hour is continuous: its delivery gap is zero.
- D4  a live feed back after a months-long outage is not mistaken for a monthly batch.
"""

from __future__ import annotations

import pytest

psycopg = pytest.importorskip("psycopg")

from axiom.extensions.builtins.data_platform.conformance import (  # noqa: E402
    GOLD_SIGNALS_DDL,
    SILVER_DDL,
    apply_conformance_ddl,
    catalogue,
)

from . import timescale_container  # noqa: E402

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def url():
    name, dsn = timescale_container.start()
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        apply_conformance_ddl(cur, SILVER_DDL + GOLD_SIGNALS_DDL)
        catalogue.ensure_schema(cur)
    yield dsn
    timescale_container.stop(name)


def _pass(cur, feed, *, rows=1440, quiet=None, newest_age="33 hours"):
    """One conform pass that wrote *rows* for *feed*, after *quiet* since the previous pass."""
    if quiet is not None:
        cur.execute(
            "UPDATE gold.signal_catalogue SET delivered_at = delivered_at - %s::interval,"
            " delivery_started_at = delivery_started_at - %s::interval WHERE feed = %s",
            (quiet, quiet, feed),
        )
    cur.execute("SELECT now() - %s::interval - interval '1 day', now() - %s::interval", (newest_age, newest_age))
    first, last = cur.fetchone()
    catalogue.record(cur, "s", [{"feed": feed, "channel": "a", "unit": "u", "rows": rows,
                                 "first": first, "last": last}])


def _gap_hours(cur, feed):
    cur.execute("SELECT extract(epoch FROM delivery_gap) / 3600 FROM gold.ingest_freshness WHERE feed = %s",
                (feed,))
    got = cur.fetchone()[0]
    return None if got is None else round(float(got), 2)


def test_d1_a_daily_batch_has_a_one_day_delivery_gap(url):
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        _pass(cur, "nightly")
        assert _gap_hours(cur, "nightly") is None, "one delivery says nothing about a cadence"
        _pass(cur, "nightly", quiet="24 hours")
        assert _gap_hours(cur, "nightly") == 24.0
        _pass(cur, "nightly", quiet="24 hours")
        assert _gap_hours(cur, "nightly") == 24.0
        cur.execute("SELECT count(*) FROM gold.ingest_stale WHERE feed = 'nightly'")
        assert cur.fetchone()[0] == 0, "a healthy nightly batch is not on gold's stale list"
        _pass(cur, "nightly", quiet="48 hours", rows=2880)
        assert _gap_hours(cur, "nightly") == 30.0, "a missed batch moves the average a quarter of the way"


def test_d2_a_batch_taken_in_over_two_passes_is_one_delivery(url):
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        _pass(cur, "split")
        _pass(cur, "split", quiet="24 hours")
        _pass(cur, "split", quiet="5 minutes")
        assert _gap_hours(cur, "split") == 24.0


def test_d3_writes_that_keep_coming_are_continuous(url):
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        _pass(cur, "live", rows=5, newest_age="1 minute")
        _pass(cur, "live", rows=5, quiet="3 hours", newest_age="1 minute")
        assert _gap_hours(cur, "live") == 3.0
        for _ in range(14):
            _pass(cur, "live", rows=5, quiet="5 minutes", newest_age="1 minute")
        assert _gap_hours(cur, "live") == 0.0


def test_d4_a_live_feed_back_from_an_outage_is_not_a_monthly_batch(url):
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        _pass(cur, "outage", rows=5, newest_age="1 minute")
        _pass(cur, "outage", rows=5, quiet="2 hours", newest_age="1 minute")
        _pass(cur, "outage", rows=5, quiet="2 hours", newest_age="1 minute")
        _pass(cur, "outage", rows=5, quiet="120 days", newest_age="1 minute")
        assert _gap_hours(cur, "outage") == 3.5, "the outage is capped at four times the usual gap"


def test_d0_a_write_that_landed_nothing_is_not_a_delivery(url):
    with psycopg.connect(url, autocommit=True) as conn, conn.cursor() as cur:
        _pass(cur, "idle")
        _pass(cur, "idle", quiet="24 hours")
        cur.execute("SELECT delivered_at FROM gold.signal_catalogue WHERE feed = 'idle'")
        before = cur.fetchone()[0]
        catalogue.record(cur, "s", [{"feed": "idle", "channel": "a", "unit": "u", "rows": 0, "touched": True,
                                     "first": None, "last": None}])
        cur.execute("SELECT delivered_at FROM gold.signal_catalogue WHERE feed = 'idle'")
        assert cur.fetchone()[0] == before
        assert _gap_hours(cur, "idle") == 24.0
