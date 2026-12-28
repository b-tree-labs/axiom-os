# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The Timeline shows events published by every process on the node, not only the server.

Found on a production node on 2026-12-09: seven days of journal rows held only tool_audit,
commands and program, and no ``schedule.*`` or ``data.*`` subject, while data-platform jobs and
HERALD alerts were plainly running in the background scheduler. The journal's live subscription
sees only the serving process's own bus. The default bus of every process now appends to
``<state dir>/bus/``, and the journal's ``bus_log`` catch-up reads those files by file and
offset, keyed by the event's id so the serving process's own live rows are not doubled.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap

import pytest

pytest.importorskip("fastapi")

from axiom.extensions.builtins.journal import ingest, service  # noqa: E402
from axiom.extensions.builtins.journal import sources as journal_sources  # noqa: E402
from axiom.infra.bus import durable_log, log_files  # noqa: E402

from .test_j1 import bus, caller, journal_db, live  # noqa: E402,F401

_PUBLISHER = textwrap.dedent(
    """
    from axiom.infra.bus import get_default_eventbus
    bus = get_default_eventbus()
    bus.publish("schedule.job.completed", {"schedule_id": "nightly-rollup", "status": "ok"},
                source="schedule")
    bus.publish("herald.alert.sent", {"summary": "disk 91% full", "status": "warning"},
                source="herald")
    bus.publish("cli.command_started", {"command_path": "data"}, source="cli")
    bus.publish("tool.post_invoke", {"tool": "x", "result": {"value": 1}}, source="gateway")
    """
)


def everything(**kw):
    return service.query(caller(sites=None), **kw)["rows"]


def _publish_in_another_process(state_dir):
    env = {**os.environ, "AXI_STATE_DIR": str(state_dir)}
    env.pop(durable_log.BUS_LOG_ENV, None)
    subprocess.run([sys.executable, "-c", _PUBLISHER], env=env, check=True, timeout=120)


def test_an_event_published_in_another_process_reaches_the_journal(live, tmp_path):  # noqa: F811
    _publish_in_another_process(tmp_path)
    report = live.catch_up(only=["bus_log"])
    assert report["bus_log"]["error"] is None
    assert report["bus_log"]["appended"] == 2
    [scheduled] = everything(lanes=["platform"])
    assert scheduled["subject"] == "schedule.job.completed"
    assert scheduled["source"] == "bus"
    assert scheduled["status"] == "ok"
    assert "nightly-rollup" in scheduled["subjects"]
    [alert] = everything(lanes=["agents"])
    assert alert["subject"] == "herald.alert.sent"
    assert alert["summary"] == "herald.alert.sent: disk 91% full"
    assert alert["status"] == "warn"
    assert live.catch_up(only=["bus_log"])["bus_log"]["appended"] == 0


def test_lanes_with_their_own_durable_reader_are_not_read_from_the_bus_log(live, tmp_path):  # noqa: F811
    _publish_in_another_process(tmp_path)
    live.catch_up(only=["bus_log"])
    assert everything(lanes=["commands"]) == []
    assert everything(lanes=["tool_audit"]) == []


def test_the_serving_process_live_rows_are_not_doubled_by_the_file(live, tmp_path):  # noqa: F811
    served = durable_log.durable_bus(tmp_path)
    try:
        live.start(bus=served, state_dir=tmp_path, ticker=False, catch_up=False)
        served.publish("schedule.job.completed", {"status": "ok"}, source="schedule")
        served.publish("schedule.job.failed", {"id": "run-7"}, source="schedule")
        served.publish("schedule.job.started", {}, source="schedule")
        served.publish("schedule.job.started", {}, source="schedule")
        assert len(everything(lanes=["platform"])) == 4
        report = live.catch_up(only=["bus_log"])
        assert report["bus_log"]["seen"] == 4
        assert report["bus_log"]["appended"] == 0
        assert len(everything(lanes=["platform"])) == 4
    finally:
        served.shutdown()


def test_an_event_the_live_path_missed_is_filled_once(live, tmp_path):  # noqa: F811
    served = durable_log.durable_bus(tmp_path)
    try:
        live.stop()
        served.publish("connector.sync.completed", {"connector": "inbox"}, source="connect")
        live.start(bus=served, state_dir=tmp_path, ticker=False, catch_up=False)
        assert everything(lanes=["platform"]) == []
        assert live.catch_up(only=["bus_log"])["bus_log"]["appended"] == 1
        assert live.catch_up(only=["bus_log"])["bus_log"]["appended"] == 0
        assert [r["subject"] for r in everything(lanes=["platform"])] == [
            "connector.sync.completed"
        ]
    finally:
        served.shutdown()


def test_the_position_is_a_file_and_an_offset(live, tmp_path):  # noqa: F811
    _publish_in_another_process(tmp_path)
    live.catch_up(only=["bus_log"])
    position = ingest.load_position("bus_log")
    [f] = log_files.scan(tmp_path / "bus")
    assert position == {"done": None, "files": {f.stem: {"offset": f.size, "lines": 4}}}
    source = journal_sources.by_name(live.sources)["bus_log"]
    assert source.head(state_dir=tmp_path) == {
        "files": {f.stem: {"bytes": f.size, "archived": False}}
    }


def test_a_partial_last_line_waits_for_the_writer_to_finish(live, tmp_path):  # noqa: F811
    directory = tmp_path / "bus"
    directory.mkdir()
    path = directory / "events-20261209-1.jsonl"
    whole = '{"id":"e1","subject":"schedule.job.started","payload":{},"timestamp":"2026-12-09T10:00:00+00:00","source":"s","envelope":{}}\n'
    path.write_text(whole + '{"id":"e2","subject":"sched')
    source = journal_sources.by_name(live.sources)["bus_log"]
    found, position = source.read(None, state_dir=tmp_path)
    assert [r.source_id for r in found] == ["event:e1"]
    assert position == {
        "done": None,
        "files": {"events-20261209-1": {"offset": len(whole.encode()), "lines": 1}},
    }


# -- archives and gaps (the owner's condition, 2026-12-09) ----------------------------------


def _small_bus(tmp_path, **kw):
    from axiom.infra.bus import EventBus, log_limits

    lim = log_limits.Limits.explicit(
        max_bytes=kw.get("max_bytes", 1024 * 1024), file_bytes=kw.get("file_bytes", 4096),
        retention_days=3, min_free_bytes=1,
    )  # fmt: skip
    return EventBus(transport=durable_log.DailyLogTransport(tmp_path / "bus", limits=lim))


def _ticks():
    return [r for r in everything(lanes=["platform"], limit=500) if r["subject"] == "schedule.job.tick"]


def _gaps():
    return [r for r in everything(lanes=["platform"], limit=500) if r["subject"] == "bus.log_gap"]


def test_a_file_archived_before_the_journal_caught_up_is_read_from_the_archive(live, tmp_path):  # noqa: F811
    small = _small_bus(tmp_path)
    for n in range(5):
        small.publish("schedule.job.tick", {"n": n, "summary": "a" * 200}, source="s")
    assert live.catch_up(only=["bus_log"])["bus_log"]["appended"] == 5
    for n in range(5, 60):
        small.publish("schedule.job.tick", {"n": n, "summary": "a" * 200}, source="s")
    archived = [f for f in log_files.scan(tmp_path / "bus") if f.archived]
    assert archived and archived[0].n == 1
    assert live.catch_up(only=["bus_log"])["bus_log"]["appended"] == 55
    assert live.catch_up(only=["bus_log"])["bus_log"]["appended"] == 0
    assert len(_ticks()) == 60 and _gaps() == []
    position = ingest.load_position("bus_log")
    assert position["done"] == archived[-1].stem
    assert set(position["files"]) == {f.stem for f in log_files.scan(tmp_path / "bus")
                                      if not f.archived}  # fmt: skip


def test_events_pruned_before_the_journal_read_them_are_recorded_as_a_gap(live, tmp_path):  # noqa: F811
    import secrets

    small = _small_bus(tmp_path, max_bytes=16 * 1024, file_bytes=4096)
    for n in range(3):
        small.publish("schedule.job.tick", {"n": n, "summary": secrets.token_hex(100)}, source="s")
    live.catch_up(only=["bus_log"])  # three read from the first file
    for n in range(3, 150):
        small.publish("schedule.job.tick", {"n": n, "summary": secrets.token_hex(100)}, source="s")
    pruned = log_files.scan_pruned(tmp_path / "bus")
    assert pruned
    pruned_lines = sum(lines for lines, _ in pruned.values())
    live.catch_up(only=["bus_log"])
    live.catch_up(only=["bus_log"])
    gaps = _gaps()
    assert gaps and all(g["status"] == "warn" for g in gaps)
    skipped = sum(g["ref"]["lines_skipped"] for g in gaps)
    assert skipped == pruned_lines - 3  # the three read before the prune are not a gap
    assert len(_ticks()) + skipped == 150  # every event is a row or counted in a gap
    assert {g["ref"]["file"] for g in gaps} <= set(pruned)
    assert "aged out before the journal read them" in gaps[0]["summary"]
