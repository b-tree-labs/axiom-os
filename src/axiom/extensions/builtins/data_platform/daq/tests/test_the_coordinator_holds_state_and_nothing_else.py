# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The coordinator keeps state and nothing else; the frame builder does the thinking."""

from __future__ import annotations

import threading

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ClockRef,
    Coordinator,
    build_frame,
)

from ._timeline_fixtures import FakeClock, chan, decl, rd, st


def _coord(**kw):
    clock = FakeClock()
    d = decl({"fast": 1.0}, [chan("fast.a", 0.5, needed_by=("control",))])
    return clock, Coordinator(d, clock=clock, wall=lambda: 5e8, **kw)


def test_a_packet_is_stamped_from_the_coordinators_monotonic_clock():
    clock, c = _coord()
    c.packet("fast", 1)
    clock.advance(0.25)
    f = c.frame()
    assert f.streams["fast"].age_s == 0.25 and f.streams["fast"].packets == 1


def test_observe_takes_a_reading_exactly_as_the_caller_stamped_it():
    clock, c = _coord()
    r = rd("fast", "a", 1.0, 99.0, wall=123.0)
    c.observe(r)
    assert c.frame(100.0).samples["fast.a"].time == r.time
    assert c.frame(100.0).samples["fast.a"].age_s == 1.0


def test_receive_stamps_both_times_from_the_injected_clocks_and_returns_the_reading():
    clock, c = _coord()
    r = c.receive("fast", "a", 3.0, unit="K", source_time=9.0, source_clock=ClockRef("s", "host"))
    assert r.time.received_mono == 100.0 and r.time.received_time == 5e8
    assert r.time.source_time == 9.0
    clock.advance(0.1)
    assert abs(c.frame().samples["fast.a"].age_s - 0.1) < 1e-12


def test_a_frame_defaults_to_now_and_can_be_asked_for_an_earlier_step():
    clock, c = _coord()
    c.receive("fast", "a", 1.0)
    clock.advance(1.0)
    c.receive("fast", "a", 2.0)
    assert c.frame().samples["fast.a"].value == 2.0
    assert c.frame(100.5).samples["fast.a"].value == 1.0


def test_a_frame_equals_the_pure_builder_on_the_same_snapshot():
    clock, c = _coord()
    c.packet("fast", 1)
    r = c.receive("fast", "a", 1.0)
    clock.advance(0.7)
    assert c.frame() == build_frame(c.decl, st([r], {"fast": [(100.0, 1)]}), 100.7)


def test_nothing_is_recorded_unless_asked():
    _, c = _coord()
    c.packet("fast", 1)
    c.frame()
    assert c.events() == ()


def test_recorded_events_are_plain_data_in_the_order_given():
    clock, c = _coord(record=True)
    c.packet("fast", 1)
    clock.advance(0.5)
    c.receive("fast", "a", 1.0)
    c.frame()
    kinds = [e["event"] for e in c.events()]
    assert kinds == ["packet", "reading", "frame"]
    assert c.events()[0] == {
        "event": "packet",
        "stream": "fast",
        "seq": 1,
        "mono": 100.0,
        "epoch": None,
    }
    assert c.events()[2] == {"event": "frame", "t_mono": 100.5}
    assert c.events()[1]["reading"]["schema"] == "daq.reading/1"


def test_history_is_bounded_so_a_long_run_does_not_grow_without_limit():
    clock, c = _coord(history=3)
    for i in range(10):
        clock.advance(1.0)
        c.packet("fast", i)
        c.receive("fast", "a", float(i))
    book = c.snapshot()
    assert len(book.readings["fast.a"]) == 3 and len(book.packets["fast"]) == 3
    assert c.frame().streams["fast"].packets == 10  # counters are cumulative, not the window


def test_a_bad_history_bound_is_refused():
    with pytest.raises(ValueError, match="history"):
        Coordinator(decl(), history=0)


def test_many_threads_feeding_it_lose_nothing():
    clock, c = _coord()
    n, workers = 200, 8

    def work(w):
        for i in range(n):
            c.packet("fast", w * n + i)
            c.receive("fast", "a", float(i))
            c.frame()

    ts = [threading.Thread(target=work, args=(w,)) for w in range(workers)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert c.frame().streams["fast"].packets == n * workers
