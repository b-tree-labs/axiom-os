# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``verify`` reads the sensor for a few seconds; the instrument is inactive until one passes (RDG-004).

It reports the records it read, their rate, the channels with their units, the
sensor's clock against the node's (never corrected), and how long the first record
took. A verify that fails records why and the fix.
"""

from __future__ import annotations

import pytest

from .helpers import source_params

pytestmark = pytest.mark.acceptance("RDG-004")


def test_a_passing_verify_reports_what_the_sensor_sent(state_dir, declare, sensor, monkeypatch):
    from axiom.extensions.builtins.readings import connector
    from axiom.extensions.builtins.readings.connector import is_active, verify

    # A second of a sensor that sends fifty a second: three records whatever the machine does.
    monkeypatch.setattr(connector, "VERIFY_S", 1.0)
    declare()
    record = verify("meter-1", state_dir=state_dir)
    assert record.ok, record.error
    report = record.report
    assert report["records"] >= 3
    # How many a second arrived here, which is the machine's doing as much as the sensor's:
    # the figure itself is checked on a clock the test holds, in the next test.
    assert report["rate_hz"] > 0
    assert report["channels"] == {"temp": "degC", "power": "W", "position": "count"}
    assert report["clock_offset_s"] == pytest.approx(-sensor.skew_s, abs=2.0)
    assert report["latency_ms"] >= 0
    assert is_active("meter-1", state_dir=state_dir)


def test_the_rate_is_the_records_that_arrived_per_second(declare, sensor, monkeypatch):
    """On a clock the test holds: a record every 20 ms is 50 Hz, exactly."""
    import time
    from types import SimpleNamespace

    from axiom.extensions.builtins.readings import connector
    from axiom.extensions.builtins.readings.sources import Instant

    now = [1000.0]
    real = connector.build_source

    class Session:
        partial = 0

        def read(self, timeout_s: float) -> Instant:
            now[0] += 0.02  # the next record arrives 20 ms after the last
            return Instant(
                ts=time.time() + sensor.skew_s, values={"temp": 1.0, "power": 2.0, "position": 3.0}
            )

        def close(self) -> None:
            pass

    def build(found):
        source = real(found)
        monkeypatch.setattr(source, "open", Session)
        return source

    clock = SimpleNamespace(monotonic=lambda: now[0], time=time.time)
    monkeypatch.setattr(connector, "build_source", build)
    monkeypatch.setattr(connector, "time", clock)

    report = connector.measure(declare(), seconds=1.0)

    assert report["rate_hz"] == pytest.approx(50.0, abs=0.01)
    assert report["records"] == pytest.approx(51, abs=1)
    assert report["latency_ms"] == pytest.approx(20.0, abs=0.01)


def test_a_failing_verify_leaves_it_inactive_with_the_fix(state_dir, declare, sensor):
    from axiom.extensions.builtins.readings.connector import is_active, verify

    declare(source=source_params(sensor, port=9, connect_timeout_s=1))
    record = verify("meter-1", state_dir=state_dir)
    assert not record.ok
    assert record.code == "unreachable" and record.fix
    assert not is_active("meter-1", state_dir=state_dir)


def test_a_sensor_that_sends_nothing_does_not_verify(state_dir, declare, sensor):
    from axiom.extensions.builtins.readings.connector import verify

    declare(source=source_params(sensor, connect_timeout_s=1))
    sensor.pause()
    record = verify("meter-1", state_dir=state_dir)
    sensor.resume()
    assert not record.ok and record.code == "no-record"


def test_start_refuses_an_instrument_that_never_verified(call, declare):
    declare()
    result = call("readings.start", name="meter-1")
    assert not result.ok
    assert "instrument readings verify meter-1" in " ".join(result.errors)
