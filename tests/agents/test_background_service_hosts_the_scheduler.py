# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The Background Service runs the scheduler: one pass per tick, no second launch agent.

Nothing started the scheduler on a Mac. Its only host, the data orchestrator, installed
only as a systemd unit, so every cadence registered on a Mac was a row that never fired.
Adding a launch agent for it would have added one more login item, and one more macOS
"background items" notice, to a machine already carrying too many. The Background
Service is the install's one launch agent by design, so it hosts the scheduler: each
tick starts one pass as a child process, the way it runs agent heartbeats.
"""

from __future__ import annotations

import os

import pytest

from axiom.agents import background_service as bs


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "get_user_state_dir", lambda: tmp_path)
    spawned: list[list[str]] = []

    def spawn(argv):
        spawned.append(argv)
        return 999_999_999  # a pid no process has

    store = bs.StateStore(tmp_path / "state.json")
    return store, spawned, spawn


# BS-P1
def test_a_tick_starts_one_scheduler_pass_and_syncs_schedules_at_most_every_ten_minutes(env):
    store, spawned, spawn = env
    assert bs.dispatch_pulse(store, now=1000.0, spawn=spawn, others=lambda: []).startswith("started")
    assert spawned[0][1:] == ["-m", bs.PULSE_MODULE, "--once", "--sync"]

    bs.dispatch_pulse(store, now=1030.0, spawn=spawn, others=lambda: [])
    assert spawned[1][1:] == ["-m", bs.PULSE_MODULE, "--once"], "no re-sync within ten minutes"

    bs.dispatch_pulse(store, now=1000.0 + bs.PULSE_SYNC_INTERVAL_SECS, spawn=spawn, others=lambda: [])
    assert spawned[2][-1] == "--sync"


# BS-P2
def test_a_pass_still_running_is_not_started_again(env):
    store, spawned, spawn = env
    bs._pulse_pid_path().parent.mkdir(parents=True, exist_ok=True)
    bs._pulse_pid_path().write_text(str(os.getpid()))  # alive: this test process
    result = bs.dispatch_pulse(store, now=1000.0, spawn=spawn, others=lambda: [])
    assert result.startswith("skipped") and spawned == []


# BS-P3
def test_a_standalone_orchestrator_is_left_to_run_alone(env):
    store, spawned, spawn = env
    result = bs.dispatch_pulse(store, now=1000.0, spawn=spawn, others=lambda: [4242])
    assert "standalone" in result and spawned == []


# BS-P4
def test_the_tick_runs_the_scheduler_after_the_agents(env, monkeypatch):
    store, spawned, spawn = env
    monkeypatch.setattr(bs, "autonomy_enabled", lambda: True)
    monkeypatch.setattr(bs, "_discover_daemon_extensions", lambda: [])
    seen = []
    monkeypatch.setattr(bs, "dispatch_pulse", lambda store, **kw: seen.append(kw) or "started")
    assert bs.background_service_main([]) == 0
    assert len(seen) == 1


# BS-P5
def test_with_autonomy_off_nothing_runs(env, monkeypatch):
    monkeypatch.setattr(bs, "autonomy_enabled", lambda: False)
    seen = []
    monkeypatch.setattr(bs, "dispatch_pulse", lambda store, **kw: seen.append(kw) or "started")
    assert bs.background_service_main([]) == 0
    assert seen == []


# BS-P6
def test_on_windows_the_liveness_check_never_signals_the_process(monkeypatch):
    """On Windows ``os.kill(pid, 0)`` is CTRL_C_EVENT: the check would stop the pass it asks about."""
    import ctypes
    import types

    from axiom.infra import pid as pidmod

    monkeypatch.setattr(pidmod.os, "name", "nt")
    monkeypatch.setattr(pidmod.os, "kill", lambda *a: (_ for _ in ()).throw(AssertionError("signalled")))

    class Kernel32:
        def OpenProcess(self, access, inherit, pid):
            return 7

        def GetExitCodeProcess(self, handle, code_ref):
            code_ref._obj.value = 259  # STILL_ACTIVE
            return 1

        def CloseHandle(self, handle):
            return 1

    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=Kernel32()), raising=False)
    assert pidmod.pid_alive(1234) is True


# BS-P7
def test_on_windows_the_pass_starts_with_no_console_window(env, monkeypatch):
    import subprocess

    seen = {}

    class FakePopen:
        def __init__(self, argv, **kw):
            seen.update(kw)
            self.pid = 4321

    monkeypatch.setattr(bs.os, "name", "nt")
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    assert bs._spawn_pulse(["python", "-m", bs.PULSE_MODULE, "--once"]) == 4321
    assert seen["creationflags"] & 0x08000000 and "start_new_session" not in seen
