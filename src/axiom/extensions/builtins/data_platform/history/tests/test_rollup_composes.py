# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Tiers compose: a coarse rollup built from fine windows equals one built from raw."""

from __future__ import annotations

import math
import random

import pytest

from axiom.extensions.builtins.data_platform.history.rollup import (
    WindowStats,
    rollup_samples,
    rollup_windows,
)


def _series(n, seed, integer=False):
    rng = random.Random(seed)
    out = []
    t = 0.0
    for _ in range(n):
        t += rng.choice([0.25, 0.5, 1.0, 2.0])
        out.append((t, float(rng.randint(-50, 50)) if integer else rng.gauss(0, 10)))
    return out


def test_a_window_keeps_every_required_statistic():
    w = rollup_samples([(0.0, 1.0), (1.0, 5.0), (2.0, 3.0)], 60)[0]
    assert (w.count, w.min, w.max, w.first, w.last) == (3, 1.0, 5.0, 1.0, 3.0)
    assert (w.t_min, w.t_max) == (0.0, 1.0)
    assert w.sum == 9.0 and w.mean == 3.0
    assert w.stddev == pytest.approx(math.sqrt(8 / 3))


def test_a_mean_alone_would_hide_the_peak_and_the_window_does_not():
    flat = [(float(i), 0.0) for i in range(59)] + [(59.0, 100.0)]
    w = rollup_samples(flat, 60)[0]
    assert w.mean < 2 and w.max == 100.0 and w.t_max == 59.0


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("widths", [(10, 60), (10, 30, 120), (5, 25, 100, 500)])
def test_property_chained_tiers_equal_one_built_from_raw(seed, widths):
    samples = _series(600, seed)
    direct = rollup_samples(samples, widths[-1])
    chained = rollup_samples(samples, widths[0])
    for w in widths[1:]:
        chained = rollup_windows(chained, w)
    assert len(direct) == len(chained)
    for a, b in zip(direct, chained):
        assert (a.start, a.end, a.count) == (b.start, b.end, b.count)
        assert (a.min, a.max, a.first, a.last) == (b.min, b.max, b.first, b.last)
        assert (a.t_min, a.t_max, a.t_first, a.t_last) == (b.t_min, b.t_max, b.t_first, b.t_last)
        assert a.sum == pytest.approx(b.sum, rel=1e-9, abs=1e-9)
        assert a.mean == pytest.approx(b.mean, rel=1e-9, abs=1e-9)
        assert a.stddev == pytest.approx(b.stddev, rel=1e-8, abs=1e-8)


@pytest.mark.parametrize("seed", range(10))
def test_property_with_whole_number_samples_count_min_max_sum_are_bit_exact(seed):
    samples = _series(400, seed, integer=True)
    direct = rollup_samples(samples, 120)
    chained = rollup_windows(rollup_samples(samples, 20), 120)
    for a, b in zip(direct, chained):
        assert (a.count, a.min, a.max, a.sum) == (b.count, b.min, b.max, b.sum)


def test_the_mean_is_weighted_by_count_not_averaged_across_windows():
    samples = [(0.0, 0.0)] + [(float(i), 10.0) for i in range(1, 10)] + [(10.0, 100.0)]
    fine = rollup_samples(samples, 10)
    coarse = rollup_windows(fine, 20)[0]
    assert coarse.mean == pytest.approx(sum(v for _, v in samples) / len(samples))


def test_the_parallel_algorithm_is_stable_where_the_naive_one_is_not():
    big = 1e9
    samples = [(float(i), big + (i % 2)) for i in range(1000)]
    w = rollup_windows(rollup_samples(samples, 100), 1000)[0]
    assert w.stddev == pytest.approx(0.5, rel=1e-6)


def test_ties_resolve_to_the_earliest_timestamp_whatever_the_grouping():
    samples = [(0.0, 7.0), (1.0, 1.0), (2.0, 7.0), (3.0, 1.0)]
    for fine in (1, 2, 4):
        w = rollup_windows(rollup_samples(samples, fine), 4)[0]
        assert (w.t_max, w.t_min) == (0.0, 1.0)


def test_a_coarse_tier_must_be_a_whole_multiple_of_the_fine_one():
    fine = rollup_samples([(float(i), 1.0) for i in range(30)], 10)
    with pytest.raises(ValueError, match="multiple"):
        rollup_windows(fine, 25)


def test_a_non_finite_sample_is_refused_not_averaged_in():
    with pytest.raises(ValueError, match="finite"):
        rollup_samples([(0.0, float("nan"))], 10)


def test_samples_must_arrive_in_time_order():
    with pytest.raises(ValueError, match="order"):
        rollup_samples([(5.0, 1.0), (1.0, 1.0)], 10)


def test_an_empty_stretch_has_no_window_so_nothing_is_invented():
    ws = rollup_samples([(0.0, 1.0), (100.0, 2.0)], 10)
    assert [w.start for w in ws] == [0.0, 100.0]


def test_merge_refuses_overlapping_windows():
    a = rollup_samples([(0.0, 1.0)], 10)[0]
    with pytest.raises(ValueError, match="overlap"):
        a.merge(a)


def test_window_stats_is_frozen():
    w = rollup_samples([(0.0, 1.0)], 10)[0]
    assert isinstance(w, WindowStats)
    with pytest.raises(Exception):
        w.count = 9  # type: ignore[misc]
