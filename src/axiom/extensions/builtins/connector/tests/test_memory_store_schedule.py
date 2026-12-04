# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Scheduling the memory-store sync (ADR-20261204-0239 D7: through the SchedulerBackend).

Acceptance rows:

- C1: turning it on installs one schedule through the platform scheduler, at the interval asked.
- C2: it refuses, writing nothing, when the installed ``axi`` cannot run the sync.
- C3: the job calls ``axi`` by its stable path, so an upgrade changes what runs without a reinstall.
- C4: turning it on twice leaves one schedule; turning it off removes it.
- C5: it says whether it is on and working, including after the binary has moved.
- C6: the first run happens right away (a fresh install is not silent for an interval).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from axiom.cli.scheduling.launchd import LaunchdBackend
from axiom.extensions.builtins.connector import memory_store_schedule as sched


class FakeBackend:
    name = "fake"

    def __init__(self):
        self.installed: dict[str, dict] = {}

    def install(self, *, runner, schedule_name, cron, command):
        self.installed[schedule_name] = {"cron": cron, "command": command}

    def uninstall(self, *, runner, schedule_name):
        self.installed.pop(schedule_name, None)


def _probe_ok(binary, verb, **_):
    return True, ""


def _record(label, binary, **_):
    return {"label": label}


@pytest.fixture
def axi(tmp_path: Path) -> str:
    binary = tmp_path / "bin" / "axi"
    binary.parent.mkdir()
    binary.write_text("#!/bin/sh\n")
    binary.chmod(0o755)
    return str(binary)


def _enable(tmp_path, axi, backend, **kw):
    return sched.enable(
        axi_binary=axi, state_dir=tmp_path / "state", backend=backend, runner=object(),
        probe=_probe_ok, record=_record, run_now=False, **kw,
    )


def test_enable_installs_one_schedule_at_the_asked_interval(tmp_path, axi):
    backend = FakeBackend()
    result = _enable(tmp_path, axi, backend, interval_minutes=30)
    entry = backend.installed[sched.SCHEDULE_NAME]
    assert entry["cron"] == "*/30 * * * *" and result["interval_minutes"] == 30


def test_enable_refuses_and_writes_nothing_when_the_runtime_cannot_sync(tmp_path, axi):
    backend = FakeBackend()
    with pytest.raises(ValueError, match="cannot run"):
        sched.enable(
            axi_binary=axi, state_dir=tmp_path / "state", backend=backend, runner=object(),
            probe=lambda b, v, **_: (False, "no such verb"), record=_record, run_now=False,
        )
    assert backend.installed == {} and not (tmp_path / "state").exists()


def test_the_job_calls_axi_by_its_path_and_logs_to_the_state_directory(tmp_path, axi):
    backend = FakeBackend()
    _enable(tmp_path, axi, backend)
    command = backend.installed[sched.SCHEDULE_NAME]["command"]
    assert command.startswith(f"'{axi}' connector sync run" if " " in axi else f"{axi} connector sync run")
    assert str(tmp_path / "state") in command  # the log file


def test_turning_it_on_twice_leaves_one_schedule_and_off_removes_it(tmp_path, axi):
    backend = FakeBackend()
    _enable(tmp_path, axi, backend)
    _enable(tmp_path, axi, backend, interval_minutes=20)
    assert list(backend.installed) == [sched.SCHEDULE_NAME]
    assert backend.installed[sched.SCHEDULE_NAME]["cron"] == "*/20 * * * *"
    sched.disable(state_dir=tmp_path / "state", backend=backend, runner=object(), forget=lambda *a, **k: None)
    assert backend.installed == {} and sched.check(state_dir=tmp_path / "state")["state"] == "off"


def test_check_reports_on_then_broken_when_the_binary_moves(tmp_path, axi):
    _enable(tmp_path, axi, FakeBackend())
    assert sched.check(state_dir=tmp_path / "state")["state"] == "ok"
    Path(axi).unlink()
    verdict = sched.check(state_dir=tmp_path / "state")
    assert verdict["state"] == "broken" and "sync enable" in verdict["detail"]


def test_check_is_off_before_anything_is_installed(tmp_path):
    assert sched.check(state_dir=tmp_path / "nothing")["state"] == "off"


def test_enable_runs_the_first_sync_right_away_when_asked(tmp_path, axi):
    ran = []
    sched.enable(
        axi_binary=axi, state_dir=tmp_path / "state", backend=FakeBackend(), runner=object(),
        probe=_probe_ok, record=_record, run_now=True, first_run=lambda binary: ran.append(binary),
    )
    assert ran == [axi]


def test_the_real_launchd_backend_renders_a_plist_for_the_interval(axi):
    text = LaunchdBackend().render(
        schedule_name=sched.SCHEDULE_NAME, cron="*/15 * * * *", command=f"{axi} connector sync run"
    )
    assert "<key>StartInterval</key>" in text and "<integer>900</integer>" in text
    assert "com.axiom.schedule.memory-sync" in text
