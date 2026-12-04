# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A different timing implementation can be plugged in, by builder or by frames on the wire."""

from __future__ import annotations

import dataclasses
import json

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ConformanceError,
    Coordinator,
    build_frame,
    check_frames_wire,
    decl_from_wire,
    decl_to_wire,
    event_to_wire,
    frame_to_wire,
    replay,
)

from ._timeline_fixtures import FakeClock, chan, decl


class Spy:
    """A builder that records the steps it was asked for and delegates to the reference."""

    def __init__(self):
        self.steps = []

    def __call__(self, d, state, t_mono):
        self.steps.append(t_mono)
        return build_frame(d, state, t_mono)


D = decl(
    {"s": 1.0}, [chan("s.a", 0.5, needed_by=("control",), usable_qualities=("good", "suspect"))]
)


def _run(build=None):
    kw = {} if build is None else {"build": build}
    clock = FakeClock(10.0)
    c = Coordinator(D, clock=clock, wall=lambda: 0.0, record=True, **kw)
    for i in range(6):
        clock.advance(0.3)
        c.packet("s", i + 1)
        c.receive("s", "a", float(i))
        c.frame()
    return c


def test_the_coordinator_builds_every_frame_with_the_builder_it_was_given():
    spy = Spy()
    c = _run(spy)
    assert len(spy.steps) == 6
    assert c.frame(11.0) == build_frame(D, c.snapshot(), 11.0)


def test_the_default_builder_is_the_reference():
    assert _run().frame(11.0) == _run(Spy()).frame(11.0)


def test_replay_takes_a_builder_too():
    c = _run()
    spy = Spy()
    frames = replay(D, c.events(), build=spy)
    assert len(spy.steps) == len(frames) == 6
    assert frames == replay(D, c.events())


def _wire(c):
    d = decl_to_wire(D)
    events = [event_to_wire(e) for e in c.events()]
    frames = [frame_to_wire(f) for f in replay(D, c.events())]
    return d, json.loads(json.dumps(events)), json.loads(json.dumps(frames))


def test_a_declaration_round_trips_on_the_wire():
    w = json.loads(json.dumps(decl_to_wire(D)))
    assert w["schema"] == "daq.decl/1" and decl_from_wire(w) == D
    with pytest.raises(ValueError, match="daq.decl/1"):
        decl_from_wire({**w, "schema": "daq.decl/9"})


def test_frames_another_implementation_produced_are_checked_against_the_reference():
    d, events, frames = _wire(_run())
    assert check_frames_wire(d, events, frames) == 6


def test_a_frame_that_differs_is_reported_with_where_and_how():
    d, events, frames = _wire(_run())
    frames[3]["samples"]["s.a"]["age_s"] += 0.25
    with pytest.raises(ConformanceError) as err:
        check_frames_wire(d, events, frames)
    text = str(err.value)
    assert "frame 3" in text and "samples.s.a.age_s" in text


def test_a_tolerance_allows_last_digit_differences_only_when_asked():
    d, events, frames = _wire(_run())
    frames[2]["samples"]["s.a"]["age_s"] += 1e-12
    with pytest.raises(ConformanceError):
        check_frames_wire(d, events, frames)
    assert check_frames_wire(d, events, frames, abs_tol=1e-9) == 6


def test_a_missing_or_extra_frame_is_reported():
    d, events, frames = _wire(_run())
    with pytest.raises(ConformanceError, match="6 frames.*5"):
        check_frames_wire(d, events, frames[:-1])
    with pytest.raises(ConformanceError, match="frame 6"):
        check_frames_wire(d, events, [*frames, frames[0]])


def test_a_frame_with_an_unknown_schema_is_refused_with_a_sentence():
    d, events, frames = _wire(_run())
    frames[0]["schema"] = "daq.frame/9"
    with pytest.raises(ConformanceError, match="daq.frame/9"):
        check_frames_wire(d, events, frames)


def test_the_same_events_can_always_be_run_through_a_second_builder_and_compared():
    c = _run()
    other = Spy()
    assert replay(D, c.events(), build=other) == replay(D, c.events())
    assert dataclasses.is_dataclass(replay(D, c.events())[0])
