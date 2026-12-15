# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A source clock's offset is measured from arrivals alone, on a one-way path (ADR-266 decision 3).

The cases are seeded. They cover what a real path does: jitter, bursts, loss, reordering,
quantised stamps, a clock that drifts, a clock that steps, a source that goes silent.
"""

from __future__ import annotations

import random

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    OneWayOffset,
    aligned_time,
)

TRUE_OFFSET = 1234.5  # the receiver's monotonic clock reads this much more than the source's


def stream(rng, n, *, rate_hz=10.0, base_delay=0.004, jitter=0.02, offset=TRUE_OFFSET,
           resolution=0.0, start=0.0, drift_ppm=0.0):  # fmt: skip
    """(source_time, arrival) pairs. The delay is the base plus an exponential tail."""
    for i in range(n):
        true = start + i / rate_hz  # the instant, on the source's clock
        stamp = true if not resolution else (true // resolution) * resolution
        delay = base_delay + rng.expovariate(1.0 / jitter) if jitter else base_delay
        yield stamp, true * (1.0 + drift_ppm * 1e-6) + offset + delay


def test_there_is_no_estimate_until_enough_has_arrived_and_it_is_none_not_zero():
    est = OneWayOffset(min_samples=5)
    assert est.estimate() is None
    for k, (stamp, arrival) in enumerate(stream(random.Random(1), 4)):
        est.observe(stamp, arrival)
        assert est.estimate() is None, k
    est.observe(*next(stream(random.Random(2), 1, start=0.4)))
    assert est.estimate() is not None


@pytest.mark.parametrize("seed", range(20))
def test_under_heavy_jitter_the_estimate_is_the_offset_plus_the_smallest_delay(seed):
    rng = random.Random(seed)
    est = OneWayOffset(path_delay_bound_s=0.004)
    for stamp, arrival in stream(rng, 600, jitter=0.05):
        est.observe(stamp, arrival)
    got = est.estimate()
    # Never below the truth (a delay is never negative), and within the bound it reports.
    assert TRUE_OFFSET <= got.offset_s <= TRUE_OFFSET + 0.004 + 0.01
    assert abs(got.offset_s - TRUE_OFFSET) <= got.uncertainty_s + 1e-9
    assert got.steps == 0


@pytest.mark.parametrize("seed", range(10))
def test_loss_reordering_and_bursts_do_not_move_it(seed):
    rng = random.Random(seed)
    pairs = [p for p in stream(rng, 800) if rng.random() > 0.3]  # 30 percent lost
    for i in range(0, len(pairs) - 8, 8):  # each block of eight arrives shuffled, as a burst
        block = pairs[i : i + 8]
        latest = max(a for _, a in block)
        shuffled = [(s, latest + j * 1e-4) for j, (s, _) in enumerate(rng.sample(block, 8))]
        pairs[i : i + 8] = shuffled
    est = OneWayOffset(path_delay_bound_s=0.004, step_s=5.0)
    for stamp, arrival in pairs:
        est.observe(stamp, arrival)
    got = est.estimate()
    assert got.steps == 0
    assert TRUE_OFFSET <= got.offset_s <= TRUE_OFFSET + 0.1


def test_stamps_to_a_tenth_of_a_second_widen_the_uncertainty_by_half_a_tenth():
    est = OneWayOffset(resolution_s=0.1, path_delay_bound_s=0.004)
    for stamp, arrival in stream(random.Random(3), 600, resolution=0.1, rate_hz=7.0):
        est.observe(stamp, arrival)
    got = est.estimate()
    assert got.uncertainty_s >= 0.05 + 0.004
    # A stamp is at or before the instant, so the estimate is at most a resolution high.
    assert TRUE_OFFSET <= got.offset_s <= TRUE_OFFSET + 0.004 + 0.1 + 0.01


@pytest.mark.parametrize("ppm", [-200.0, 50.0, 200.0])
def test_a_drifting_clock_is_followed_as_the_window_slides(ppm):
    est = OneWayOffset(window_s=30.0, path_delay_bound_s=0.004)
    for stamp, arrival in stream(random.Random(4), 6000, drift_ppm=ppm):  # ten minutes
        est.observe(stamp, arrival)
    true_now = TRUE_OFFSET + 600.0 * ppm * 1e-6
    got = est.estimate()
    # Within what the clock drifts in one window, plus the path.
    assert abs(got.offset_s - true_now) <= 30.0 * abs(ppm) * 1e-6 + 0.004 + 0.01
    assert got.steps == 0  # a drift is not a step


@pytest.mark.parametrize("by", [-3600.0, -2.0, 2.0, 86400.0])
def test_a_step_of_the_source_clock_restarts_the_estimate_and_is_reported(by):
    rng = random.Random(5)
    est = OneWayOffset(path_delay_bound_s=0.004, step_s=1.0, step_samples=10)
    for stamp, arrival in stream(rng, 300):
        est.observe(stamp, arrival)
    before = est.estimate().offset_s
    reported = []
    # The source's clock now reads `by` more: its stamps jump, the instants do not.
    for stamp, arrival in stream(rng, 300, start=30.0, offset=TRUE_OFFSET):
        step = est.observe(stamp + by, arrival)
        if step:
            reported.append(step)
    assert len(reported) == 1 and est.steps == 1
    assert reported[0]["direction"] == ("forward" if by < 0 else "back")
    after = est.estimate()
    assert after.offset_s == pytest.approx(before - by, abs=0.05)
    assert after.since_mono >= reported[0]["at_mono"]  # nothing from before the step is kept


def test_a_few_very_late_readings_are_not_taken_for_a_step():
    rng = random.Random(6)
    est = OneWayOffset(step_s=1.0, step_samples=10)
    for i, (stamp, arrival) in enumerate(stream(rng, 600)):
        est.observe(stamp, arrival + (5.0 if 200 <= i < 205 else 0.0))  # five held up 5 s
    assert est.steps == 0
    assert est.estimate().offset_s == pytest.approx(TRUE_OFFSET, abs=0.02)


def test_a_source_that_goes_silent_stops_having_an_estimate():
    est = OneWayOffset(window_s=30.0)
    last = 0.0
    for stamp, arrival in stream(random.Random(7), 300):
        est.observe(stamp, arrival)
        last = arrival
    assert est.estimate(last + 10.0) is not None
    assert est.estimate(last + 31.0) is None  # nothing in the window: absent, not stale-but-shown


def test_a_step_of_the_receivers_wall_clock_cannot_move_it():
    """Arrival is on the monotonic clock, so there is no wall time here to step."""
    est = OneWayOffset()
    for stamp, arrival in stream(random.Random(8), 200):
        assert est.observe(stamp, arrival) is None
    assert est.steps == 0


def test_an_aligned_time_is_never_after_the_arrival_and_says_its_basis():
    est = OneWayOffset(resolution_s=0.1, path_delay_bound_s=0.004)
    pairs = list(stream(random.Random(9), 300, resolution=0.1))
    for stamp, arrival in pairs:
        est.observe(stamp, arrival)
    estimate = est.estimate()
    for stamp, arrival in pairs[-50:]:
        at = aligned_time(stamp, arrival, estimate)
        assert at.basis == "source clock" and at.t_mono <= arrival
        true = stamp + TRUE_OFFSET  # the stamp is the instant rounded down
        assert -0.11 <= at.t_mono - true <= estimate.uncertainty_s + 0.11
    nothing = aligned_time(None, 50.0, estimate)
    assert (nothing.t_mono, nothing.uncertainty_s, nothing.basis) == (50.0, None, "arrival")
    assert aligned_time(1.0, 50.0, None).basis == "arrival"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"resolution_s": -1.0},
        {"window_s": 0.0},
        {"step_s": 0.05, "resolution_s": 0.1},
        {"min_samples": 0},
        {"max_samples": 2, "min_samples": 5},
    ],
)
def test_a_setting_that_cannot_work_is_refused(kwargs):
    with pytest.raises(ValueError):
        OneWayOffset(**kwargs)


def test_the_window_is_bounded_in_memory():
    est = OneWayOffset(window_s=1e9, max_samples=500)
    for stamp, arrival in stream(random.Random(10), 5000, rate_hz=1000.0):
        est.observe(stamp, arrival)
    assert est.estimate().samples == 500


@pytest.mark.parametrize("seed", range(30))
def test_chaos_whatever_arrives_the_estimate_is_absent_or_within_its_own_uncertainty(seed):
    """Random rates, delays, loss, resolution and drift, with steps thrown in."""
    rng = random.Random(seed)
    resolution = rng.choice([0.0, 0.001, 0.1])
    bound = rng.choice([0.001, 0.01])
    est = OneWayOffset(resolution_s=resolution, path_delay_bound_s=bound,
                       window_s=rng.choice([10.0, 60.0]), step_s=2.0)  # fmt: skip
    offset, t = TRUE_OFFSET, 0.0
    for _ in range(rng.randint(3, 8)):
        if rng.random() < 0.4:
            offset += rng.choice([-1.0, 1.0]) * rng.uniform(5.0, 5000.0)  # the source clock steps
        n = rng.randint(50, 800)
        rate = rng.choice([1.0, 10.0, 50.0])
        for stamp, arrival in stream(rng, n, rate_hz=rate, base_delay=bound,
                                     jitter=rng.choice([0.0, 0.005, 0.2]), offset=offset,
                                     resolution=resolution, start=t):  # fmt: skip
            if rng.random() < 0.1:
                continue
            est.observe(stamp, arrival)
        t += n / rate
        got = est.estimate()
        if got is not None and got.samples >= 30:
            # the truth is offset + bound; the estimate may sit up to a resolution above it
            assert got.offset_s >= offset + bound - 1e-6
            assert got.offset_s - (offset + bound) <= got.uncertainty_s + resolution + 0.25
