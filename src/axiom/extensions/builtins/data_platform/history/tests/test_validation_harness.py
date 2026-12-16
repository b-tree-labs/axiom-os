# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Known transients stay visible after rollup, and the harness says how well."""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform.history.validation import (
    SHAPES,
    synthesize,
    validate_policy_on_shapes,
)
from axiom.extensions.builtins.data_platform.history.policy import parse_policy
from axiom.extensions.builtins.data_platform.history.tests.test_policy import GOOD


def test_the_harness_covers_every_required_transient_class():
    assert {"spike", "step", "ramp", "pulse", "glitch"} <= set(SHAPES)


@pytest.mark.parametrize("cls", sorted(SHAPES))
def test_each_transient_is_visible_at_every_tier_and_retained_as_an_event(cls):
    rep = validate_policy_on_shapes(parse_policy(GOOD), classes=[cls])
    r = rep.results[0]
    assert r.shape == cls
    assert r.ok, r
    for t in r.tiers:
        assert t.peak_error <= t.declared_peak_bound + 1e-12
        assert t.envelope_contains_raw
    assert r.event_retained and r.full_resolution_exact


def test_a_mean_only_rollup_would_have_lost_the_spike_and_the_report_shows_it():
    r = validate_policy_on_shapes(parse_policy(GOOD), classes=["spike"]).results[0]
    assert max(t.mean_only_peak_error for t in r.tiers) > 1.0


def test_the_report_gives_reconstruction_error_per_class():
    rep = validate_policy_on_shapes(parse_policy(GOOD))
    assert rep.ok
    assert {r.shape for r in rep.results} == set(SHAPES)
    for r in rep.results:
        assert all(t.reconstruction_rmse >= 0 for t in r.tiers)
    assert "spike" in rep.render_text() and "rmse" in rep.render_text().lower()


def test_the_harness_fails_a_policy_whose_cap_throws_the_event_away():
    d = {**GOOD, "channel": [dict(GOOD["channel"][0])]}
    d["channel"][0]["events"] = {**GOOD["channel"][0]["events"], "cap_fraction": 0.0001}
    rep = validate_policy_on_shapes(parse_policy(d), classes=["ramp"])
    assert not rep.ok


def test_series_are_deterministic():
    assert synthesize("glitch", seed=3).samples == synthesize("glitch", seed=3).samples
