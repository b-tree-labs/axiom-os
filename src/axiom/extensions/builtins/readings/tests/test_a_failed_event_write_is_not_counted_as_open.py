# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""An event that did not reach the journal is not counted, and its episode is not open (RDG-014).

The runner keeps the episodes that are open (a ``started`` waiting for its ``ended``) and
closes any left open at stop. That list mirrors what was saved. A ``started`` whose write
failed was never saved, so it must not be closed later by an ``ended`` that has no start.
"""

from __future__ import annotations

import pytest

from .triggers_fakes import Level

pytestmark = pytest.mark.acceptance("RDG-014")


def _record(seq: int, position: float):
    from axiom.extensions.builtins.readings.record import Record

    return Record(
        stream="meter-1",
        ts=f"2026-11-22T10:00:{seq:02d}.000+00:00",
        received_at=f"2026-11-22T10:00:{seq:02d}.100+00:00",
        values={"position": position},
        seq=seq,
    )


def _runner(written: list, *, fail_first: int):
    from axiom.extensions.builtins.readings.runner import TriggerRunner

    failures = iter(range(fail_first))

    def record(event) -> None:
        if next(failures, None) is not None:
            raise OSError(28, "No space left on device")
        written.append(event)

    runner = TriggerRunner(
        "meter-1", "level", {"name": "level"}, Level({"above": 3}), record=record
    )
    runner.start()
    assert runner.state == "running"
    return runner


def test_a_started_that_was_not_written_is_not_open_and_is_not_closed_at_stop():
    written: list = []
    runner = _runner(written, fail_first=1)

    runner.feed(_record(0, 5.0))  # above the level: `started`, and the write fails

    health = runner.health()
    assert health["open"] == [], "an episode that was never saved is not open"
    assert health["events"] == 0, "an event that was not written is not counted"
    assert health["errors"] == 1 and "could not write the event" in health["last_error"]

    closed = runner.stop()

    assert closed == [] and written == [], "nothing closes an episode that has no start"


def test_an_ended_that_was_not_written_leaves_the_episode_open_for_stop_to_close():
    from axiom.extensions.builtins.readings.runner import REASON_STOPPED

    written: list = []
    runner = _runner(written, fail_first=0)
    runner.feed(_record(0, 5.0))
    assert [e.kind for e in written] == ["started"]
    key = written[0].incident_key

    def refuse(event) -> None:
        raise OSError(28, "No space left on device")

    writes, runner._record = runner._record, refuse
    runner.feed(_record(1, 1.0))  # back under the level: `ended`, and the write fails
    assert runner.health()["open"] == [key], "the journal still has it open"
    assert runner.health()["events"] == 1

    runner._record = writes
    closed = runner.stop()

    assert [e.kind for e in written] == ["started", "ended"]
    assert closed[0].incident_key == key and closed[0].detail["reason"] == REASON_STOPPED


def test_a_written_event_is_counted_and_its_episode_is_open():
    written: list = []
    runner = _runner(written, fail_first=0)

    runner.feed(_record(0, 5.0))

    health = runner.health()
    assert health["events"] == 1 and health["open"] == [written[0].incident_key]
