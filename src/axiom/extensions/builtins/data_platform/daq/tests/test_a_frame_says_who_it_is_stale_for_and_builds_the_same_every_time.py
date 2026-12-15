# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A frame says who it is stale for, and builds the same every time."""

from __future__ import annotations

import json

from axiom.extensions.builtins.data_platform.daq.timeline import build_frame, frame_to_wire

from ._timeline_fixtures import chan, decl, rd, st


def _decl():
    return decl(
        {"fast": 1.0, "slow": 5.0},
        [
            chan("fast.a", 0.5, needed_by=("control", "display")),
            chan("fast.b", 0.5, needed_by=("display",)),
            chan("slow.m", held=True, needed_by=("control",)),
            chan("slow.n", 1.0),
        ],
    )


def test_a_consumer_is_stale_for_each_channel_it_needs_that_is_unusable():
    s = st(
        [rd("fast", "a", 1.0, 1.0), rd("fast", "b", 1.0, 3.0), rd("slow", "m", "x", 1.0)],
        {"fast": [(3.0, 1)], "slow": [(1.0, 1)]},
    )
    f = build_frame(_decl(), s, 3.2)
    assert set(f.stale_for) == {"control", "display"}
    assert len(f.stale_for["display"]) == 1 and "fast.a" in f.stale_for["display"][0]
    assert len(f.stale_for["control"]) == 1 and "fast.a" in f.stale_for["control"][0]


def test_a_channel_never_reported_makes_its_consumers_stale_too():
    f = build_frame(_decl(), st(), 1.0)
    assert any("never reported" in r for r in f.stale_for["control"])
    assert any("fast.b" in r for r in f.stale_for["display"])


def test_a_consumer_nothing_is_stale_for_is_absent():
    s = st(
        [rd("fast", "a", 1.0, 1.0), rd("fast", "b", 1.0, 1.0), rd("slow", "m", "x", 1.0)],
        {"fast": [(1.0, 1)], "slow": [(1.0, 1)]},
    )
    f = build_frame(_decl(), s, 1.1)
    assert f.stale_for == {}


def test_a_channel_nobody_needs_is_a_fault_but_stales_no_consumer():
    s = st([rd("slow", "n", 1.0, 1.0)], {"slow": [(1.0, 1)]})
    f = build_frame(_decl(), s, 3.0)
    assert any("slow.n" in x for x in f.faults)
    assert all("slow.n" not in r for rs in f.stale_for.values() for r in rs)


def test_two_builds_of_the_same_inputs_are_equal_and_serialize_identically():
    s = st(
        [rd("slow", "m", "x", 1.0), rd("fast", "b", 1.0, 1.0), rd("fast", "a", 1.0, 1.0)],
        {"slow": [(1.0, 1)], "fast": [(1.0, 1), (1.5, 3)]},
    )
    a, b = build_frame(_decl(), s, 4.0), build_frame(_decl(), s, 4.0)
    assert a == b
    assert json.dumps(frame_to_wire(a)) == json.dumps(frame_to_wire(b))


def test_keys_come_out_sorted_whatever_order_things_arrived_in():
    s1 = st([rd("fast", "b", 1.0, 1.0), rd("fast", "a", 1.0, 1.0)])
    s2 = st([rd("fast", "a", 1.0, 1.0), rd("fast", "b", 1.0, 1.0)])
    f1, f2 = build_frame(decl(), s1, 1.0), build_frame(decl(), s2, 1.0)
    assert list(f1.samples) == list(f2.samples) == ["fast.a", "fast.b"]
    assert list(f1.streams) == sorted(f1.streams)
    assert list(f1.stale_for) == sorted(f1.stale_for)
