# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A lane database no registry record names is adopted, then tidied like any other.

The lane registry started recording each released lane's database only recently, so the
databases of lanes released before that sit on the local server with nothing naming
them, and KEEL (which drops only what the registry attributes) never reclaimed them. KEEL
now adopts such an orphan: a database named by the lane rule (``axiom_lane_<slug>`` or
``axiom_dev_<slug>``), that no current lane claims, that no released lane already names,
that nothing is connected to, and whose checkout is nowhere in the workspace. Adopting it
records it as a released lane's database with ``released_at`` = the moment it was found,
so the workday grace runs from discovery, never retroactively; from there the existing
path (verified archive, then drop, with every guard) applies unchanged.

No real database or lane is touched: the registry is a file under the test's own
directory and the database runner is a fake.

- LT-O1: at tidy an orphan is adopted with released_at = now and the note "adopted orphan",
  and the summary says how many and when they become eligible.
- LT-O2: never adopted: a claimed database, one whose checkout exists, one with open
  connections, one not named by the lane rule, the platform's own, one a released lane
  already names.
- LT-O3: cautious adopts nothing; the orphans are listed as proposals.
- LT-O5: the reclaim report lists orphans and says what KEEL will do at this level.
- LT-O4: an adopted orphan is archived then dropped only after the grace, through the
  existing path.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from axiom.extensions.builtins.hygiene import lane_tidy, tidiness
from axiom.extensions.builtins.lane.registry import Lane, Registry

DAY = 86400.0
NOW = 1_800_000_000.0  # a Friday


class FakeServer:
    def __init__(self, existing, connections=None):
        self.existing = set(existing)
        self.connections_by = dict(connections or {})
        self.dropped: list[str] = []

    def list_databases(self):
        return set(self.existing)

    def exists(self, name):
        return name in self.existing

    def connections(self, name):
        return self.connections_by.get(name, 0)

    def tables(self, name):
        return {"public.t"}

    def dump(self, name, path: Path):
        path.write_text("dump of " + name)

    def listed_tables(self, path: Path):
        return {"public.t"}

    def drop(self, name):
        self.dropped.append(name)
        self.existing.discard(name)


@pytest.fixture
def ws(tmp_path):
    reg = Registry(tmp_path / "lanes.json")
    (tmp_path / "present").mkdir()  # a checkout that still exists
    reg.claim(Lane(name="live", front=8812, api=8813, database="axiom_lane_live",
                   branch="feat/live", root=str(tmp_path / "present")))
    state = tmp_path / "state"
    state.mkdir()
    return reg, state, tmp_path


def _tidy(ws, level, db, now=NOW, protected=frozenset({"axiom_db"})):
    reg, state, root = ws
    return lane_tidy.tidy_lanes(
        registry=reg, tidiness=tidiness.preset(level), state_dir=state, workspace=root,
        venvs=[], branch_landed=lambda b: False, db=db, protected_databases=set(protected), now=now,
    )


# LT-O1
def test_an_orphan_is_adopted_from_the_moment_it_was_found(ws):
    reg, _, _ = ws
    db = FakeServer({"axiom_dev_old_work", "axiom_lane_live"})
    out = _tidy(ws, "tidy", db)
    entry = reg.released()["old_work"]
    assert entry["database"] == "axiom_dev_old_work"
    assert entry["released_at"] == NOW and entry["note"] == "adopted orphan"
    assert out.adopted == ["axiom_dev_old_work"] and db.dropped == []
    assert "1 database" in out.summary and "Wed" in out.summary


# LT-O2
def test_an_orphan_is_never_adopted_without_full_evidence(ws):
    reg, _, root = ws
    # a released lane already names this database: it is not an orphan
    reg.claim(Lane(name="done", front=8814, api=8815, database="axiom_dev_done",
                   branch="feat/done", root=str(root / "nowhere")))
    reg.release("done", now=NOW - DAY)
    db = FakeServer(
        {"axiom_lane_live", "axiom_dev_present", "axiom_dev_busy", "someone_elses_db", "axiom_db",
         "axiom_dev_done", "postgres"},
        connections={"axiom_dev_busy": 2},
    )
    out = _tidy(ws, "tidy", db)
    assert out.adopted == []
    released = reg.released()
    assert set(released) == {"done"} and released["done"].get("note") != "adopted orphan"


# LT-O3
def test_cautious_adopts_nothing_and_lists_the_orphans(ws):
    reg, _, root = ws
    db = FakeServer({"axiom_dev_old_work"})
    out = _tidy(ws, "cautious", db)
    assert out.adopted == [] and reg.released() == {}
    found = lane_tidy.find_orphans(registry=reg, db=db, workspace=root, protected_databases={"axiom_db"})
    assert found == ["axiom_dev_old_work"]


# LT-O4
def test_an_adopted_orphan_is_dropped_only_after_the_grace(ws, monkeypatch):
    from datetime import UTC

    monkeypatch.setattr(lane_tidy, "_LOCAL_ZONE", UTC)
    reg, state, _ = ws
    db = FakeServer({"axiom_dev_old_work"})
    _tidy(ws, "tidy", db)  # adopted on the Friday
    _tidy(ws, "tidy", db, now=NOW + 4 * DAY)  # Tuesday: inside three workdays
    assert db.dropped == []
    out = _tidy(ws, "tidy", db, now=NOW + 5 * DAY)  # Wednesday
    assert db.dropped == ["axiom_dev_old_work"] and "old_work" not in reg.released()
    assert any((state / lane_tidy.ARCHIVE_DIR).glob("axiom_dev_old_work-*.dump"))
    assert out.dropped[0]["database"] == "axiom_dev_old_work"


# LT-O5
def test_the_reclaim_report_lists_orphans(monkeypatch):
    from axiom.extensions.builtins.hygiene.skills import reclaim

    monkeypatch.setattr(reclaim, "_load_lanes", lambda: {})
    monkeypatch.setattr(reclaim, "_orphans", lambda: ["axiom_dev_old_work"])
    monkeypatch.setattr(tidiness, "current", lambda get=None: tidiness.preset("cautious"))
    value = reclaim.run({}, None).value
    assert value["orphans"] == ["axiom_dev_old_work"] and "proposal" in value["text"]
