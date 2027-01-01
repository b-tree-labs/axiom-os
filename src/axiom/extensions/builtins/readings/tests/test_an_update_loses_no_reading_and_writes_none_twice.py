# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Two copies never hold one instrument, and a switch between them loses nothing (RDG-008).

The new copy starts beside the old one, waits for the claim and reads the sensor while
it waits. When the old copy stops, the new one takes the instrument over and journals
what it read, less every record the journal already holds. The test is a live feed
through the switch: every record sent while either copy was reading is journaled
exactly once, and ``seq`` has no gap.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from .helpers import journaled
from .sensor import until

pytestmark = pytest.mark.acceptance("RDG-008")


def _times(state_dir):
    return [datetime.fromisoformat(r.record.ts).timestamp() for r in journaled(state_dir)]


def test_a_switch_under_a_live_feed_journals_every_record_once(
    state_dir, declare, sensor, supervise
):
    connector = declare()
    old = supervise(connector)
    assert until(lambda: old.state.value == "running")
    assert until(lambda: len(journaled(state_dir)) >= 10)

    new = supervise(connector)
    assert until(lambda: new.state.value == "waiting")
    assert until(lambda: sensor.readers == 2), "the waiting copy reads too"
    assert until(lambda: new.counters["buffered"] >= 10)

    old.stop()
    assert until(lambda: new.state.value == "running")
    end = len(journaled(state_dir))
    assert until(lambda: len(journaled(state_dir)) >= end + 10)
    new.stop()

    times = _times(state_dir)
    assert len(times) == len(set(times)), "no record written twice"
    # The journal keeps a time to the microsecond: the window allows for that.
    sent = [t for t in sensor.sent if times[0] - 1e-6 <= t <= times[-1] + 1e-6]
    assert times == pytest.approx(sent, abs=1e-6), "no record lost in the switch"
    rows = journaled(state_dir)
    assert [r.envelope.seq for r in rows] == list(range(len(rows)))
    assert new.counters["repeats"] >= 10, "what the old copy wrote, the new one dropped"


def test_only_the_holder_writes(state_dir, declare, sensor, supervise):
    from axiom.extensions.builtins.readings import state as rs

    connector = declare()
    first = supervise(connector)
    assert until(lambda: first.state.value == "running")
    second = supervise(connector)
    assert until(lambda: second.state.value == "waiting")
    assert until(lambda: len(rs.read_standby("meter-1", state_dir)) == 1)

    holder = rs.claim_holder("meter-1", state_dir)
    assert holder is not None and holder["alive"]
    assert rs.read_live("meter-1", state_dir)["copy_id"] == first.copy_id
    assert second.counters["records"] == 0, "a waiting copy keeps what it reads; it writes nothing"
