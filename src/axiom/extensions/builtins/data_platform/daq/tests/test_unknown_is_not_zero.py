# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Unknown is not zero: what a short history cannot tell is carried as None."""

from __future__ import annotations

import json

from axiom.extensions.builtins.data_platform.daq.timeline import (
    build_frame,
    frame_from_wire,
    frame_to_wire,
)

from ._timeline_fixtures import decl, st

D = decl({"slow": 100.0})


def _short():
    return st([], {"slow": [(10.0, 5), (11.0, 6)]}, dropped_packets=["slow"])


def test_a_stream_whose_marks_do_not_reach_back_has_unknown_counters_not_zero():
    s = build_frame(D, _short(), 9.0).streams["slow"]
    assert s.packets is None and s.missing is None and s.age_s is None and s.alive is False


def test_a_stream_that_truly_never_sent_a_packet_has_zero_counters():
    s = build_frame(D, st(), 9.0).streams["slow"]
    assert (s.packets, s.missing) == (0, 0)


def test_a_step_inside_the_window_has_real_counters():
    s = build_frame(D, _short(), 10.5).streams["slow"]
    assert s.packets == 1 and s.missing == 0


def test_the_counters_are_cumulative_over_what_was_dropped():
    # four packets seen, the oldest two dropped, a gap hidden in them
    from axiom.extensions.builtins.data_platform.daq.timeline import Coordinator

    from ._timeline_fixtures import FakeClock

    c = Coordinator(D, clock=FakeClock(), wall=lambda: 0.0, history=2)
    for mono, seq in ((1.0, 1), (2.0, 3), (3.0, 4), (4.0, 5)):
        c.packet("slow", seq, mono=mono)
    s = c.frame(4.0).streams["slow"]
    assert (s.packets, s.missing) == (4, 1)


def test_unknown_counters_survive_the_wire_as_null():
    f = build_frame(D, _short(), 9.0)
    wire = json.loads(json.dumps(frame_to_wire(f)))
    assert wire["streams"]["slow"]["packets"] is None and wire["streams"]["slow"]["missing"] is None
    assert frame_from_wire(wire) == f
