# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The process-default bus keeps a durable, cross-process log under the node's state dir.

Found on a production node on 2026-12-09: every process (the background scheduler, timer jobs,
CLI runs, sentinels) had its own in-memory default bus, so an event published anywhere but the
serving process reached no reader. The default bus now appends a projection of every event to
``<state dir>/bus/events-<YYYYMMDD>.jsonl``, shared by every process on the node (whole lines,
under the file lock), aged out after a few days, and never holding a secret or a controlled
payload. ``AXIOM_BUS_LOG=0`` turns the file off.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path

import pytest

from axiom.infra import bus as bus_mod
from axiom.infra.bus import EventBus, current_event, durable_log, log_files

TOKEN = "ghp_" + "A" * 36


@pytest.fixture
def state_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv(durable_log.BUS_LOG_ENV, raising=False)
    bus_mod.set_default_eventbus(None)
    yield tmp_path
    bus_mod.set_default_eventbus(None)


def _lines(directory: Path) -> list[dict]:
    out: list[dict] = []
    for f in log_files.scan(directory):
        out.extend(json.loads(line) for line in log_files.iter_lines(f, 0))
    return out


def test_the_default_bus_writes_every_event_to_the_state_dir(state_dir):
    bus = bus_mod.get_default_eventbus()
    event = bus.publish("schedule.job.completed", {"schedule_id": "nightly", "status": "ok"},
                        source="schedule")  # fmt: skip
    directory = state_dir / "bus"
    assert bus._transport.durability_log_path() == directory / (
        f"events-{datetime.now(UTC):%Y%m%d}-1.jsonl"
    )
    [line] = _lines(directory)
    assert line["id"] == event.id and event.id
    assert line["subject"] == "schedule.job.completed"
    assert line["source"] == "schedule"
    assert line["timestamp"] == event.timestamp
    assert line["payload"]["schedule_id"] == "nightly"
    assert [e.id for e in bus.replay()] == [event.id]


def test_the_switch_turns_the_file_off(state_dir, monkeypatch):
    monkeypatch.setenv(durable_log.BUS_LOG_ENV, "0")
    bus = bus_mod.get_default_eventbus()
    bus.publish("schedule.job.completed", {}, source="schedule")
    assert bus._transport.durability_log_path() is None
    assert not (state_dir / "bus").exists()


def test_every_event_has_an_id_and_a_subscriber_can_read_it(state_dir):
    seen: list[str] = []
    bus = EventBus()
    bus.subscribe("a.>", lambda subject, payload: seen.append(current_event().id))
    event = bus.publish("a.b", {})
    assert seen == [event.id]
    assert current_event() is None
    assert EventBus().publish("a.b", {}).id != event.id
    again = type(event).from_dict(event.to_dict())
    assert again.id == event.id


def test_no_secret_and_no_raw_payload_reaches_the_file(state_dir):
    bus = bus_mod.get_default_eventbus()
    bus.publish(
        "herald.alert.sent",
        {
            "summary": f"rotated the key {TOKEN}",
            "password": "hunter2-correct-horse",
            "api_token_id": "tok-should-not-appear",
            "result": {"value": "the whole tool result"},
            "args": ["--secret", "s3cr3t-value"],
            "site_id": "site-a",
            "principal": "op1",
        },
        source="herald",
    )
    bus.publish(
        "observation.recorded",
        {"summary": "controlled detail", "id": "obs-1", "classification": "controlled"},
        source="obs",
    )
    raw = "".join(f.path.read_text() for f in log_files.scan(state_dir / "bus"))
    for needle in (TOKEN, "hunter2", "tok-should-not-appear", "whole tool result", "s3cr3t",
                   "controlled detail"):  # fmt: skip
        assert needle not in raw, needle
    herald, observation = _lines(state_dir / "bus")
    assert herald["payload"]["summary"] == "rotated the key [redacted:github-token]"
    assert herald["payload"]["site_id"] == "site-a"
    assert herald["payload"]["principal"] == "op1"
    assert herald["envelope"] == {}
    assert observation["payload"] == {"classification": "controlled"}


def test_a_log_that_cannot_be_written_never_fails_the_publisher(tmp_path):
    blocker = tmp_path / "bus"
    blocker.write_text("a file where the directory should be")
    bus = EventBus(transport=durable_log.DailyLogTransport(blocker))
    got: list[str] = []
    bus.subscribe("a.>", lambda s, p: got.append(s))
    bus.publish("a.b", {})
    assert got == ["a.b"]


_WRITER = textwrap.dedent(
    """
    import sys
    from axiom.infra.bus import get_default_eventbus
    bus = get_default_eventbus()
    for n in range(int(sys.argv[1])):
        bus.publish("schedule.job.tick", {"n": n, "summary": "x" * 300}, source=sys.argv[2])
    """
)


def test_many_processes_append_whole_lines_to_one_file(state_dir):
    env = {**os.environ, "AXI_STATE_DIR": str(state_dir)}
    env.pop(durable_log.BUS_LOG_ENV, None)
    procs = [
        subprocess.Popen([sys.executable, "-c", _WRITER, "150", f"writer-{n}"], env=env)
        for n in range(3)
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0, 0]
    lines = _lines(state_dir / "bus")
    assert len(lines) == 450
    assert len({line["id"] for line in lines}) == 450
    assert {line["source"] for line in lines} == {"writer-0", "writer-1", "writer-2"}
