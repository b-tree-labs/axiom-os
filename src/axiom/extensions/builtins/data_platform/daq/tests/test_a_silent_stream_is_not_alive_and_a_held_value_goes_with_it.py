# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A stream with no packet in its deadband is not alive, and what is held goes with it."""

from __future__ import annotations

from axiom.extensions.builtins.data_platform.daq.timeline import build_frame

from ._timeline_fixtures import chan, decl, rd, st


def test_a_stream_is_alive_while_packets_arrive_within_its_deadband():
    s = st([], {"fast": [(1.0, 1)]})
    f = build_frame(decl({"fast": 1.0}), s, 1.9)
    assert f.streams["fast"].alive and abs(f.streams["fast"].age_s - 0.9) < 1e-9
    assert f.faults == ()


def test_a_stream_exactly_at_its_deadband_is_still_alive():
    f = build_frame(decl({"fast": 1.0}), st([], {"fast": [(1.0, 1)]}), 2.0)
    assert f.streams["fast"].alive


def test_a_stream_past_its_deadband_is_not_alive_and_the_fault_gives_number_and_limit():
    f = build_frame(decl({"fast": 1.0}), st([], {"fast": [(1.0, 1)]}), 3.5)
    assert not f.streams["fast"].alive
    (fault,) = f.faults
    assert "stream fast" in fault and "2.5 s" in fault and "1 s" in fault


def test_a_stream_that_never_sent_a_packet_says_so():
    f = build_frame(decl({"fast": 1.0}), st(), 3.0)
    s = f.streams["fast"]
    assert not s.alive and s.age_s is None and s.packets == 0
    assert any("stream fast" in x and "never sent a packet" in x for x in f.faults)


def test_a_packet_after_the_step_does_not_keep_the_stream_alive_in_that_frame():
    s = st([], {"fast": [(1.0, 1), (9.0, 2)]})
    f = build_frame(decl({"fast": 1.0}), s, 5.0)
    assert not f.streams["fast"].alive and f.streams["fast"].packets == 1


def test_a_refreshed_channel_older_than_its_limit_is_stale_with_the_number_and_the_limit():
    d = decl({"fast": 10.0}, [chan("fast.a", 0.5)])
    f = build_frame(d, st([rd("fast", "a", 1.0, 1.0)], {"fast": [(1.0, 1)]}), 2.0)
    smp = f.samples["fast.a"]
    assert not smp.usable and "1 s old" in smp.why and "500 ms" in smp.why
    assert any("channel fast.a" in x for x in f.faults)


def test_a_refreshed_channel_within_its_limit_is_usable_with_no_reason():
    d = decl({"fast": 10.0}, [chan("fast.a", 0.5)])
    f = build_frame(d, st([rd("fast", "a", 1.0, 1.0)], {"fast": [(1.0, 1)]}), 1.4)
    assert f.samples["fast.a"].usable and f.samples["fast.a"].why is None


def test_a_held_channel_stays_usable_however_old_while_its_stream_is_alive():
    d = decl({"slow": 100.0}, [chan("slow.mode", held=True)])
    s = st([rd("slow", "mode", "run", 1.0)], {"slow": [(1.0, 1), (50.0, 2)]})
    f = build_frame(d, s, 60.0)
    assert f.samples["slow.mode"].usable and f.samples["slow.mode"].age_s == 59.0


def test_a_held_channel_is_stale_when_its_stream_is_not_alive():
    d = decl({"slow": 5.0}, [chan("slow.mode", held=True)])
    s = st([rd("slow", "mode", "run", 1.0)], {"slow": [(1.0, 1)]})
    f = build_frame(d, s, 60.0)
    smp = f.samples["slow.mode"]
    assert not smp.usable and "stream slow" in smp.why


def test_a_held_channel_whose_stream_comes_back_is_usable_again():
    d = decl({"slow": 5.0}, [chan("slow.mode", held=True)])
    s = st([rd("slow", "mode", "run", 1.0)], {"slow": [(1.0, 1), (59.0, 2)]})
    assert build_frame(d, s, 60.0).samples["slow.mode"].usable


def test_a_reading_the_device_called_bad_is_not_usable():
    d = decl({"fast": 10.0}, [chan("fast.a", 5.0)])
    f = build_frame(d, st([rd("fast", "a", 1.0, 1.0, quality="bad")], {"fast": [(1.0, 1)]}), 1.1)
    assert not f.samples["fast.a"].usable and "bad" in f.samples["fast.a"].why
    assert f.samples["fast.a"].quality == "bad"
