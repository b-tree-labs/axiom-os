# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The Background Service brings the database up to the code, on every kind of install.

``axi update`` migrates, but a source checkout is updated by moving git, and nothing ran
the migrations then: one install fell about forty revisions behind, and every scheduled
job that touched a new column failed. The Background Service runs on every platform and
install kind, so each tick compares the migrations on disk with the last successful run
and, when they differ, runs the schema update in a child process (never blocking the tick,
never two at once). Migrations only add (ADR-182); one that removes stays held exactly as
``db migrate upgrade`` holds it.
"""

from __future__ import annotations

import json
import os

import pytest

from axiom.agents import background_service as bs
from axiom.infra import schema_currency as sc


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "get_user_state_dir", lambda: tmp_path)
    spawned: list[list[str]] = []

    def spawn(argv):
        spawned.append(argv)
        return 999_999_999

    return spawned, spawn


def _state(fingerprint, ok, at):
    path = bs._schema_state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"fingerprint": fingerprint, "ok": ok, "at": at}))


# SC-1
def test_unseen_migrations_start_one_schema_update(env):
    spawned, spawn = env
    out = bs.dispatch_schema(now=1000.0, spawn=spawn, fingerprint=lambda: "fp1")
    assert out == "started"
    argv = spawned[0]
    assert argv[1:3] == ["-m", sc.__name__] and "fp1" in argv and str(bs._schema_state_path()) in argv


# SC-2
def test_a_current_schema_starts_nothing(env):
    spawned, spawn = env
    _state("fp1", True, 900.0)
    assert bs.dispatch_schema(now=1000.0, spawn=spawn, fingerprint=lambda: "fp1") == "current"
    assert spawned == []


# SC-3
def test_new_migrations_on_disk_start_an_update(env):
    spawned, spawn = env
    _state("fp1", True, 900.0)
    assert bs.dispatch_schema(now=1000.0, spawn=spawn, fingerprint=lambda: "fp2") == "started"


# SC-4
def test_a_failed_update_waits_before_retrying(env):
    spawned, spawn = env
    _state("fp1", False, 1000.0)
    assert bs.dispatch_schema(now=1060.0, spawn=spawn, fingerprint=lambda: "fp1").startswith("waiting")
    assert bs.dispatch_schema(now=1000.0 + bs.SCHEMA_RETRY_SECS, spawn=spawn, fingerprint=lambda: "fp1") == "started"


# SC-5
def test_an_update_still_running_is_not_started_again(env):
    spawned, spawn = env
    bs._schema_pid_path().parent.mkdir(parents=True, exist_ok=True)
    bs._schema_pid_path().write_text(str(os.getpid()))
    assert bs.dispatch_schema(now=1000.0, spawn=spawn, fingerprint=lambda: "fp9").startswith("skipped")
    assert spawned == []


# SC-6
def test_the_tick_records_the_schema_step(env, monkeypatch):
    monkeypatch.setattr(bs, "autonomy_enabled", lambda: True)
    monkeypatch.setattr(bs, "_discover_daemon_extensions", lambda: [])
    monkeypatch.setattr(bs, "dispatch_pulse", lambda store, **kw: "started")
    monkeypatch.setattr(bs, "dispatch_schema", lambda **kw: "current")
    assert bs.background_service_main([]) == 0
    last = json.loads(bs._ticks_log_path().read_text().splitlines()[-1])
    assert last["schema"] == "current"


# SC-7
def test_the_fingerprint_follows_the_revision_files(tmp_path):
    versions = tmp_path / "ext" / "versions"
    versions.mkdir(parents=True)
    (versions / "0001_base.py").write_text("x")
    exts = [("ext", tmp_path / "ext")]
    first = sc.migration_fingerprint(exts)
    assert sc.migration_fingerprint(exts) == first
    (versions / "0002_more.py").write_text("y")
    assert sc.migration_fingerprint(exts) != first


class _Result:
    def __init__(self, name, ok=True, held="", skipped=""):
        self.extension, self.ok, self.held, self.skipped = name, ok, held, skipped
        self.summary = f"{name}: {'ok' if ok else 'failed'}"


# SC-8
def test_a_held_removal_does_not_block_resuming_paused_jobs():
    resumed = []
    out = sc.update_all(
        extensions=[("a", None), ("b", None)],
        provision=lambda name: _Result(name, ok=name == "a", held="removes a table" if name == "b" else ""),
        resume=lambda: resumed.append(1) or 2,
    )
    assert out["ok"] is True and out["resumed"] == 2 and resumed == [1]
    assert any("held" in line or "b:" in line for line in out["results"])


# SC-9
def test_a_real_failure_keeps_the_jobs_paused():
    resumed = []
    out = sc.update_all(
        extensions=[("a", None)],
        provision=lambda name: _Result(name, ok=False),
        resume=lambda: resumed.append(1) or 0,
    )
    assert out["ok"] is False and resumed == []
