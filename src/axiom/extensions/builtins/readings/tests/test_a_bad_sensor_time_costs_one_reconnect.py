# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A record whose time is not a time costs one reconnect, never the instrument (RDG-007).

TCP is a byte stream with no record markers: a read that lands mid-record decodes every
later record as garbage until the reader realigns, and a garbage float is often NaN or
huge. So ``tcp_struct`` refuses a time that is not finite or not a plausible date with
``bad-record``, capture reconnects and finds the boundary again, and no single record,
from any reader, ends the capture thread.
"""

from __future__ import annotations

import math
import struct

import pytest

from .helpers import journaled, source_params
from .sensor import FORMAT, until

pytestmark = pytest.mark.acceptance("RDG-007")

BAD_TIMES = {
    "nan": math.nan,
    "inf": math.inf,
    "minus-inf": -math.inf,
    "zero": 0.0,
    "negative": -1.0,
    "before-2000": 9.0e8,
    "after-2100": 4.2e9,
    "huge": 1.0e300,
}


@pytest.fixture
def quick_backoff(monkeypatch):
    from axiom.extensions.builtins.readings import capture

    monkeypatch.setattr(capture, "STALL_S", 0.3)
    monkeypatch.setattr(capture, "FIRST_RECORD_GRACE_S", 0.3)
    monkeypatch.setattr(capture, "BACKOFF_BASE_S", 0.05)


def _reader(sensor):
    from axiom.extensions.builtins.readings.sources.tcp_struct import TcpStructSource

    params = source_params(sensor)
    params.pop("kind")
    return TcpStructSource.from_params(params)


@pytest.mark.parametrize("ts", BAD_TIMES.values(), ids=BAD_TIMES.keys())
def test_decode_refuses_a_time_that_is_not_one(sensor, ts):
    from axiom.extensions.builtins.readings.sources import ReadingsSourceError

    with pytest.raises(ReadingsSourceError) as refused:
        _reader(sensor).decode(struct.pack(FORMAT, ts, 20.0, 1000.0, 1.0))

    assert refused.value.code == "bad-record"
    assert "ts" in str(refused.value) and refused.value.fix


def test_decode_takes_a_plausible_time(sensor):
    instant = _reader(sensor).decode(struct.pack(FORMAT, 1.8e9, 20.0, 1000.0, 1.0))

    assert instant.ts == 1.8e9


@pytest.mark.parametrize("ts", BAD_TIMES.values(), ids=BAD_TIMES.keys())
def test_a_bad_time_from_the_sensor_costs_one_reconnect(
    state_dir, declare, sensor, supervise, quick_backoff, ts
):
    sup = supervise(declare())
    assert until(lambda: len(journaled(state_dir)) >= 3)

    sensor.time_next(ts)

    assert until(lambda: sup.counters["reconnects"] >= 1), "the bad record ended the session"
    before = len(journaled(state_dir))
    assert until(lambda: len(journaled(state_dir)) >= before + 5), "capture went on"
    assert sup._thread.is_alive()
    assert until(lambda: sup.state.value == "running")
    rows = journaled(state_dir)
    assert [r.envelope.seq for r in rows] == list(range(len(rows)))


class _UncheckedSession:
    """A reader that hands on whatever time it decoded: one bad instant, then good ones."""

    partial = 0

    def __init__(self, times):
        self._times = times
        self._closed = False

    def read(self, timeout_s):
        import time

        if self._closed or not self._times:
            return None
        time.sleep(0.01)
        from axiom.extensions.builtins.readings.sources import Instant

        return Instant(ts=self._times.pop(0), values={"temp": 1.0, "power": 2.0, "position": 3.0})

    def close(self):
        self._closed = True


@pytest.mark.parametrize("ts", [math.nan, math.inf, 1.0e300], ids=["nan", "inf", "huge"])
def test_no_single_record_from_any_reader_ends_the_capture_thread(
    state_dir, declare, supervise, quick_backoff, ts
):
    import time
    from types import SimpleNamespace

    opened = []

    def build(connector):
        def open_session():
            start = time.time() + len(opened)
            times = [start, ts, start + 0.5] if not opened else [start + i / 10 for i in range(50)]
            opened.append(1)
            return _UncheckedSession(times)

        return SimpleNamespace(open=open_session)

    sup = supervise(declare(), build=build)

    assert until(lambda: len(opened) >= 2), "the bad record cost a reconnect"
    assert until(lambda: len(journaled(state_dir)) >= 5), "capture went on"
    assert sup._thread.is_alive()
    assert sup.counters["reconnects"] >= 1
    assert sup.counters["unwritten"] >= 1, "the record that could not be written is counted"
