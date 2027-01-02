# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The lag between two channels that follow one quantity is measured from the readings (ADR-266 decision 6)."""

from __future__ import annotations

import math
import random

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import LagTracker

STEP = 0.1


def quantity(t: float) -> float:
    """Something that wanders: two slow swings and a faster one."""
    return (
        100.0 + 5.0 * math.sin(0.31 * t) + 2.0 * math.sin(1.7 * t + 1.0) + 0.8 * math.sin(4.9 * t)
    )


def run(tracker, lag_s, *, seconds=60.0, noise=0.0, seed=0, hold_b_every=1, gain_b=1.0):
    rng = random.Random(seed)
    n = int(seconds / STEP)
    for i in range(n):
        t = i * STEP
        a = quantity(t) + rng.gauss(0.0, noise)
        b = (
            gain_b * (quantity(t - lag_s) + rng.gauss(0.0, noise))
            if i % hold_b_every == 0
            else None
        )
        tracker.observe(t, a=a, b=b)


def tracker(**kw):
    return LagTracker(step_s=STEP, window_s=40.0, max_lag_s=3.0, tolerance_s=0.3, **kw)


@pytest.mark.parametrize("lag_s", [0.0, 0.3, 1.0, 2.5, -1.2])
def test_the_lag_is_read_from_the_readings(lag_s):
    t = tracker()
    run(t, lag_s)
    got = t.measure()
    assert got is not None, t.why
    assert got.lag_s == pytest.approx(lag_s, abs=got.uncertainty_s + 1e-9)
    assert got.correlation > 0.85 and not got.drifted


@pytest.mark.parametrize("seed", range(10))
def test_noise_and_a_different_scale_do_not_move_it(seed):
    t = tracker()
    run(t, 0.8, noise=0.3, seed=seed, gain_b=0.001)  # the second is in other units
    got = t.measure()
    assert got is not None, t.why
    assert got.lag_s == pytest.approx(0.8, abs=0.25)


def test_a_channel_that_reports_less_often_is_held_between_reports():
    t = tracker()
    run(t, 1.0, hold_b_every=5)  # the second reports at 2 Hz against 10 Hz
    got = t.measure()
    assert got is not None, t.why
    assert got.lag_s == pytest.approx(1.0, abs=0.5)


def test_with_too_little_history_or_a_flat_series_there_is_no_answer_and_it_says_why():
    t = tracker()
    assert t.measure() is None and t.why == "no samples yet" or "history" in t.why
    run(t, 0.5, seconds=3.0)
    assert t.measure() is None and "history" in t.why
    flat = tracker()
    for i in range(600):
        flat.observe(i * STEP, a=5.0, b=quantity(i * STEP))
    assert flat.measure() is None and "did not change" in flat.why


def test_two_unrelated_channels_give_no_lag():
    t = tracker()
    rng = random.Random(1)
    for i in range(600):
        t.observe(i * STEP, a=rng.gauss(0, 1), b=rng.gauss(0, 1))
    assert t.measure() is None and "do not agree" in t.why


def test_a_lag_that_moves_is_reported_as_drifted_against_the_one_first_settled():
    t = tracker()
    run(t, 0.5)
    first = t.measure()
    assert not first.drifted and first.settled_lag_s == pytest.approx(0.5, abs=0.1)
    for i in range(600, 1200):  # the second source's path gets 1.5 s slower
        time = i * STEP
        t.observe(time, a=quantity(time), b=quantity(time - 2.0))
    later = t.measure()
    assert later.lag_s == pytest.approx(2.0, abs=0.2)
    assert later.drifted and later.settled_lag_s == first.settled_lag_s


@pytest.mark.parametrize(
    "kw",
    [
        {"step_s": 0.0, "window_s": 10.0, "max_lag_s": 1.0, "tolerance_s": 0.1},
        {"step_s": 0.1, "window_s": 2.0, "max_lag_s": 1.0, "tolerance_s": 0.1},
    ],
)
def test_a_window_too_short_for_the_lag_looked_for_is_refused(kw):
    with pytest.raises(ValueError):
        LagTracker(**kw)


def test_measuring_is_cheap_enough_to_do_once_a_second():
    import time

    t = tracker()
    run(t, 1.0)
    started = time.perf_counter()
    t.measure()
    assert time.perf_counter() - started < 0.25
