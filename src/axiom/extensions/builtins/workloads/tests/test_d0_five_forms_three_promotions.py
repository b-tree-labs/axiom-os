# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D0: five forms, told apart by three questions; three promotions and no others."""

from __future__ import annotations

import itertools

import pytest

from axiom.extensions.builtins.workloads import (
    PROMOTIONS,
    Form,
    FormError,
    PromotionRefused,
    classify,
    heavier_than_needed,
    promote,
)


def test_d0_there_are_exactly_five_forms():
    assert [f.value for f in Form] == ["event", "message", "call", "run", "workload"]


@pytest.mark.parametrize(
    ("owed", "accept", "outlives", "addressed", "form"),
    [
        (False, False, False, False, Form.EVENT),
        (False, False, False, True, Form.MESSAGE),
        (True, False, False, True, Form.CALL),
        (True, False, True, True, Form.RUN),
        (False, False, True, True, Form.RUN),
        (True, True, False, True, Form.WORKLOAD),
        (True, True, True, True, Form.WORKLOAD),
    ],
)
def test_d0_the_three_questions_pick_the_form(owed, accept, outlives, addressed, form):
    got = classify(
        result_owed=owed, must_accept=accept, outlives_exchange=outlives, addressed=addressed
    )
    assert got is form


def test_d0_only_acceptance_by_another_party_makes_a_workload():
    """Negative control: large, slow or important work the caller may do itself is never a workload."""
    for owed, outlives in itertools.product((True, False), repeat=2):
        got = classify(result_owed=owed, must_accept=False, outlives_exchange=outlives)
        assert got is not Form.WORKLOAD


def test_d0_an_exchange_that_fits_no_form_is_refused_not_guessed():
    # Another party cannot be asked to take responsibility for nothing.
    with pytest.raises(FormError):
        classify(result_owed=False, must_accept=True, outlives_exchange=False)
    # An event has no addressee, so nobody can owe its sender anything.
    with pytest.raises(FormError):
        classify(result_owed=True, must_accept=False, outlives_exchange=False, addressed=False)
    with pytest.raises(FormError):
        classify(result_owed=True, must_accept=True, outlives_exchange=True, addressed=False)


def test_d0_exactly_three_promotions_are_allowed():
    assert {(p.source, p.target) for p in PROMOTIONS} == {
        (Form.MESSAGE, Form.WORKLOAD),
        (Form.CALL, Form.RUN),
        (Form.RUN, Form.WORKLOAD),
    }
    for p in PROMOTIONS:
        assert promote(p.source, p.target) is p
        assert p.when  # each says when it applies, in plain words


def test_d0_every_other_transition_is_refused():
    allowed = {(p.source, p.target) for p in PROMOTIONS}
    refused = 0
    for source, target in itertools.product(Form, repeat=2):
        if (source, target) in allowed:
            continue
        with pytest.raises(PromotionRefused):
            promote(source, target)
        refused += 1
    assert refused == 25 - 3


def test_d0_a_workload_where_a_call_or_an_event_would_do_is_detectable():
    """What the conformance suite uses to fail a test that over-uses a workload (D8)."""
    assert heavier_than_needed(Form.WORKLOAD, Form.CALL)
    assert heavier_than_needed(Form.WORKLOAD, Form.EVENT)
    assert heavier_than_needed(Form.RUN, Form.CALL)
    assert not heavier_than_needed(Form.CALL, Form.CALL)
    assert not heavier_than_needed(Form.CALL, Form.WORKLOAD)
