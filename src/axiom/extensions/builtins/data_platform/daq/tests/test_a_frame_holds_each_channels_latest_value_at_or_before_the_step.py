# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A frame holds each channel's latest value at or before the step, with its age (ADR-266 decision 5)."""

from __future__ import annotations

from axiom.extensions.builtins.data_platform.daq.timeline import build_frame

from ._timeline_fixtures import decl, rd, st


def test_a_frame_holds_the_latest_value_received_at_or_before_the_step():
    d = decl({"fast": 10.0})
    s = st([rd("fast", "a", 1.0, 1.0), rd("fast", "a", 2.0, 2.0), rd("fast", "a", 3.0, 3.0)])
    f = build_frame(d, s, 2.5)
    assert f.samples["fast.a"].value == 2.0
    assert f.samples["fast.a"].age_s == 0.5


def test_a_reading_received_after_the_step_is_not_in_that_frame():
    d = decl({"fast": 10.0})
    s = st([rd("fast", "a", 1.0, 1.0), rd("fast", "b", 9.0, 5.0)])
    f = build_frame(d, s, 2.0)
    assert "fast.b" not in f.samples
    assert f.samples["fast.a"].value == 1.0


def test_a_reading_received_exactly_at_the_step_is_in_the_frame_with_age_zero():
    s = st([rd("fast", "a", 1.0, 2.0)])
    assert build_frame(decl(), s, 2.0).samples["fast.a"].age_s == 0.0


def test_a_sample_carries_value_unit_quality_and_its_time():
    r = rd("fast", "a", 7.5, 1.0, unit="K", quality="suspect")
    f = build_frame(decl(), st([r]), 1.5)
    smp = f.samples["fast.a"]
    assert (smp.value, smp.unit, smp.quality) == (7.5, "K", "suspect")
    assert smp.time == r.time and smp.derived is None


def test_a_string_value_is_carried_as_it_is():
    f = build_frame(decl(), st([rd("fast", "mode", "run", 1.0)]), 1.0)
    assert f.samples["fast.mode"].value == "run"


def test_the_frame_records_its_own_step_time():
    assert build_frame(decl(), st(), 4.25).t_mono == 4.25
