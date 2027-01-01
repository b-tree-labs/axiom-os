# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""KEEL finishes what a finished development lane leaves behind: the claim, then the database.

A lane is a checkout's ports and its own database on the shared local Postgres. When the
checkout is gone or its branch has landed, ``lane_reclaim.assess`` says so, but nothing
acted: the claim stayed in the registry and the database stayed on the server, one more
per finished branch. At ``balanced`` and ``tidy`` KEEL now releases the lane (reversible:
a released lane is claimed again in a second) and, once a grace period has passed, archives
its database with a dump it verifies and then drops it. ``cautious`` still only proposes.

No real database or lane is touched here: the registry is a file under the test's own
directory and the database runner is a fake.

- LT-1: cautious releases nothing and drops nothing.
- LT-2: balanced releases a finished lane and records when; its database stays inside the grace period.
- LT-3: past the grace period the database is dumped, the dump verified, then dropped; the act is recorded and one summary line says so.
- LT-4: the grace period is the level's, in workdays: five days on, tidy drops and balanced does not.
- LT-16: the grace counts workdays only: a lane released on a Friday is kept through Monday and
  Tuesday on tidy and dropped on Wednesday after the hour it was released.
- LT-5: a dump that does not verify means no drop, and the bad dump is removed.
- LT-6: a database with open connections is not dropped.
- LT-7: a protected database (the platform's, a server's own) is never dropped, even when a released lane named it.
- LT-8: a database a current lane claims is never dropped.
- LT-9: a run that does nothing says nothing.
- LT-10: archived dumps older than the level's archive retention are removed.
- LT-11: the registry remembers a released lane's database and when, and forgets it when the lane is claimed again.
- LT-12: KEEL's heartbeat runs the lane tidy after the worktree reap.
- LT-13: the tables a dump holds are read from `pg_restore --list`.
- LT-14: the reclaim report says whether KEEL acts at this level, which the post-merge hint follows.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from axiom.extensions.builtins.hygiene import lane_tidy, tidiness
from axiom.extensions.builtins.lane.registry import Lane, Registry

DAY = 86400.0
NOW = 1_800_000_000.0


class FakeDatabases:
    def __init__(self, existing=("axiom_lane_gone",), connections=None, dump_ok=True):
        self.existing = set(existing)
        self.connections_by = dict(connections or {})
        self.dump_ok = dump_ok
        self.dropped: list[str] = []
        self.dumped: list[str] = []

    def exists(self, name):
        return name in self.existing

    def connections(self, name):
        return self.connections_by.get(name, 0)

    def tables(self, name):
        return {"public.readings", "public.notes"}

    def dump(self, name, path: Path):
        self.dumped.append(name)
        path.write_text("dump of " + name)

    def listed_tables(self, path: Path):
        return {"public.readings", "public.notes"} if self.dump_ok else {"public.readings"}

    def drop(self, name):
        self.dropped.append(name)
        self.existing.discard(name)


@pytest.fixture
def setup(tmp_path):
    reg = Registry(tmp_path / "lanes.json")
    live = tmp_path / "live"
    live.mkdir()
    reg.claim(Lane(name="gone", front=8810, api=8811, database="axiom_lane_gone",
                   branch="feat/gone", root=str(tmp_path / "vanished")))
    reg.claim(Lane(name="live", front=8812, api=8813, database="axiom_lane_live",
                   branch="feat/live", root=str(live)))
    state = tmp_path / "state"
    state.mkdir()
    return reg, state, tmp_path


def _run(setup, level, *, db=None, now=NOW, protected=frozenset()):
    reg, state, ws = setup
    return lane_tidy.tidy_lanes(
        registry=reg, tidiness=tidiness.preset(level), state_dir=state, workspace=ws,
        venvs=[], branch_landed=lambda b: False, db=db if db is not None else FakeDatabases(),
        protected_databases=set(protected), now=now,
    )


def _records(state: Path) -> list[dict]:
    path = state / lane_tidy.RECORD
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# LT-1
def test_cautious_releases_nothing_and_drops_nothing(setup):
    reg, state, _ = setup
    db = FakeDatabases()
    out = _run(setup, "cautious", db=db)
    assert set(reg.all()) == {"gone", "live"} and db.dropped == [] and out.summary == ""


# LT-2
def test_balanced_releases_a_finished_lane_and_keeps_its_database_inside_grace(setup):
    reg, state, _ = setup
    db = FakeDatabases()
    out = _run(setup, "balanced", db=db)
    assert set(reg.all()) == {"live"}
    assert reg.released()["gone"]["database"] == "axiom_lane_gone"
    assert reg.released()["gone"]["released_at"] == NOW
    assert db.dropped == [] and out.released == ["gone"]
    assert [r["act"] for r in _records(state)] == ["released"]


# LT-3
def test_past_grace_the_database_is_archived_verified_then_dropped(setup):
    reg, state, _ = setup
    db = FakeDatabases()
    _run(setup, "balanced", db=db)
    later = NOW + 15 * DAY
    out = _run(setup, "balanced", db=db, now=later)
    assert db.dumped == ["axiom_lane_gone"] and db.dropped == ["axiom_lane_gone"]
    assert "gone" not in reg.released()
    archive = out.dropped[0]["archive"]
    assert Path(archive).is_file() and Path(archive).parent == state / lane_tidy.ARCHIVE_DIR
    acts = [r["act"] for r in _records(state)]
    assert acts == ["released", "archived", "dropped"]
    assert "1 finished development lane" in out.summary and str(state / lane_tidy.ARCHIVE_DIR) in out.summary


# LT-4
def test_the_grace_period_is_the_levels(setup):
    assert tidiness.preset("balanced").lane_database_grace_workdays == 10
    assert tidiness.preset("tidy").lane_database_grace_workdays == 3
    db = FakeDatabases()
    _run(setup, "balanced", db=db)
    _run(setup, "balanced", db=db, now=NOW + 5 * DAY)
    assert db.dropped == []
    _run(setup, "tidy", db=db, now=NOW + 5 * DAY)
    assert db.dropped == ["axiom_lane_gone"]


# LT-5
def test_a_dump_that_does_not_verify_means_no_drop(setup):
    reg, state, _ = setup
    db = FakeDatabases(dump_ok=False)
    _run(setup, "tidy", db=db)
    out = _run(setup, "tidy", db=db, now=NOW + 5 * DAY)
    assert db.dropped == [] and "gone" in reg.released()
    assert not any((state / lane_tidy.ARCHIVE_DIR).glob("*.dump"))
    assert any("did not verify" in h for h in out.held)


# LT-6
def test_a_database_in_use_is_not_dropped(setup):
    db = FakeDatabases(connections={"axiom_lane_gone": 2})
    _run(setup, "tidy", db=db)
    out = _run(setup, "tidy", db=db, now=NOW + 5 * DAY)
    assert db.dropped == [] and any("connection" in h for h in out.held)


# LT-7
def test_a_protected_database_is_never_dropped(setup):
    db = FakeDatabases()
    _run(setup, "tidy", db=db)
    out = _run(setup, "tidy", db=db, now=NOW + 5 * DAY, protected={"axiom_lane_gone"})
    assert db.dropped == [] and any("protected" in h for h in out.held)


# LT-8
def test_a_database_a_current_lane_claims_is_never_dropped(setup):
    reg, _, tmp = setup
    db = FakeDatabases()
    _run(setup, "tidy", db=db)
    other = tmp / "other"
    other.mkdir()
    reg.claim(Lane(name="other", front=8814, api=8815, database="axiom_lane_gone",
                   branch="feat/other", root=str(other)))
    out = _run(setup, "tidy", db=db, now=NOW + 5 * DAY)
    assert db.dropped == [] and any("claims" in h for h in out.held)


# LT-9
def test_a_run_that_does_nothing_says_nothing(tmp_path):
    reg = Registry(tmp_path / "lanes.json")
    out = lane_tidy.tidy_lanes(
        registry=reg, tidiness=tidiness.preset("tidy"), state_dir=tmp_path, workspace=tmp_path,
        venvs=[], branch_landed=None, db=FakeDatabases(existing=()), protected_databases=set(), now=NOW,
    )
    assert out.summary == "" and out.released == [] and out.dropped == []


# LT-10
def test_old_archived_dumps_are_removed_after_the_levels_retention(setup):
    _, state, _ = setup
    archive = state / lane_tidy.ARCHIVE_DIR
    archive.mkdir()
    old, fresh = archive / "axiom_lane_old-1.dump", archive / "axiom_lane_new-2.dump"
    old.write_text("x")
    fresh.write_text("y")
    retention = tidiness.preset("tidy").archive_retention_days
    os.utime(old, (NOW - (retention + 1) * DAY, NOW - (retention + 1) * DAY))
    os.utime(fresh, (NOW - DAY, NOW - DAY))
    _run(setup, "tidy", now=NOW)
    assert not old.exists() and fresh.exists()


# LT-11
def test_the_registry_remembers_a_released_database_until_the_lane_is_claimed_again(tmp_path):
    reg = Registry(tmp_path / "lanes.json")
    reg.claim(Lane(name="x", front=8820, api=8821, database="axiom_lane_x", root=str(tmp_path)))
    reg.release("x", now=NOW)
    assert reg.released()["x"] == {**reg.released()["x"], "database": "axiom_lane_x", "released_at": NOW}
    reg.claim(Lane(name="x", front=8820, api=8821, database="axiom_lane_x", root=str(tmp_path)))
    assert "x" not in reg.released()
    reg.release("x", now=NOW)
    reg.forget_released("x")
    assert "x" not in reg.released()


# LT-12
def test_the_heartbeat_tidies_lanes_after_the_reap(monkeypatch):
    from axiom.extensions.builtins.node.skills import vitals
    from axiom.infra.skills import SkillResult

    calls = []
    monkeypatch.setattr("axiom.extensions.builtins.node.skills.reap_worktrees.run",
                        lambda p, c: calls.append("reap") or SkillResult(ok=True, value={}, actions_taken=[]))
    monkeypatch.setattr(lane_tidy, "run_on_heartbeat",
                        lambda ctx: calls.append("lanes") or lane_tidy.Outcome(summary="Axiom tidied 1 lane."))
    value = {"verdict": "even keel", "disks": [{"mount": "/"}]}
    actions: list[str] = []
    vitals._reap_on_heartbeat(None, value, actions)
    assert calls == ["reap", "lanes"]
    assert "Axiom tidied 1 lane." in actions


# LT-13
def test_the_tables_a_dump_holds_are_read_from_pg_restore_list():
    listing = (
        ";\n; Archive created at 2026-12-08\n;\n"
        "215; 1259 16390 TABLE public readings postgres\n"
        "216; 1259 16391 TABLE flags rollouts postgres\n"
        "3401; 0 16390 TABLE DATA public readings postgres\n"
        "3402; 0 16391 TABLE DATA flags rollouts postgres\n"
        "2000; 2606 16400 CONSTRAINT public readings readings_pkey postgres\n"
    )
    assert lane_tidy.tables_in_listing(listing) == {"public.readings", "flags.rollouts"}


# LT-14
def test_the_reclaim_report_says_whether_keel_acts_at_this_level(monkeypatch, tmp_path):
    from axiom.extensions.builtins.hygiene.skills import reclaim

    monkeypatch.setattr(reclaim, "_load_lanes", lambda: {})
    for level, acts in (("cautious", False), ("balanced", True), ("tidy", True)):
        monkeypatch.setattr(tidiness, "current", lambda get=None, _l=level: tidiness.preset(_l))
        value = reclaim.run({}, None).value
        assert value["keel_acts"] is acts and value["level"] == level
        assert value["grace_workdays"] == tidiness.preset(level).lane_database_grace_workdays


def test_nothing_here_reads_the_clock_it_is_not_given(setup):
    """Grace is measured from the time a test passes in, so these tests cannot flake on a slow day."""
    assert abs(time.time() - NOW) > DAY


# LT-15
def test_no_test_can_reach_the_real_lane_registry():
    """The heartbeat test reached the maintainer's real registry once; conftest isolates it now."""
    from axiom.extensions.builtins.lane.skills import lanes_path

    real = Path.home() / ".axi" / "local" / "lanes.json"
    assert lanes_path().resolve() != real.resolve()


# LT-16
def test_the_grace_counts_workdays_not_calendar_days(setup, monkeypatch):
    from datetime import UTC, datetime

    monkeypatch.setattr(lane_tidy, "_LOCAL_ZONE", UTC)
    assert datetime.fromtimestamp(NOW, UTC).strftime("%A") == "Friday"
    db = FakeDatabases()
    _run(setup, "tidy", db=db)  # released on the Friday
    for days in (1, 2, 3, 4):  # Saturday, Sunday, Monday, Tuesday
        _run(setup, "tidy", db=db, now=NOW + days * DAY)
        assert db.dropped == [], f"dropped {days} days after a Friday release"
    _run(setup, "tidy", db=db, now=NOW + 5 * DAY - 60)  # Wednesday, a minute before the hour
    assert db.dropped == []
    _run(setup, "tidy", db=db, now=NOW + 5 * DAY)  # Wednesday, the hour it was released
    assert db.dropped == ["axiom_lane_gone"]
