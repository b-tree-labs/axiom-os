# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The Background Service as a long-lived loop, for Windows.

Windows registered the service as a logon task and ignored its 30-second interval, so it
ran one tick per login and never again: no agent heartbeats after the first. A task
repeating every minute would flash a console window each time, so on Windows the task
starts one hidden loop at logon instead (``--loop``), and the loop ticks on the interval.
"""

from __future__ import annotations

import os

from axiom.agents import background_service as bs


def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(bs, "get_user_state_dir", lambda: tmp_path)


# W1
def test_the_loop_ticks_on_the_interval_and_a_failing_tick_does_not_end_it(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    ticks, sleeps = [], []

    def tick():
        ticks.append(1)
        if len(ticks) == 2:
            raise RuntimeError("one bad tick")
        return 0

    rc = bs.run_loop(interval_secs=30, tick=tick, sleep=sleeps.append, max_ticks=4)
    assert rc == 0 and len(ticks) == 4 and sleeps == [30, 30, 30]


# W2
def test_a_second_loop_exits_quietly_while_one_is_running(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    pid_file = bs._loop_pid_path()
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    pid_file.write_text(str(os.getppid()))  # alive, and not this process
    ticks = []
    assert bs.run_loop(interval_secs=30, tick=lambda: ticks.append(1), sleep=lambda s: None, max_ticks=3) == 0
    assert ticks == []


# W3
def test_the_loop_records_itself_and_clears_its_pid_file_when_it_ends(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    seen = []
    bs.run_loop(interval_secs=30, tick=lambda: seen.append(bs._loop_pid_path().read_text()),
                sleep=lambda s: None, max_ticks=1)
    assert seen == [str(os.getpid())] and not bs._loop_pid_path().exists()


# W4
def test_the_command_line_takes_loop_and_interval(tmp_path, monkeypatch):
    _isolate(tmp_path, monkeypatch)
    got = {}
    monkeypatch.setattr(bs, "run_loop", lambda **kw: got.update(kw) or 0)
    assert bs.background_service_main(["--loop", "--interval", "45"]) == 0
    assert got["interval_secs"] == 45


# W5: the Windows-safe liveness check is axiom.infra.pid.pid_alive, covered by BS-P6 in
# test_background_service_hosts_the_scheduler.py.
