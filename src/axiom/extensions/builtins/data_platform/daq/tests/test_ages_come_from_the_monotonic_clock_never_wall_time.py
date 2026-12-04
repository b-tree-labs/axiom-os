# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Ages come from the monotonic clock, never from wall time (ADR-266 decision 5).

A clock step must not be able to make stale data look fresh.
"""

from __future__ import annotations

from axiom.extensions.builtins.data_platform.daq.timeline import build_frame, check_rule

from ._timeline_fixtures import chan, decl, rd, st


def test_moving_wall_clock_fields_by_hours_in_both_directions_changes_no_age_staleness_or_fault():
    # the shift scenarios live in the conformance suite, so every builder is held to them
    check_rule(build_frame, "ages-from-the-monotonic-clock-only")


def test_a_wall_clock_that_stepped_backwards_does_not_make_old_data_fresh():
    s = st([rd("fast", "a", 1.0, 1.0, wall=5e8)])
    f = build_frame(decl({"fast": 1.0}, [chan("fast.a", 1.0)]), s, 100.0)
    assert f.samples["fast.a"].age_s == 99.0 and not f.samples["fast.a"].usable
