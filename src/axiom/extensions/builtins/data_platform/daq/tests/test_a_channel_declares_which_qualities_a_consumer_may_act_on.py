# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A site declares which qualities a consumer may act on; the default is conservative."""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ChannelDecl,
    TimelineDecl,
    build_frame,
)

from ._timeline_fixtures import chan, decl, rd, st


def _frame(quality, **chan_kw):
    d = decl({"fast": 10.0}, [chan("fast.a", 5.0, needed_by=("control",), **chan_kw)])
    s = st([rd("fast", "a", 1.0, 1.0, quality=quality)], {"fast": [(1.0, 1)]})
    return build_frame(d, s, 1.1)


def test_a_declared_channel_accepts_only_good_by_default():
    assert ChannelDecl("f.a").usable_qualities == ("good",)
    assert _frame("good").samples["fast.a"].usable


def test_the_source_marking_a_value_stale_suspect_saturated_or_bad_makes_it_unusable_by_default():
    for q in ("stale", "suspect", "saturated", "bad"):
        smp = _frame(q).samples["fast.a"]
        assert not smp.usable and smp.quality == q


def test_a_channel_that_declares_it_accepts_suspect_may_use_a_suspect_value():
    f = _frame("suspect", usable_qualities=("good", "suspect"))
    assert f.samples["fast.a"].usable and f.faults == ()
    assert not _frame("stale", usable_qualities=("good", "suspect")).samples["fast.a"].usable


def test_the_reason_names_the_quality_and_what_the_channel_accepts():
    why = _frame("suspect").samples["fast.a"].why
    assert why == "channel fast.a: quality is suspect, this channel accepts good"
    why2 = _frame("bad", usable_qualities=("good", "suspect")).samples["fast.a"].why
    assert why2 == "channel fast.a: quality is bad, this channel accepts good, suspect"


def test_an_unusable_quality_is_a_fault_and_makes_the_consumers_that_need_it_stale():
    f = _frame("saturated")
    assert any("quality is saturated" in x for x in f.faults)
    assert any("quality is saturated" in r for r in f.stale_for["control"])


def test_an_undeclared_channel_keeps_the_old_rule_only_bad_is_unusable():
    d = decl({"fast": 10.0})
    for q, usable in (
        ("good", True),
        ("suspect", True),
        ("stale", True),
        ("saturated", True),
        ("bad", False),
    ):
        s = st([rd("fast", "x", 1.0, 1.0, quality=q)], {"fast": [(1.0, 1)]})
        assert build_frame(d, s, 1.0).samples["fast.x"].usable is usable


def test_the_list_is_checked_against_the_quality_vocabulary():
    with pytest.raises(ValueError) as err:
        ChannelDecl("f.a", usable_qualities=("good", "ok"))
    assert "ok" in str(err.value) and "saturated" in str(err.value)


def test_an_empty_list_is_refused_with_a_sentence():
    with pytest.raises(ValueError, match="accepts no quality"):
        ChannelDecl("f.a", usable_qualities=())


def test_a_site_writes_it_in_configuration():
    d = TimelineDecl.from_mapping(
        {
            "site_clock": {"id": "c", "kind": "host"},
            "streams": [{"name": "f", "deadband_s": 1}],
            "channels": [
                {"key": "f.a", "max_age_s": 1, "usable_qualities": ["good", "suspect"]},
                {"key": "f.b", "max_age_s": 1},
            ],
        }
    )
    assert d.channels[0].usable_qualities == ("good", "suspect")
    assert d.channels[1].usable_qualities == ("good",)


def test_bad_can_never_be_declared_usable_because_adr_132_says_a_bad_value_is_not():
    with pytest.raises(ValueError) as err:
        ChannelDecl("f.a", usable_qualities=("good", "bad"))
    assert "bad" in str(err.value) and "not usable" in str(err.value)


def test_bad_is_refused_in_configuration_too():
    with pytest.raises(ValueError, match="not usable"):
        TimelineDecl.from_mapping(
            {
                "site_clock": {"id": "c", "kind": "host"},
                "streams": [{"name": "f", "deadband_s": 1}],
                "channels": [{"key": "f.a", "max_age_s": 1, "usable_qualities": ["bad"]}],
            }
        )
