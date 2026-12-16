# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``tcp_struct``: fixed-size binary records over TCP, decoded by a ``struct`` format (RDG-002).

One field is the record's time, in seconds since the epoch; the others are the
channels. A record cut short is dropped and counted, and a float that is not a
number is ``None``.
"""

from __future__ import annotations

import math

import pytest

from .helpers import source_params
from .sensor import FIELDS, until

pytestmark = pytest.mark.acceptance("RDG-002")


def _build(**params):
    from axiom.extensions.builtins.readings.sources import source_kind

    kind = source_kind("tcp_struct")
    kind.validate(params)
    return kind.build(params)


def test_the_channels_are_the_fields_without_the_time(sensor):
    params = source_params(sensor)
    params.pop("kind")
    source = _build(**params)
    assert source.kind == "tcp_struct"
    assert source.channels == ("temp", "power", "position")
    assert source.redacted()["port"] == sensor.port


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"format": "d3f"}, "byte order"),
        ({"format": "<d3s"}, "number"),
        ({"format": "<d3"}, "struct format"),
        ({"fields": ["ts", "temp", "power"]}, "4 values"),
        ({"fields": ["ts", "temp", "temp", "position"]}, "twice"),
        ({"time": "when"}, "when"),
        ({"port": "five"}, "port"),
        ({"host": ""}, "host"),
    ],
)
def test_settings_that_cannot_decode_a_record_are_refused(sensor, change, says):
    from axiom.extensions.builtins.readings.sources import InvalidSourceConfig

    params = source_params(sensor)
    params.pop("kind")
    params.update(change)
    with pytest.raises(InvalidSourceConfig) as refused:
        _build(**params)
    assert says in str(refused.value) and refused.value.fix


def test_a_session_reads_every_record_with_the_sensors_time(sensor):
    params = source_params(sensor)
    params.pop("kind")
    session = _build(**params).open()
    try:
        assert until(lambda: sensor.readers == 1)
        first = session.read(timeout_s=2.0)
        second = session.read(timeout_s=2.0)
    finally:
        session.close()
    assert first is not None and second is not None
    assert second.ts > first.ts
    assert first.ts in sensor.sent and second.ts in sensor.sent
    assert set(first.values) == set(FIELDS) - {"ts"}
    assert first.values["power"] == sensor.power[first.ts], "the values sent with that time"
    assert second.values["power"] == sensor.power[second.ts]


def test_a_value_that_is_not_a_number_is_none(sensor):
    params = source_params(sensor)
    params.pop("kind")
    session = _build(**params).open()
    try:
        assert until(lambda: sensor.readers == 1)
        session.read(timeout_s=2.0)
        sensor.nan_next()
        # However many records were already on their way when it was asked for, the one
        # that is not a number comes after them: read up to it, not a fixed three.
        seen = []
        while len(seen) < 100 and not any(s.values["power"] is None for s in seen):
            seen.append(session.read(timeout_s=2.0))
    finally:
        session.close()
    assert sum(s.values["power"] is None for s in seen) == 1
    assert all(v is None or not math.isnan(v) for s in seen for v in s.values.values())


def test_a_record_cut_short_is_dropped_and_the_session_ends(sensor):
    params = source_params(sensor)
    params.pop("kind")
    session = _build(**params).open()
    try:
        assert until(lambda: sensor.readers == 1)
        session.read(timeout_s=2.0)
        sensor.half_next()
        ends = None
        for _ in range(50):
            ends = session.read(timeout_s=2.0)
            if ends is None:
                break
    finally:
        session.close()
    assert ends is None
    assert session.partial == 1


def test_no_record_in_time_is_a_stall(sensor):
    from axiom.extensions.builtins.readings.sources import StallTimeout

    params = source_params(sensor)
    params.pop("kind")
    session = _build(**params).open()
    try:
        sensor.pause()
        with pytest.raises(StallTimeout):
            for _ in range(10):
                session.read(timeout_s=0.2)
    finally:
        sensor.resume()
        session.close()


def test_a_sensor_nobody_answers_is_unreachable_with_a_fix():
    from axiom.extensions.builtins.readings.sources import ReadingsSourceError

    source = _build(
        host="127.0.0.1", port=9, format="<d3f", fields=list(FIELDS), time="ts", connect_timeout_s=1
    )
    with pytest.raises(ReadingsSourceError) as refused:
        source.open()
    assert refused.value.code == "unreachable" and "127.0.0.1:9" in refused.value.fix
