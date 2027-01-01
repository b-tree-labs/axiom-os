# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""An adoption never hands a role rows its row-level security kept from it.

Grants say who may read a table; policies say which rows each reader sees. The rehearsal of
the readings conversion (2026-12-04) found the swap carrying the grants and leaving the
policies on the old table: afterwards one kit's role read another site's readings, 100 of 100,
through the new table and through the view over it, where it had read none before.

The policies cannot simply be carried: TimescaleDB refuses compression on a table with row
security and row security on a compressed hypertable (2.17.2). So a table with row-level
security is refused, at the estimate and again at the swap, until its isolation lives elsewhere.

Against a real TimescaleDB (a ``tsdb-*`` container; never the developer's database).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.data_platform.timeseries import adopt
from axiom.extensions.builtins.data_platform.timeseries.contract import TimeseriesContract

from .conftest import SCHEMA

WINDOW = timedelta(hours=12)


def _contract() -> TimeseriesContract:
    return TimeseriesContract(
        schema=SCHEMA, table="readings", identity=("site", "feed", "channel"), chunk_interval=WINDOW
    )


@pytest.fixture
def two_kits(db):
    """A plain readings table for two sites, a role per site, each allowed only its own rows."""
    tag = uuid.uuid4().hex[:8]
    a, b = f"kit_a_{tag}", f"kit_b_{tag}"
    db.execute(
        f"CREATE TABLE {SCHEMA}.readings (site text NOT NULL, feed text NOT NULL, channel text NOT NULL, "
        f"ts timestamptz NOT NULL, value double precision, UNIQUE (site, feed, channel, ts))"
    )
    db.execute(f"CREATE INDEX readings_ts ON {SCHEMA}.readings (ts)")
    end = datetime.now(UTC) - timedelta(hours=2)
    db.execute(
        f"INSERT INTO {SCHEMA}.readings SELECT s, 'f', 'c', %s - make_interval(mins => i), i "
        f"FROM generate_series(0, 2999) i, unnest(ARRAY['site-a', 'site-b']) s",
        (end,),
    )
    db.execute(f"CREATE VIEW {SCHEMA}.readings_view AS SELECT * FROM {SCHEMA}.readings")
    for role, site in ((a, "site-a"), (b, "site-b")):
        db.execute(f"CREATE ROLE {role} NOLOGIN")
        db.execute(f"GRANT USAGE ON SCHEMA {SCHEMA} TO {role}")
        db.execute(f"GRANT SELECT ON {SCHEMA}.readings, {SCHEMA}.readings_view TO {role}")
        db.execute(
            f"CREATE POLICY {role}_rows ON {SCHEMA}.readings FOR SELECT TO {role} "
            f"USING (site = '{site}')"
        )
    db.execute(f"ALTER TABLE {SCHEMA}.readings ENABLE ROW LEVEL SECURITY")
    # a view runs with its owner's rights; security_invoker makes the reader's policies apply
    db.execute(f"ALTER VIEW {SCHEMA}.readings_view SET (security_invoker = true)")
    db.execute(f"ANALYZE {SCHEMA}.readings")
    yield a, b
    db.execute(f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE")
    for role in (a, b):
        db.execute(f"DROP OWNED BY {role}")
        db.execute(f"DROP ROLE IF EXISTS {role}")


def _sites_seen(db, role: str, relation: str) -> dict[str, int]:
    with db.transaction():
        db.execute(f"SET LOCAL ROLE {role}")
        rows = db.execute(
            f"SELECT site, count(*) FROM {SCHEMA}.{relation} GROUP BY site"
        ).fetchall()
    return dict(rows)


def test_the_estimate_refuses_a_table_with_row_level_security(db, two_kits):
    est = adopt.estimate(db, _contract(), sample_rows=1_000)
    assert not est.feasible
    assert any(
        "row-level security enabled; 2 polic" in b and "refuses compression" in b
        for b in est.blockers
    ), est.blockers


def test_the_copy_refuses_a_table_with_row_level_security(db, two_kits):
    a, b = two_kits
    with pytest.raises(adopt.AdoptionRefused, match="row-level security"):
        adopt.run(db, _contract())
    assert _sites_seen(db, a, "readings") == {"site-a": 3000}


def test_policies_added_during_the_copy_stop_the_swap(db, two_kits):
    """The swap is the last guard: policies that appear after the copy started still stop it.
    It rolls back, so the plain table stays in place with its policies and each kit still sees
    only its own rows."""
    a, b = two_kits
    db.execute(f"ALTER TABLE {SCHEMA}.readings DISABLE ROW LEVEL SECURITY")
    for role in two_kits:
        db.execute(f"DROP POLICY {role}_rows ON {SCHEMA}.readings")
    adopt.run(db, _contract())
    for role, site in ((a, "site-a"), (b, "site-b")):
        db.execute(
            f"CREATE POLICY {role}_rows ON {SCHEMA}.readings FOR SELECT TO {role} USING (site = '{site}')"
        )
    db.execute(f"ALTER TABLE {SCHEMA}.readings ENABLE ROW LEVEL SECURITY")
    with pytest.raises(adopt.AdoptionRefused, match="row-level security"):
        adopt.swap(db, _contract())
    assert adopt.row_security_of(db.cursor(), f"{SCHEMA}.readings").enabled
    for relation in ("readings", "readings_view"):
        assert _sites_seen(db, a, relation) == {"site-a": 3000}, relation
        assert _sites_seen(db, b, relation) == {"site-b": 3000}, relation


def test_a_table_without_row_level_security_is_not_held_back(db, two_kits):
    db.execute(f"ALTER TABLE {SCHEMA}.readings DISABLE ROW LEVEL SECURITY")
    a, _ = two_kits
    for role in two_kits:
        db.execute(f"DROP POLICY {role}_rows ON {SCHEMA}.readings")
    assert (
        adopt.row_security_refusal(adopt.row_security_of(db.cursor(), f"{SCHEMA}.readings"), "t")
        is None
    )
    assert not any(
        "row-level security" in b
        for b in adopt.estimate(db, _contract(), sample_rows=1_000).blockers
    )
