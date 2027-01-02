# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A short history is a fault for every channel it applies to, declared or not."""

from __future__ import annotations

import json

from axiom.extensions.builtins.data_platform.daq.timeline import (
    build_frame,
    frame_from_wire,
    frame_to_wire,
)

from ._timeline_fixtures import chan, decl, rd, st

D = decl({"s": 100.0}, [chan("s.known", 50.0, needed_by=("control",))])


def _state():
    return st(
        [rd("s", "known", 1.0, 10.0), rd("s", "other", 2.0, 10.0)],
        {"s": [(10.0, 1)]},
        dropped_readings=["s.known", "s.other"],
        dropped_packets=["s"],
    )


def test_an_undeclared_channel_with_a_short_history_is_a_fault():
    f = build_frame(D, _state(), 9.0)
    assert any(x.startswith("channel s.other: history does not reach back") for x in f.faults)


def test_it_is_visible_in_the_frame_itself_not_only_in_the_sentence():
    f = build_frame(D, _state(), 9.0)
    assert set(f.unknown) == {"s.known", "s.other"}
    assert "history does not reach back" in f.unknown["s.other"]


def test_samples_stay_honest_nothing_is_invented_for_an_unknown_channel():
    f = build_frame(D, _state(), 9.0)
    assert f.samples == {}


def test_stale_for_still_comes_only_from_declared_channels():
    f = build_frame(D, _state(), 9.0)
    assert set(f.stale_for) == {"control"}
    assert all("s.other" not in r for r in f.stale_for["control"])


def test_a_step_inside_the_window_has_nothing_unknown():
    f = build_frame(D, _state(), 10.5)
    assert f.unknown == {} and set(f.samples) == {"s.known", "s.other"}
    assert not any("history" in x for x in f.faults)


def test_a_channel_nothing_dropped_for_is_never_unknown_it_is_just_absent():
    f = build_frame(D, st([], {"s": [(10.0, 1)]}), 9.0)
    assert f.unknown == {}


def test_unknown_travels_on_the_wire():
    f = build_frame(D, _state(), 9.0)
    wire = json.loads(json.dumps(frame_to_wire(f)))
    assert list(wire["unknown"]) == ["s.known", "s.other"]
    assert frame_from_wire(wire) == f
