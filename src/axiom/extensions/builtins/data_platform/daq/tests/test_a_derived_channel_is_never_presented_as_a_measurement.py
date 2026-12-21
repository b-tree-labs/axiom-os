# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A derived channel is never presented as a measurement (ADR-266 decision 5)."""

from __future__ import annotations

from axiom.extensions.builtins.data_platform.daq.timeline import Derived, build_frame

from ._timeline_fixtures import chan, decl, rd, st

D = Derived("fast.x", "boxcar", delay_s=0.25, params={"n": 8})


def test_a_derived_sample_says_it_is_derived_and_names_filter_and_source():
    s = st([rd("loop", "x", 1.0, 1.0, derived=D)])
    smp = build_frame(decl({"fast": 1.0, "loop": 1.0}), s, 1.0).samples["loop.x"]
    assert smp.derived == D


def test_a_measured_sample_has_no_derived_marker():
    s = st([rd("fast", "x", 1.0, 1.0)])
    assert build_frame(decl(), s, 1.0).samples["fast.x"].derived is None


def test_the_filter_delay_is_added_to_the_age():
    s = st([rd("loop", "x", 1.0, 1.0, derived=D)])
    smp = build_frame(decl({"fast": 1.0, "loop": 1.0}), s, 1.5).samples["loop.x"]
    assert smp.age_s == 0.5 + 0.25


def test_the_delay_can_push_a_derived_channel_past_its_age_limit():
    d = decl({"loop": 10.0}, [chan("loop.x", 0.6)])
    s = st([rd("loop", "x", 1.0, 1.0, derived=D)], {"loop": [(1.0, 1)]})
    assert not build_frame(d, s, 1.5).samples["loop.x"].usable
    plain = st([rd("loop", "x", 1.0, 1.0)], {"loop": [(1.0, 1)]})
    assert build_frame(d, plain, 1.5).samples["loop.x"].usable
