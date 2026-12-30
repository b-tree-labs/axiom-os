# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The reference builder passes the conformance suite any other builder must pass.

The suite lives in the package (``timeline.conformance``), not in the tests, so an
implementation written elsewhere can import it and run the same rules.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    build_frame,
    check_frame_builder,
    check_rule,
    conformance_params,
    rule_names,
)

EXPECTED = {
    "latest-value-at-or-before-the-step",
    "ages-from-the-monotonic-clock-only",
    "nothing-is-invented",
    "sequence-gaps-are-counted",
    "held-versus-refreshed-channels",
    "derived-delay-is-in-the-age",
    "usable-qualities",
    "a-short-history-says-so",
    "unknown-is-not-zero",
    "a-restart-is-an-epoch",
    "deterministic-with-equal-serialisation",
    "replay-equals-live",
    "order-independence-inside-the-caps",
}


def test_the_suite_names_the_behaviours_that_define_a_correct_builder():
    assert set(rule_names()) == EXPECTED


@pytest.mark.parametrize(*conformance_params())
def test_the_reference_builder_follows_the_rule(rule):
    check_rule(build_frame, rule)


def test_the_whole_suite_passes_for_the_reference_builder():
    check_frame_builder(build_frame)


def test_an_unknown_rule_is_refused_with_the_list():
    with pytest.raises(ValueError, match="latest-value-at-or-before-the-step"):
        check_rule(build_frame, "no-such-rule")
