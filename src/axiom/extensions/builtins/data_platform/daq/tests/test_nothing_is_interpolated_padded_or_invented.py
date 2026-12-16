# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Nothing is interpolated, padded or invented (ADR-266 decision 5)."""

from __future__ import annotations

from axiom.extensions.builtins.data_platform.daq.timeline import build_frame

from ._timeline_fixtures import chan, decl, rd, st


def test_a_channel_nothing_has_reported_is_absent_from_the_samples():
    f = build_frame(decl({"fast": 1.0}, [chan("fast.a", 1.0)]), st(), 1.0)
    assert f.samples == {}


def test_a_declared_channel_never_reported_is_a_fault_that_says_so():
    f = build_frame(decl({"fast": 1.0}, [chan("fast.a", 1.0)]), st(), 1.0)
    assert any("fast.a" in x and "never reported" in x for x in f.faults)


def test_an_undeclared_channel_never_reported_is_not_a_fault():
    f = build_frame(decl({"fast": 1.0}), st(), 1.0)
    assert not any("never reported" in x for x in f.faults)


def test_a_slow_channel_is_not_given_a_value_at_the_fast_rate():
    d = decl({"fast": 100.0, "slow": 100.0})
    s = st(
        [rd("slow", "t", 20.0, 0.0)] + [rd("fast", "x", float(i), float(i)) for i in range(1, 6)]
    )
    frames = [build_frame(d, s, float(t)) for t in range(1, 6)]
    # the slow value is the same one reading every time, only its age grows
    assert [f.samples["slow.t"].value for f in frames] == [20.0] * 5
    assert [f.samples["slow.t"].age_s for f in frames] == [1.0, 2.0, 3.0, 4.0, 5.0]


def test_gaps_in_a_streams_sequence_numbers_are_counted_and_never_filled():
    s = st([], {"fast": [(1.0, 1), (2.0, 2), (3.0, 6)]})
    f = build_frame(decl({"fast": 10.0}), s, 3.0)
    assert f.streams["fast"].packets == 3
    assert f.streams["fast"].missing == 3
    assert f.samples == {}


def test_a_repeated_sequence_number_hides_no_gap_and_a_late_one_fills_only_its_own():
    # seen {1, 2, 4, 5}: 3 was never seen, whatever the repeats
    f = build_frame(
        decl({"fast": 10.0}),
        st([], {"fast": [(1.0, 1), (2.0, 2), (3.0, 2), (4.0, 4), (5.0, 5)]}),
        5.0,
    )
    assert (f.streams["fast"].packets, f.streams["fast"].missing) == (5, 1)
    # 5 then 3 then 6: seen {3, 5, 6}, so 4 was never seen
    f = build_frame(decl({"fast": 10.0}), st([], {"fast": [(1.0, 5), (2.0, 3), (3.0, 6)]}), 3.0)
    assert (f.streams["fast"].packets, f.streams["fast"].missing) == (3, 1)


def test_a_stream_never_declared_but_heard_from_is_listed():
    s = st([rd("odd", "z", 1.0, 1.0)], {"odd": [(1.0, 1)]})
    f = build_frame(decl({"fast": 1.0}), s, 1.0)
    assert "odd" in f.streams and f.samples["odd.z"].usable
