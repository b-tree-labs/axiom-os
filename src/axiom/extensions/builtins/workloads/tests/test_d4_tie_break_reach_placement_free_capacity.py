# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D4: among targets that fit, the narrowest reach, then local over site over
hosted over peer, then the most free capacity under the cap; a tie is refused."""

from __future__ import annotations

from axiom.extensions.builtins.workloads import Placement, Reach, match

from .a1_support import Bench, envelope, needs, target


def test_d4_the_narrowest_reach_wins_before_placement():
    wide_local = target("wide", reach=Reach.SITE, placement=Placement.LOCAL)
    narrow_peer = target("narrow", reach=Reach.NODE, placement=Placement.PEER)
    assert match(needs(reach=Reach.SITE), [wide_local, narrow_peer]).target.id == "narrow"


def test_d4_local_beats_site_beats_hosted_beats_peer():
    order = [Placement.LOCAL, Placement.SITE, Placement.HOSTED, Placement.PEER]
    targets = [target(p.value, placement=p) for p in order]
    for i in range(len(targets) - 1):
        assert match(needs(), list(reversed(targets[i:]))).target.id == order[i].value


def test_d4_the_most_free_capacity_under_the_cap_breaks_a_remaining_tie():
    a, b = target("a"), target("b")
    assert match(needs(), [a, b], free={"a": 0.25, "b": 0.75}).target.id == "b"
    # Without a measure of free capacity, and with an equal one, the tie stands and is named.
    for free in (None, {"a": 0.5, "b": 0.5}):
        tied = match(needs(), [a, b], free=free)
        assert not tied.ok and tied.code == "no_single_best_target"
        assert "a" in tied.why and "b" in tied.why


def test_d4_admission_prefers_the_target_with_more_room_and_refuses_a_true_tie():
    bench = Bench(target("a"), target("b"))
    first = bench.admit(envelope("k1"))
    assert first.status == "rejected" and first.unmet()[0]["id"] == "no_single_best_target"
    assert "a" in first.unmet()[0]["why"] and "b" in first.unmet()[0]["why"]

    bench = Bench(target("a"), target("b", placement=Placement.SITE))
    assert bench.admit(envelope("k1")).target_id == "a"  # local over site
    bench = Bench(target("a"), target("b"))
    bench.admit(envelope("k1"), targets=[target("a")])  # "a" now hosts 2 of its 4 capped cores
    assert bench.admit(envelope("k2")).target_id == "b"  # more free capacity under its cap
