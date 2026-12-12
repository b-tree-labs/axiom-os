# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A step older than the retained history says so; it never looks like "never reported"."""

from __future__ import annotations

from axiom.extensions.builtins.data_platform.daq.timeline import Coordinator, build_frame, replay

from ._timeline_fixtures import FakeClock, chan, decl, rd, st

D = decl({"slow": 100.0}, [chan("slow.m", held=True, needed_by=("control",)), chan("slow.n", 50.0)])


def _state(dropped=True):
    return st(
        [rd("slow", "n", 1.0, 10.0), rd("slow", "n", 2.0, 11.0)],
        {"slow": [(10.0, 5), (11.0, 6)]},
        dropped_readings=["slow.n"] if dropped else (),
        dropped_packets=["slow"] if dropped else (),
    )


def test_a_channel_step_before_the_oldest_kept_reading_says_history_does_not_reach_back():
    f = build_frame(D, _state(), 9.0)
    assert "slow.n" not in f.samples
    (reason,) = [x for x in f.faults if x.startswith("channel slow.n")]
    assert reason == (
        "channel slow.n: history does not reach back to this step: "
        "the oldest kept is 1 s later; raise `history`"
    )
    assert not any("never reported" in x and "slow.n" in x for x in f.faults)


def test_a_stream_step_before_the_oldest_kept_packet_says_so_not_silent():
    f = build_frame(D, _state(), 9.5)
    assert any(
        x
        == "stream slow: history does not reach back to this step: the oldest kept is 500 ms later; raise `history`"
        for x in f.faults
    )
    assert not f.streams["slow"].alive
    assert not any("never sent a packet" in x for x in f.faults)


def test_the_consumers_who_need_the_channel_are_stale_with_that_reason():
    d = decl({"slow": 100.0}, [chan("slow.n", 50.0, needed_by=("control",))])
    f = build_frame(d, _state(), 9.0)
    assert any("history does not reach back" in r for r in f.stale_for["control"])


def test_a_held_channel_whose_stream_history_is_short_gives_that_reason():
    s = st(
        [rd("slow", "m", "x", 1.0)],
        {"slow": [(10.0, 5)]},
        dropped_packets=["slow"],
    )
    f = build_frame(D, s, 5.0)
    assert not f.samples["slow.m"].usable
    assert "history does not reach back" in f.samples["slow.m"].why


def test_a_step_inside_the_window_is_unaffected():
    f = build_frame(D, _state(), 10.5)
    assert f.samples["slow.n"].value == 1.0 and f.samples["slow.n"].usable
    assert f.streams["slow"].alive and f.streams["slow"].packets == 1
    assert not any("history" in x for x in f.faults)


def test_nothing_dropped_means_a_truly_early_step_still_says_never_reported():
    f = build_frame(D, _state(dropped=False), 9.0)
    assert any("slow.n: never reported" in x for x in f.faults)
    assert not any("history" in x for x in f.faults)


def test_the_coordinator_marks_what_it_dropped_and_replay_equals_live():
    clock = FakeClock(100.0)
    c = Coordinator(D, clock=clock, wall=lambda: 0.0, record=True, history=2)
    live = []
    for i in range(6):
        clock.advance(1.0)
        c.packet("slow", i)
        c.receive("slow", "n", float(i))
        live.append(c.frame(clock.t - (4.5 if i == 5 else 0.0)))
    assert any("history does not reach back" in x for x in live[-1].faults)
    assert replay(D, c.events(), history=2) == live


def test_a_coordinator_that_dropped_nothing_does_not_claim_history_is_short():
    clock = FakeClock(100.0)
    c = Coordinator(D, clock=clock, wall=lambda: 0.0, history=8)
    clock.advance(1.0)
    c.receive("slow", "n", 1.0)
    f = c.frame(50.0)
    assert not any("history" in x for x in f.faults)
