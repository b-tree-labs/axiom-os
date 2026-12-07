# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A held instrument journals every record first, timed by the sensor (RDG-005, RDG-006).

Nothing has to be attached: capture journals whether or not a trigger reads. The
record's ``ts`` is the sensor's time and ``received_at`` the node's; the record is
the DAQ core's, in the instrument's own journal and feed.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from .helpers import journaled
from .sensor import until


@pytest.mark.acceptance("RDG-005")
def test_every_record_sent_is_journaled_once_and_in_order(state_dir, declare, sensor, supervise):
    from axiom.extensions.builtins.data_platform.daq import verify_chain

    sup = supervise(declare())
    assert until(lambda: len(journaled(state_dir)) >= 20)
    sup.stop()

    rows = journaled(state_dir)
    times = [datetime.fromisoformat(r.record.ts).timestamp() for r in rows]
    assert times == sorted(times) and len(set(times)) == len(times)
    # The journal keeps a time to the microsecond: the window allows for that.
    sent = [t for t in sensor.sent if times[0] - 1e-6 <= t <= times[-1] + 1e-6]
    assert times == pytest.approx(sent, abs=1e-6), "every record the sensor sent, none twice"
    assert [r.envelope.seq for r in rows] == list(range(len(rows)))
    assert verify_chain(rows) == []


@pytest.mark.acceptance("RDG-006")
def test_a_record_carries_the_sensors_time_and_the_nodes(state_dir, declare, sensor, supervise):
    supervise(declare(sensitivity="restricted"))
    assert until(lambda: len(journaled(state_dir)) >= 3)

    first = journaled(state_dir)[0]
    e, r = first.envelope, first.record
    assert (e.producer_id, e.feed) == ("readings-meter-1", "readings.meter-1")
    assert (e.source_class, e.model_ref, e.payload_kind) == ("measured", None, "records")
    assert r.schema_id == "test/meter-v1"
    assert set(r.values) == {"temp", "power", "position"}
    assert r.quality == "good" and r.sensitivity == "restricted"
    sensor_time = datetime.fromisoformat(r.ts)
    node_time = datetime.fromisoformat(r.tags["received_at"])
    assert sensor_time.tzinfo is not None and node_time.tzinfo is not None
    assert (node_time - sensor_time).total_seconds() == pytest.approx(-sensor.skew_s, abs=2.0)
    assert sensor_time.timestamp() in [pytest.approx(t, abs=1e-6) for t in sensor.sent]


@pytest.mark.acceptance("RDG-006")
def test_a_value_that_is_not_a_number_is_null_and_the_record_uncertain(
    state_dir, declare, sensor, supervise
):
    supervise(declare())
    assert until(lambda: len(journaled(state_dir)) >= 2)
    sensor.nan_next()
    assert until(lambda: any(r.record.values["power"] is None for r in journaled(state_dir)))
    bad = next(r for r in journaled(state_dir) if r.record.values["power"] is None)
    assert bad.record.quality == "uncertain"
    assert bad.record.values["temp"] is not None


@pytest.mark.acceptance("RDG-005")
def test_the_holder_says_what_it_journaled(state_dir, declare, sensor, supervise):
    from axiom.extensions.builtins.readings import state as rs

    sup = supervise(declare())
    assert until(lambda: (rs.read_live("meter-1", state_dir) or {}).get("records", 0) >= 10)
    live = rs.read_live("meter-1", state_dir)
    assert live["state"] == "running" and live["pid"] == sup.snapshot()["pid"]
    assert live["rate_hz"] and live["clock_offset_s"] == pytest.approx(-sensor.skew_s, abs=2.0)
    assert live["journal"]["records"] >= 10 and live["journal"]["bytes"] > 0
