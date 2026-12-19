# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A held pull request's note names an approval its own author can give.

On 2026-12-17 three of the owner's own pull requests sat green and held for a protected path.
Each note said a person "approves the pull request on GitHub", which GitHub never lets an
author do. The lander already accepts the owner's recorded approval (``rivet_approval``: a
comment starting ``Approved:`` or ``/rivet approve``, or the ``approved-by-owner`` label, from
anyone on the approver roster, the author included). The note must say so.

- OA-1: a protected-path hold names the recorded approval, not a GitHub review.
- OA-2: a hold with a requested reviewer still names that reviewer, and also the recorded approval.
"""

from __future__ import annotations

from axiom.extensions.builtins.release.lander import verdict as V

from .test_lander_held_notes import _report, _view


def _steps(number, reasons):
    found = V.verdict_for(_report(needs_human=[_view(number, reasons)]), number)
    assert found is not None and found.state == "person"
    return " ".join(found.next_steps)


def test_oa1_a_protected_path_hold_names_the_recorded_approval():
    for category in ("security", "dependency", "behavior"):
        steps = _steps(21, [category])
        assert "Approved:" in steps, category
        assert "approved-by-owner" in steps, category
        assert "on GitHub" not in steps, category


def test_oa2_a_requested_reviewer_is_named_with_the_recorded_approval():
    steps = _steps(22, ["security", "waiting on ada"])
    assert "ada" in steps
    assert "Approved:" in steps
