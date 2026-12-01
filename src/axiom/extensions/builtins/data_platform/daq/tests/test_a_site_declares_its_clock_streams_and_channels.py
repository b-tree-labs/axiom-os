# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A site declares its clock, streams and channels as configuration (ADR-266 decision 2)."""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ChannelDecl,
    ClockRef,
    StreamDecl,
    TimelineDecl,
)

GOOD = {
    "site_clock": {"id": "gps-1", "kind": "hardware"},
    "streams": [{"name": "fast", "deadband_s": 0.5}, {"name": "slow", "deadband_s": 5}],
    "channels": [
        {"key": "fast.a", "max_age_s": 0.2, "needed_by": ["control", "display"]},
        {"key": "slow.b", "held": True, "needed_by": ["display"]},
    ],
}


def test_a_site_writes_its_declaration_as_a_mapping():
    d = TimelineDecl.from_mapping(GOOD)
    assert d.site_clock == ClockRef("gps-1", "hardware")
    assert d.streams == (StreamDecl("fast", 0.5), StreamDecl("slow", 5.0))
    assert d.channels[0] == ChannelDecl("fast.a", 0.2, False, ("control", "display"))
    assert d.channels[1] == ChannelDecl("slow.b", None, True, ("display",))


def test_two_sites_with_different_clocks_use_the_same_code():
    a = TimelineDecl.from_mapping({**GOOD, "site_clock": {"id": "x", "kind": "network"}})
    assert a.site_clock.kind == "network"


@pytest.mark.parametrize(
    "path,bad",
    [
        ("top", {**GOOD, "extra": 1}),
        ("site_clock", {**GOOD, "site_clock": {"id": "a", "kind": "host", "x": 1}}),
        ("streams[0]", {**GOOD, "streams": [{"name": "f", "deadband_s": 1, "oops": 2}]}),
        (
            "channels[0]",
            {**GOOD, "channels": [{"key": "fast.a", "max_age_s": 1, "colour": "red"}]},
        ),
    ],
)
def test_an_unknown_key_is_refused_and_the_error_says_which_and_where(path, bad):
    with pytest.raises(ValueError) as err:
        TimelineDecl.from_mapping(bad)
    text = str(err.value)
    assert path in text
    assert any(k in text for k in ("extra", "'x'", "oops", "colour"))


def test_a_missing_required_key_is_refused_by_name():
    with pytest.raises(ValueError, match="site_clock"):
        TimelineDecl.from_mapping({"streams": [], "channels": []})
    with pytest.raises(ValueError, match="deadband_s"):
        TimelineDecl.from_mapping({**GOOD, "streams": [{"name": "f"}]})


def test_a_stream_deadband_must_be_a_positive_number():
    for bad in (0, -1, float("inf"), "1"):
        with pytest.raises(ValueError, match="deadband"):
            StreamDecl("f", bad)


def test_a_channel_age_limit_must_be_positive_when_given():
    with pytest.raises(ValueError, match="max_age_s"):
        ChannelDecl("f.a", 0, False, ())


def test_a_held_channel_has_no_age_limit_because_its_stream_decides():
    with pytest.raises(ValueError, match="held"):
        ChannelDecl("f.a", 1.0, True, ())


def test_a_channel_key_is_stream_dot_channel_of_a_declared_stream():
    with pytest.raises(ValueError, match="stream.channel"):
        ChannelDecl("nodot", 1.0, False, ())
    bad = {**GOOD, "channels": [{"key": "ghost.a", "max_age_s": 1}]}
    with pytest.raises(ValueError, match="ghost"):
        TimelineDecl.from_mapping(bad)


def test_a_name_declared_twice_is_refused():
    with pytest.raises(ValueError, match="fast"):
        TimelineDecl.from_mapping({**GOOD, "streams": [{"name": "fast", "deadband_s": 1}] * 2})
    with pytest.raises(ValueError, match="fast.a"):
        TimelineDecl.from_mapping({**GOOD, "channels": [{"key": "fast.a", "max_age_s": 1}] * 2})


def test_the_declaration_is_frozen_and_orders_by_name():
    d = TimelineDecl.from_mapping(
        {
            **GOOD,
            "streams": [{"name": "z", "deadband_s": 1}, {"name": "a", "deadband_s": 1}],
            "channels": [],
        }
    )
    assert [s.name for s in d.streams] == ["a", "z"]
