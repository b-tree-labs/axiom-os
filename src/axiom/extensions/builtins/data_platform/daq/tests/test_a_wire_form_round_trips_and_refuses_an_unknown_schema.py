# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The wire forms are versioned, plain, and round-trip (ADR-266)."""

from __future__ import annotations

import json

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ClockRef,
    Derived,
    build_frame,
    frame_from_wire,
    frame_to_wire,
    reading_from_wire,
    reading_to_wire,
)

from ._timeline_fixtures import chan, decl, rd, st


def _full_reading():
    return rd(
        "loop",
        "x",
        1.5,
        2.0,
        unit="K",
        quality="suspect",
        seq=9,
        derived=Derived("fast.x", "boxcar", 0.25, {"n": 8, "a": 1}),
        source_time=77.0,
        source_clock=ClockRef("src", "network"),
        offset=0.002,
        unc=0.0005,
    )


def test_a_reading_round_trips_through_json():
    r = _full_reading()
    wire = json.loads(json.dumps(reading_to_wire(r)))
    assert reading_from_wire(wire) == r


def test_a_reading_without_source_time_or_offset_round_trips_as_absent_not_zero():
    r = rd("fast", "a", "on", 1.0)
    wire = reading_to_wire(r)
    assert wire["time"]["source_time"] is None and wire["time"]["offset_s"] is None
    assert reading_from_wire(json.loads(json.dumps(wire))) == r


def test_a_reading_wire_form_names_its_schema():
    assert reading_to_wire(rd("fast", "a", 1.0, 1.0))["schema"] == "daq.reading/1"


def test_a_frame_round_trips_through_json():
    d = decl(
        {"fast": 1.0, "slow": 5.0},
        [chan("fast.a", 0.5, needed_by=("control",)), chan("slow.m", held=True)],
    )
    s = st(
        [_full_reading(), rd("fast", "a", 1.0, 1.0), rd("slow", "m", "x", 1.0)],
        {"fast": [(1.0, 1), (2.0, 4)], "slow": [(1.0, 1)]},
    )
    f = build_frame(d, s, 3.5)
    assert f.faults and f.stale_for  # the round trip covers the interesting fields
    wire = json.loads(json.dumps(frame_to_wire(f)))
    assert frame_from_wire(wire) == f


def test_a_frame_wire_form_names_its_schema():
    assert frame_to_wire(build_frame(decl(), st(), 1.0))["schema"] == "daq.frame/1"


@pytest.mark.parametrize(
    "fn,good", [(reading_from_wire, "daq.reading/1"), (frame_from_wire, "daq.frame/1")]
)
def test_an_unknown_schema_is_refused_with_a_sentence_naming_both(fn, good):
    with pytest.raises(ValueError) as err:
        fn({"schema": "daq.thing/9"})
    assert "daq.thing/9" in str(err.value) and good in str(err.value)


def test_a_missing_schema_is_refused_and_a_frame_is_not_taken_for_a_reading():
    with pytest.raises(ValueError, match="schema"):
        reading_from_wire({})
    frame = frame_to_wire(build_frame(decl(), st(), 1.0))
    with pytest.raises(ValueError, match="daq.reading/1"):
        reading_from_wire(frame)
