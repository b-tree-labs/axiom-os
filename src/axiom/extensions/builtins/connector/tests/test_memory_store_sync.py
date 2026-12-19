# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The generic sync runner for memory-store connections (ADR-20261204-0239 D7, D7a).

Acceptance rows:

- S1: a run with no changes reads no ledger rows and does not scan the store.
- S2: a changed source is the only thing imported.
- S3: one failing connection never stops the others; it backs off, then retries.
- S4: a run has a budget; unfinished work carries over and the connection stays configured.
- S5: one run at a time per connection (single flight).
- S6: status uses the four connector states and says why.
- S7: each run records its own cost.
- S8: a store that cannot give a cheap fingerprint is still not re-imported when unchanged.
"""

from __future__ import annotations

import fcntl
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.connector.detect import ConnectorState
from axiom.extensions.builtins.connector.memory_store_sync import (
    SyncRunner,
    SyncSpec,
    file_stamps,
)
from axiom.memory.absorb.base import AbsorbScan, FragmentCandidate
from axiom.memory.fragment import SourceOrigin

PRINCIPAL = "@alice:home"
T0 = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)


def _cand(ref: str, text: str, harness: str = "fake") -> FragmentCandidate:
    return FragmentCandidate(
        content={"summary": text, "text": text},
        cognitive_type="semantic",
        origin=SourceOrigin(
            harness=harness, account="local", source_ref=ref, imported_at="2026-12-04T00:00:00+00:00"
        ),
    )


class FakeProvider:
    """A store whose files we control. ``stamp`` changes when any file changes."""

    def __init__(self, harness="fake", files=None, fingerprints=True, health="present"):
        self.harness = harness
        self.account = "local"
        self.files = dict(files or {})
        self.fingerprints = fingerprints
        self._health = health
        self.scans = 0
        self.fail = None

    def fingerprint(self):
        if not self.fingerprints:
            return None
        return {ref: str(hash(text)) for ref, text in self.files.items()}

    def scan(self):
        self.scans += 1
        if self.fail:
            raise self.fail
        out = AbsorbScan()
        out.candidates = [_cand(ref, text, self.harness) for ref, text in self.files.items()]
        return out

    def health(self):
        return self._health


class Recorder:
    """Stands in for the ledger and the import primitive."""

    def __init__(self):
        self.opened = 0
        self.batches: list[list[str]] = []
        self.fail_on: set[str] = set()

    def open(self):
        self.opened += 1
        return object()

    def import_fn(self, composition, candidates, *, principal, dry_run=False, **_):
        self.dry_runs = getattr(self, "dry_runs", 0) + (1 if dry_run else 0)
        if dry_run:
            refs = [c.origin.source_ref for c in candidates]
            return type("R", (), {"imported": 0, "skipped_echo": 0, "conflicts_queued": 0,
                                  "collapsed_exact": 0, "merged_near_dup": 0})()
        refs = [c.origin.source_ref for c in candidates]
        if self.fail_on & set(refs):
            raise RuntimeError("ledger unavailable")
        self.batches.append(refs)

        class R:
            imported = len(refs)
            skipped_echo = 0
            conflicts_queued = 0
            collapsed_exact = 0
            merged_near_dup = 0

        return R()


@pytest.fixture
def rec():
    return Recorder()


def _runner(tmp_path, rec, **kw):
    kw.setdefault("budget_seconds", 60.0)
    kw.setdefault("batch_size", 10)
    return SyncRunner(
        state_dir=tmp_path / "state", composition_factory=rec.open, import_fn=rec.import_fn, **kw
    )


def _spec(provider, name=None):
    return SyncSpec(connection=name or provider.harness, provider=provider, principal=PRINCIPAL)


# ---- S1 / S2 ------------------------------------------------------------------------


def test_a_run_with_no_changes_scans_nothing_and_opens_no_ledger(tmp_path, rec):
    p = FakeProvider(files={"a": "alpha", "b": "beta"})
    runner = _runner(tmp_path, rec)
    first = runner.run(_spec(p), now=T0)
    assert first.outcome == "ok" and first.imported == 2

    scans, opened = p.scans, rec.opened
    again = runner.run(_spec(p), now=T0 + timedelta(minutes=15))
    assert again.outcome == "no_change"
    assert p.scans == scans and rec.opened == opened


def test_only_the_changed_source_is_imported(tmp_path, rec):
    p = FakeProvider(files={"a": "alpha", "b": "beta", "c": "gamma"})
    runner = _runner(tmp_path, rec)
    runner.run(_spec(p), now=T0)
    rec.batches.clear()

    p.files["b"] = "beta, edited"
    result = runner.run(_spec(p), now=T0 + timedelta(minutes=15))
    assert result.changed == 1 and rec.batches == [["b"]]


def test_a_new_process_starts_from_the_last_run_not_from_scratch(tmp_path, rec):
    p = FakeProvider(files={"a": "alpha"})
    _runner(tmp_path, rec).run(_spec(p), now=T0)
    scans = p.scans
    again = _runner(tmp_path, rec).run(_spec(p), now=T0 + timedelta(hours=1))
    assert again.outcome == "no_change" and p.scans == scans


# ---- S8 -----------------------------------------------------------------------------


def test_a_store_without_a_fingerprint_is_scanned_but_not_re_imported(tmp_path, rec):
    p = FakeProvider(files={"a": "alpha", "b": "beta"}, fingerprints=False)
    runner = _runner(tmp_path, rec)
    runner.run(_spec(p), now=T0)
    opened = rec.opened
    rec.batches.clear()
    again = runner.run(_spec(p), now=T0 + timedelta(minutes=15))
    assert p.scans == 2  # it had to look
    assert again.changed == 0 and rec.batches == [] and rec.opened == opened


# ---- S3 -----------------------------------------------------------------------------


def test_one_failing_connection_does_not_stop_the_others(tmp_path, rec):
    bad = FakeProvider(harness="bad", files={"x": "x"})
    bad.fail = RuntimeError("store unreadable")
    good = FakeProvider(harness="good", files={"y": "y"})
    results = _runner(tmp_path, rec).run_all([_spec(bad), _spec(good)], now=T0)
    by = {r.connection: r for r in results}
    assert by["bad"].outcome == "failed" and "unreadable" in by["bad"].error
    assert by["good"].outcome == "ok"


def test_a_failing_connection_backs_off_then_retries(tmp_path, rec):
    bad = FakeProvider(files={"x": "x"})
    bad.fail = RuntimeError("down")
    runner = _runner(tmp_path, rec, backoff_base=900)
    assert runner.run(_spec(bad), now=T0).outcome == "failed"
    scans = bad.scans

    soon = runner.run(_spec(bad), now=T0 + timedelta(minutes=5))
    assert soon.outcome == "backoff" and bad.scans == scans  # not retried inside the window

    later = runner.run(_spec(bad), now=T0 + timedelta(minutes=16))
    assert later.outcome == "failed" and bad.scans == scans + 1

    # the second failure waits twice as long
    soon2 = runner.run(_spec(bad), now=T0 + timedelta(minutes=16 + 20))
    assert soon2.outcome == "backoff"


def test_a_ledger_failure_is_contained_and_leaves_the_manifest_unchanged(tmp_path, rec):
    p = FakeProvider(files={"a": "alpha"})
    runner = _runner(tmp_path, rec)
    rec.fail_on = {"a"}
    assert runner.run(_spec(p), now=T0).outcome == "failed"
    rec.fail_on = set()
    healed = runner.run(_spec(p), now=T0 + timedelta(hours=2))
    assert healed.outcome == "ok" and healed.imported == 1  # nothing was lost


# ---- S4 -----------------------------------------------------------------------------


def test_a_run_stops_at_its_budget_and_the_next_run_continues(tmp_path, rec):
    p = FakeProvider(files={f"f{i}": f"text {i}" for i in range(30)})
    ticks = iter(range(0, 10_000))
    runner = _runner(tmp_path, rec, budget_seconds=2.0, batch_size=10, clock=lambda: next(ticks))
    first = runner.run(_spec(p), now=T0)
    assert first.outcome == "ok" and 0 < first.imported < 30 and first.backlog == 30 - first.imported

    status = runner.status(_spec(p), interval=900, now=T0 + timedelta(minutes=1))
    assert status.state is ConnectorState.CONFIGURED and status.backlog == first.backlog

    total = first.imported
    for n in range(1, 10):
        r = runner.run(_spec(p), now=T0 + timedelta(minutes=15 * n))
        total += r.imported
        if r.backlog == 0:
            break
    assert total == 30 and r.backlog == 0


# ---- S5 -----------------------------------------------------------------------------


def test_a_second_run_of_the_same_connection_is_refused_while_one_is_running(tmp_path, rec):
    p = FakeProvider(files={"a": "alpha"})
    runner = _runner(tmp_path, rec)
    state = tmp_path / "state"
    state.mkdir(parents=True, exist_ok=True)
    with open(state / "fake.lock", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        r = runner.run(_spec(p), now=T0)
    assert r.outcome == "busy" and p.scans == 0 and rec.opened == 0


# ---- S6 -----------------------------------------------------------------------------


def test_status_is_absent_when_the_store_is_not_on_this_machine(tmp_path, rec):
    p = FakeProvider(health="absent")
    s = _runner(tmp_path, rec).status(_spec(p), interval=900, now=T0)
    assert s.state is ConnectorState.ABSENT


def test_status_is_partial_before_the_first_run_and_configured_after(tmp_path, rec):
    p = FakeProvider(files={"a": "alpha"})
    runner = _runner(tmp_path, rec)
    assert runner.status(_spec(p), interval=900, now=T0).state is ConnectorState.PARTIAL
    runner.run(_spec(p), now=T0)
    s = runner.status(_spec(p), interval=900, now=T0 + timedelta(minutes=5))
    assert s.state is ConnectorState.CONFIGURED and s.last_success_at is not None


def test_status_is_broken_when_failures_repeat_or_the_run_is_overdue(tmp_path, rec):
    bad = FakeProvider(files={"x": "x"})
    bad.fail = RuntimeError("down")
    runner = _runner(tmp_path, rec, backoff_base=1, break_after=3)
    for n in range(3):
        runner.run(_spec(bad), now=T0 + timedelta(hours=n))
    s = runner.status(_spec(bad), interval=900, now=T0 + timedelta(hours=3))
    assert s.state is ConnectorState.BROKEN and "down" in s.reason

    ok = FakeProvider(harness="ok", files={"a": "a"})
    runner.run(_spec(ok), now=T0)
    overdue = runner.status(_spec(ok), interval=900, now=T0 + timedelta(minutes=15 * 4))
    assert overdue.state is ConnectorState.BROKEN and "overdue" in overdue.reason


# ---- S7 -----------------------------------------------------------------------------


def test_each_run_records_what_it_cost(tmp_path, rec):
    p = FakeProvider(files={"a": "alpha", "b": "beta"})
    runner = _runner(tmp_path, rec)
    runner.run(_spec(p), now=T0)
    s = runner.status(_spec(p), interval=900, now=T0 + timedelta(minutes=1))
    last = s.last_run
    assert last["files_seen"] == 2 and last["changed"] == 2 and last["backlog"] == 0
    assert last["duration_s"] >= 0 and last["outcome"] == "ok"


# ---- fingerprints ---------------------------------------------------------------------


def test_file_stamps_change_when_a_file_changes_and_not_otherwise(tmp_path: Path):
    a = tmp_path / "a.md"
    a.write_text("one")
    before = file_stamps([a, tmp_path / "missing.md"])
    assert set(before) == {str(a)}
    assert file_stamps([a]) == before
    a.write_text("a longer body")
    assert file_stamps([a]) != before


# ---- adapters give real fingerprints, and the provider reports health ------------------


def test_default_connections_cover_the_three_home_folder_stores_and_add_rooted_tools():
    from axiom.extensions.builtins.connector.memory_store import default_connections

    names = [c.harness for c in default_connections()]
    assert names == ["claude-code", "codex", "gemini-cli"]
    with_cursor = default_connections(rooted={"cursor": ["/tmp/proj"], "nonsense": ["/x"]})
    assert [c.harness for c in with_cursor] == ["claude-code", "codex", "gemini-cli", "cursor"]


def test_claude_code_provider_fingerprint_follows_its_memory_files(tmp_path: Path):
    from axiom.extensions.builtins.connector.memory_store import (
        MemoryStoreConnection,
        build_provider,
    )

    mem = tmp_path / ".claude" / "projects" / "p1" / "memory"
    mem.mkdir(parents=True)
    (mem / "one.md").write_text("---\nname: one\n---\nfirst memory")
    provider = build_provider(MemoryStoreConnection("claude-code", home=str(tmp_path)))
    first = provider.fingerprint()
    assert len(first) == 1 and provider.health() == "present"
    assert provider.fingerprint() == first
    (mem / "one.md").write_text("---\nname: one\n---\nfirst memory, edited")
    assert provider.fingerprint() != first
    (mem / "two.md").write_text("---\nname: two\n---\nsecond")
    assert len(provider.fingerprint()) == 2


def test_a_store_that_is_not_installed_reports_absent(tmp_path: Path):
    from axiom.extensions.builtins.connector.memory_store import (
        MemoryStoreConnection,
        build_provider,
    )

    for harness in ("claude-code", "codex", "gemini-cli"):
        assert build_provider(MemoryStoreConnection(harness, home=str(tmp_path))).health() == "absent"


def test_a_rules_file_tool_fingerprints_its_rules_and_codex_its_databases(tmp_path: Path):
    from axiom.extensions.builtins.connector.memory_store import (
        MemoryStoreConnection,
        build_provider,
    )

    rules = tmp_path / "proj" / ".cursor" / "rules"
    rules.mkdir(parents=True)
    (rules / "style.mdc").write_text("Use tabs.")
    cursor = build_provider(MemoryStoreConnection("cursor", roots=(str(tmp_path / "proj"),)))
    assert len(cursor.fingerprint()) == 1

    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    (codex_dir / "memories_1.sqlite").write_bytes(b"x")
    codex = build_provider(MemoryStoreConnection("codex", home=str(tmp_path)))
    assert str(codex_dir / "memories_1.sqlite") in codex.fingerprint()


# ---- the skill and the command ---------------------------------------------------------


def _ctx(tmp_path: Path):
    from axiom.infra.skills import SkillContext

    return SkillContext(registry=None, state_dir=tmp_path, logger=None, user_prompt=None)


def test_the_sync_skill_runs_and_then_reports(tmp_path, rec):
    from axiom.extensions.builtins.connector.skills import sync

    p = FakeProvider(files={"a": "alpha"})
    runner = _runner(tmp_path, rec)
    common = {"runner": runner, "providers": {"fake": p}, "principal": PRINCIPAL,
              "state_dir": str(tmp_path / "state")}
    ran = sync.run({"action": "run", **common}, _ctx(tmp_path))
    assert ran.ok and ran.value["results"][0]["imported"] == 1
    status = sync.run({"action": "status", **common}, _ctx(tmp_path))
    assert status.value["connections"][0]["state"] == "configured"


def test_the_sync_skill_enables_and_disables_the_schedule(tmp_path, monkeypatch):
    from axiom.extensions.builtins.connector import memory_store_schedule as sched
    from axiom.extensions.builtins.connector.skills import sync

    calls = []
    monkeypatch.setattr(sched, "enable", lambda **kw: calls.append(("enable", kw)) or
                        {"action": "enabled", "interval_minutes": kw["interval_minutes"]})
    monkeypatch.setattr(sched, "disable", lambda **kw: calls.append(("disable", kw)) or
                        {"action": "disabled"})
    on = sync.run({"action": "enable", "every": 20}, _ctx(tmp_path))
    off = sync.run({"action": "disable"}, _ctx(tmp_path))
    assert on.ok and on.value["interval_minutes"] == 20 and off.value["action"] == "disabled"
    assert [c[0] for c in calls] == ["enable", "disable"]
    refused = sync.run({"action": "bogus"}, _ctx(tmp_path))
    assert not refused.ok


def test_the_sync_skill_fails_loudly_when_a_connection_fails(tmp_path, rec):
    from axiom.extensions.builtins.connector.skills import sync

    bad = FakeProvider(files={"a": "a"})
    bad.fail = RuntimeError("store unreadable")
    result = sync.run(
        {"action": "run", "runner": _runner(tmp_path, rec), "providers": {"fake": bad},
         "principal": PRINCIPAL},
        _ctx(tmp_path),
    )
    assert not result.ok and "store unreadable" in result.errors[0]


def test_the_sync_command_is_registered_and_prints_a_status_table(tmp_path, capsys, monkeypatch):
    from axiom.extensions.builtins.connector import cli

    monkeypatch.setattr(
        "axiom.extensions.builtins.connector.skills.sync._principal", lambda p: PRINCIPAL
    )
    rc = cli.main(["sync", "status", "--harness", "codex"])
    out = capsys.readouterr().out
    assert rc == 0 and "codex" in out


# ---- sync after absorb must not duplicate or queue conflicts (a real ledger regression) ----


def _real_composition(base: Path):
    from axiom.artifacts.registry import ArtifactRegistry, SQLiteBackend
    from axiom.memory.access import AccessGraphs
    from axiom.memory.attest import AuditLog
    from axiom.memory.composition import CompositionService
    from axiom.memory.policy import PolicyCoord
    from axiom.memory.trust import TrustGraph
    from axiom.vega.identity.keypair import generate_keypair

    base.mkdir(parents=True, exist_ok=True)
    kp = generate_keypair()
    return CompositionService(
        artifact_registry=ArtifactRegistry(backend=SQLiteBackend(base / "artifacts.db")),
        audit_log=AuditLog(base / "audit.jsonl", signing_keypair=kp),
        signing_keypair=kp,
        policy_coord=PolicyCoord(global_policy={"write": "private"}),
        access_graphs=AccessGraphs(),
        trust_graph=TrustGraph(),
    )


def test_syncing_a_store_that_was_already_absorbed_changes_nothing(tmp_path: Path):
    from axiom.extensions.builtins.connector.memory_store import (
        MemoryStoreConnection,
        build_provider,
    )
    from axiom.memory.absorb.importer import import_candidates

    mem = tmp_path / "home" / ".claude" / "projects" / "p1" / "memory"
    mem.mkdir(parents=True)
    bodies = [
        "---\nname: one\n---\n# First\n\nthe first memory body\n",
        "---\nname: two\n---\nSecond memory, no heading\n\n\n",
        "# Third\r\nwith windows line endings\r\n",
    ]
    for i, body in enumerate(bodies):
        (mem / f"m{i}.md").write_bytes(body.encode())
    provider = build_provider(MemoryStoreConnection("claude-code", home=str(tmp_path / "home")))
    comp = _real_composition(tmp_path / "node")

    absorbed = import_candidates(comp, provider.scan().candidates, principal=PRINCIPAL)
    assert absorbed.imported == 3

    from axiom.extensions.builtins.connector.memory_store_sync import SyncRunner, SyncSpec

    runner = SyncRunner(state_dir=tmp_path / "state", composition_factory=lambda: comp)
    result = runner.run(SyncSpec("claude-code", provider, PRINCIPAL))
    assert result.conflicts_queued == 0, result
    assert result.imported == 0, result
    live = comp.artifact_registry.list(kind="fragment")
    assert len(live) == 3


def test_a_dry_run_reports_what_would_change_and_writes_nothing(tmp_path, rec):
    p = FakeProvider(files={"a": "alpha", "b": "beta"})
    runner = _runner(tmp_path, rec)
    result = runner.run(_spec(p), now=T0, dry_run=True)
    assert result.changed == 2 and rec.batches == [] and rec.dry_runs == 1
    assert not (tmp_path / "state" / "fake.json").exists()
    # nothing was recorded, so a real run still sees both as new
    real = runner.run(_spec(p), now=T0)
    assert real.changed == 2 and real.imported == 2


def test_the_scheduler_tick_runs_the_sync_only_when_sync_is_on(tmp_path, rec):
    """S10: the scheduled ``tick`` is a no-op while sync is off, and a real run once it is on."""
    from axiom.extensions.builtins.connector import memory_store_schedule as sched
    from axiom.extensions.builtins.connector.skills import sync

    state = tmp_path / "sched"
    off = sync.run({"action": "tick", "state_dir": str(state)}, _ctx(tmp_path))
    assert off.ok and off.value["sync"] == "off"

    sched.enable(state_dir=state, run_now=False)
    runs = []
    rec_runner = type("R", (), {"run_all": lambda self, specs, dry_run=False: runs.append(1) or []})()
    on = sync.run({"action": "tick", "state_dir": str(state), "runner": rec_runner, "providers": {}, "principal": "p@example.org"},
                  _ctx(tmp_path))
    assert on.ok and on.value["sync"] == "ran" and runs == [1]
