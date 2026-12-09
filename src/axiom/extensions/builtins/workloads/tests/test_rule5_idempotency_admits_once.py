# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-276 rule 5: ``(origin, idempotency_key)`` admits once; ADR-297 D6a: delivery is
at-least-once and effect once."""

from __future__ import annotations

from datetime import timedelta

from axiom.extensions.builtins.workloads import IDEMPOTENCY_WINDOW

from .a1_support import BUILD_INPUTS, Bench, deny, envelope


def test_rule5_a_repeat_with_the_same_body_returns_the_existing_workload():
    bench = Bench()
    first = bench.admit(envelope())
    again = bench.admit(envelope())
    assert again.repeated and again.workload == bench.store.get(first.workload.id).workload
    assert again.receipt == first.receipt and again.status == "working"
    assert len(bench.store.list()) == 1 and len(bench.runs.list()) == 1


def test_rule5_a_repeat_with_a_different_body_is_refused_and_changes_nothing():
    bench = Bench()
    first = bench.admit(envelope())
    other = bench.admit(envelope(inputs={**BUILD_INPUTS, "job": "lint"}))
    assert other.status == "rejected" and other.workload is None and not other.repeated
    unmet = other.unmet()[0]
    assert unmet["id"] == "idempotency_key_reused" and first.workload.id in unmet["why"] and unmet["fix"]
    assert len(bench.store.list()) == 1 and len(bench.runs.list()) == 1


def test_rule5_the_key_is_scoped_to_its_origin():
    bench = Bench()
    a = bench.admit(envelope(origin="nodea"))
    b = bench.admit(envelope(origin="nodeb", offered_by="@rivet:peer-org#nodeb"))
    assert a.workload.id != b.workload.id and not b.repeated


def test_rule5_a_refused_offer_repeated_is_still_the_same_refusal():
    bench = Bench(guard=deny)
    first = bench.admit(envelope())
    again = bench.admit(envelope())
    assert again.repeated and again.status == "rejected" and again.workload.id == first.workload.id


def test_rule5_the_key_holds_for_at_least_a_day():
    assert IDEMPOTENCY_WINDOW >= timedelta(hours=24)
    bench = Bench()
    first = bench.admit(envelope())
    bench.later(23 * 3600 + 3599)
    assert bench.admit(envelope()).workload.id == first.workload.id
