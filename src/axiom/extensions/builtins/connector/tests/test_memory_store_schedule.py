# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Scheduling the memory-store sync on the platform scheduler (ADR-20261204-0239 D7).

The sync used to install its own operating-system job (a launch agent on macOS, a timer or
cron line elsewhere). Each of those is one more login item, and on macOS one more "background
items" notice. It now runs on the platform scheduler, which the install's one background
service hosts, and an install that still has the old job loses it on the first scheduled run.

Acceptance rows:

- S1: turning it on records the setting and installs no operating-system job.
- S2: the first sync runs right away (a fresh install is not silent for an interval).
- S3: turning it off stops it.
- S4: a scheduled tick does nothing while sync is off.
- S5: a scheduled tick runs the sync once the interval has passed, and not before.
- S6: the first scheduled tick retires an old operating-system job, once.
- S7: turning it off also retires an old operating-system job.
- S8: the extension declares the tick as an autonomous hosted schedule.
- S9: status says it runs on the scheduler.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from axiom.extensions.builtins.connector import memory_store_schedule as sched


class FakeBackend:
    name = "launchd"

    def __init__(self):
        self.uninstalled: list[str] = []

    def install(self, **_):  # pragma: no cover - must never be called
        raise AssertionError("no operating-system job may be installed")

    def uninstall(self, *, runner, schedule_name):
        self.uninstalled.append(schedule_name)


@pytest.fixture
def state(tmp_path: Path) -> Path:
    return tmp_path / "state"


def _legacy(state: Path) -> None:
    """The config an install has when the old operating-system job is in place."""
    sched._save_config({"enabled": True, "interval_minutes": 15, "axi_binary": "/x/axi",
                        "backend": "launchd"}, state)


# S1
def test_enable_records_the_setting_and_installs_no_os_job(state):
    result = sched.enable(interval_minutes=30, state_dir=state, run_now=False)
    cfg = sched.load_config(state)
    assert cfg["enabled"] is True and cfg["interval_minutes"] == 30 and cfg["backend"] == "scheduler"
    assert result["interval_minutes"] == 30


# S2
def test_enable_runs_the_first_sync_right_away_when_asked(state):
    ran = []
    sched.enable(state_dir=state, run_now=True, first_run=lambda: ran.append(1))
    assert ran == [1]


# S3
def test_disable_turns_it_off(state):
    sched.enable(state_dir=state, run_now=False)
    sched.disable(state_dir=state)
    assert sched.check(state_dir=state)["state"] == "off"


# S4
def test_a_tick_does_nothing_while_sync_is_off(state):
    ran = []
    out = sched.tick(state_dir=state, now=1000.0, run=lambda: ran.append(1))
    assert out["sync"] == "off" and ran == []


# S5
def test_a_tick_runs_the_sync_once_the_interval_has_passed(state):
    sched.enable(interval_minutes=15, state_dir=state, run_now=False)
    ran = []
    assert sched.tick(state_dir=state, now=1000.0, run=lambda: ran.append(1))["sync"] == "ran"
    assert sched.tick(state_dir=state, now=1000.0 + 14 * 60, run=lambda: ran.append(1))["sync"] == "not due"
    assert sched.tick(state_dir=state, now=1000.0 + 15 * 60, run=lambda: ran.append(1))["sync"] == "ran"
    assert ran == [1, 1]


# S6
def test_the_first_tick_retires_an_old_os_job_once(state):
    _legacy(state)
    backend = FakeBackend()
    out = sched.tick(state_dir=state, now=1000.0, run=lambda: None, backend=backend, runner=object())
    sched.tick(state_dir=state, now=5000.0, run=lambda: None, backend=backend, runner=object())
    assert backend.uninstalled == [sched.SCHEDULE_NAME]
    assert out["retired"] == "launchd" and sched.load_config(state)["backend"] == "scheduler"


# S7
def test_disable_also_retires_an_old_os_job(state):
    _legacy(state)
    backend = FakeBackend()
    sched.disable(state_dir=state, backend=backend, runner=object())
    assert backend.uninstalled == [sched.SCHEDULE_NAME]


# S8
def test_the_tick_is_declared_as_an_autonomous_hosted_schedule():
    from axiom.extensions.builtins.connector import skills
    from axiom.infra.skills import SkillRegistry

    manifest = Path(skills.__file__).parents[1] / "axiom-extension.toml"
    blocks = tomllib.loads(manifest.read_text())["extension"].get("schedule", [])
    tick = [b for b in blocks if b.get("action") == "connector.sync"]
    assert len(tick) == 1
    assert tick[0]["hosted"] is True and tick[0]["raci_default"] == "autonomous"
    assert tick[0]["params"]["action"] == "tick"
    assert tick[0]["cadence"]["interval_seconds"] <= 60 * sched.MIN_INTERVAL_MINUTES

    registry = SkillRegistry()
    skills.bind(registry)
    assert registry.has("connector.sync")


# S9
def test_status_says_it_runs_on_the_scheduler(state):
    assert sched.check(state_dir=state)["state"] == "off"
    sched.enable(interval_minutes=20, state_dir=state, run_now=False)
    verdict = sched.check(state_dir=state)
    assert verdict["state"] == "ok" and "scheduler" in verdict["detail"] and "20" in verdict["detail"]
