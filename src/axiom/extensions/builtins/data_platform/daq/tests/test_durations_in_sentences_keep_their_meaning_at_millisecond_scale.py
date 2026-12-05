# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Durations in sentences keep their meaning at millisecond scale."""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import build_frame, format_duration

from ._timeline_fixtures import chan, decl, rd, st


@pytest.mark.parametrize(
    "seconds,text",
    [
        (0.0004, "0.4 ms"),
        (0.0173, "17.3 ms"),
        (0.015, "15 ms"),
        (0.5, "500 ms"),
        (2, "2 s"),
        (2.5, "2.5 s"),
        (75, "75 s"),
        (1234.5, "1234 s"),
        (0, "0 s"),
    ],
)
def test_a_duration_prints_with_three_significant_figures_and_milliseconds_below_a_second(
    seconds, text
):
    assert format_duration(seconds) == text


def test_an_age_just_past_a_millisecond_limit_reads_as_past_it():
    d = decl({"fast": 10.0}, [chan("fast.a", 0.015)])
    s = st([rd("fast", "a", 1.0, 1.0)], {"fast": [(1.0, 1)]})
    why = build_frame(d, s, 1.0173).samples["fast.a"].why
    assert why == "channel fast.a: 17.3 ms old, limit 15 ms"


def test_a_stream_fault_uses_the_same_helper():
    f = build_frame(decl({"fast": 0.0025}), st([], {"fast": [(1.0, 1)]}), 1.0117)
    assert f.faults == ("stream fast: no packet for 11.7 ms, deadband 2.5 ms",)
