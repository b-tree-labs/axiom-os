# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The coordinator can express everything a site-level stand-in already does.

A consumer repository runs a small coordinator that calls itself a stand-in for
this one. Each behaviour it has is restated here in neutral words and proved on
the core coordinator, so the stand-in can be replaced without losing any.
"""

from __future__ import annotations

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ChannelDecl,
    ClockRef,
    Coordinator,
    StreamDecl,
    TimelineDecl,
)

from ._timeline_fixtures import SITE, FakeClock


def _coord(streams, limits=None):
    clock = FakeClock(10.0)
    d = TimelineDecl(
        SITE,
        tuple(StreamDecl(n, db) for n, db in streams.items()),
        tuple(ChannelDecl(k, lim, False, ()) for k, lim in (limits or {}).items()),
    )
    return clock, Coordinator(d, clock=clock, wall=lambda: 0.0)


def test_each_stream_has_its_own_deadband_and_is_alive_only_inside_it():
    clock, c = _coord({"quick": 0.5, "patient": 5.0})
    c.packet("quick", 1)
    c.packet("patient", 1)
    clock.advance(1.0)
    f = c.frame()
    assert not f.streams["quick"].alive and f.streams["patient"].alive


def test_a_stream_that_has_sent_nothing_is_reported_as_having_no_data_yet():
    _, c = _coord({"quick": 0.5})
    f = c.frame()
    assert f.streams["quick"].age_s is None and not f.streams["quick"].alive
    assert any("never sent a packet" in x for x in f.faults)


def test_a_dead_stream_is_a_fault_in_words_with_its_age_and_deadband():
    clock, c = _coord({"quick": 0.5})
    c.packet("quick", 1)
    clock.advance(2.0)
    (fault,) = c.frame().faults
    assert fault == "stream quick: no packet for 2 s, deadband 500 ms"


def test_packet_sequence_gaps_are_counted_and_never_filled():
    _, c = _coord({"quick": 0.5})
    for seq in (1, 2, 5, 6):
        c.packet("quick", seq)
    s = c.frame().streams["quick"]
    assert (s.packets, s.missing) == (4, 2)


def test_a_stream_nobody_declared_is_still_tracked_and_never_judged_by_a_deadband():
    clock, c = _coord({})
    c.packet("stranger", 1)
    clock.advance(1000.0)
    f = c.frame()
    assert f.streams["stranger"].alive and f.faults == ()


def test_a_channel_with_an_age_limit_is_stale_past_it_and_the_fault_says_so():
    clock, c = _coord({"quick": 100.0}, {"quick.a": 0.5})
    c.packet("quick", 1)
    c.receive("quick", "a", 1.0)
    clock.advance(0.75)
    f = c.frame()
    assert "quick.a" in f.samples and not f.samples["quick.a"].usable
    assert "channel quick.a: 750 ms old, limit 500 ms" in f.faults


def test_a_declared_channel_that_never_reported_is_absent_and_a_fault():
    _, c = _coord({"quick": 100.0}, {"quick.a": 0.5})
    f = c.frame()
    assert "quick.a" not in f.samples and "channel quick.a: never reported" in f.faults


def test_the_latest_value_replaces_the_earlier_one_and_age_counts_from_the_latest():
    clock, c = _coord({"quick": 100.0})
    c.receive("quick", "a", 1.0)
    clock.advance(1.0)
    c.receive("quick", "a", 2.0)
    clock.advance(0.25)
    smp = c.frame().samples["quick.a"]
    assert smp.value == 2.0 and smp.age_s == 0.25


def test_the_sources_own_stamp_travels_with_the_value_but_age_never_uses_it():
    clock, c = _coord({"quick": 100.0})
    c.receive("quick", "a", 1.0, source_time=1.0e9, source_clock=ClockRef("src", "host"))
    clock.advance(0.5)
    smp = c.frame().samples["quick.a"]
    assert smp.time.source_time == 1.0e9 and smp.age_s == 0.5


def test_the_value_carries_its_unit_and_a_string_value_is_kept_as_text():
    _, c = _coord({"quick": 100.0})
    c.receive("quick", "a", 1.5, unit="K")
    c.receive("quick", "mode", "run")
    f = c.frame()
    assert f.samples["quick.a"].unit == "K" and f.samples["quick.mode"].value == "run"


def test_a_frame_with_everything_in_limits_has_no_faults():
    clock, c = _coord({"quick": 1.0}, {"quick.a": 1.0})
    c.packet("quick", 1)
    c.receive("quick", "a", 1.0)
    clock.advance(0.1)
    assert c.frame().faults == ()
