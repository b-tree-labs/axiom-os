# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Exact, composable rollup windows (layer 2 of the history policy).

A window keeps count, sum, min, max, first, last, the population standard
deviation, and the timestamps of the min and max. A mean alone is not a
rollup: it hides the peak.

Tiers compose. ``merge`` combines two adjacent windows with:

* count, min, max, first, last and the timestamps: exact (ties go to the
  earliest timestamp, so the grouping never changes the answer);
* sum: exact up to float addition (bit-exact for whole-number samples);
* mean: sum / count, so it is weighted by count and never an average of means;
* standard deviation: the parallel (Chan et al.) update of the sum of squared
  deviations ``m2``, which does not lose precision to a large offset.

So a 1 h rollup built from 1 min windows equals one built from raw.
Resolution is never invented: a stretch with no samples has no window.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

Sample = tuple[float, float]  # (time in seconds, value)


@dataclass(frozen=True)
class WindowStats:
    start: float  # window start, inclusive
    end: float  # window end, exclusive
    count: int
    sum: float
    min: float
    max: float
    first: float
    last: float
    m2: float  # sum of squared deviations from the mean
    t_min: float
    t_max: float
    t_first: float
    t_last: float

    @property
    def mean(self) -> float:
        return self.sum / self.count

    @property
    def stddev(self) -> float:
        """Population standard deviation (divisor n)."""
        return math.sqrt(max(self.m2, 0.0) / self.count)

    @property
    def range(self) -> float:
        return self.max - self.min

    def merge(self, other: WindowStats) -> WindowStats:
        """Combine with a LATER window. The result spans both."""
        if other.t_first <= self.t_last:
            raise ValueError("windows overlap or are out of order; merge needs a later window")
        n = self.count + other.count
        delta = other.mean - self.mean
        m2 = self.m2 + other.m2 + delta * delta * self.count * other.count / n
        lo, t_lo = (self.min, self.t_min) if self.min <= other.min else (other.min, other.t_min)
        hi, t_hi = (self.max, self.t_max) if self.max >= other.max else (other.max, other.t_max)
        return WindowStats(
            start=self.start, end=max(self.end, other.end), count=n, sum=self.sum + other.sum,
            min=lo, max=hi, first=self.first, last=other.last, m2=m2,
            t_min=t_lo, t_max=t_hi, t_first=self.t_first, t_last=other.t_last,
        )

    @classmethod
    def from_samples(cls, start: float, end: float, samples: Sequence[Sample]) -> WindowStats:
        if not samples:
            raise ValueError("a window needs at least one sample")
        n = 0
        mean = 0.0
        m2 = 0.0
        total = 0.0
        lo = hi = samples[0][1]
        t_lo = t_hi = samples[0][0]
        for t, v in samples:
            n += 1
            total += v
            d = v - mean
            mean += d / n
            m2 += d * (v - mean)
            if v < lo:
                lo, t_lo = v, t
            if v > hi:
                hi, t_hi = v, t
        return cls(start, end, n, total, lo, hi, samples[0][1], samples[-1][1], m2,
                   t_lo, t_hi, samples[0][0], samples[-1][0])


def window_start(t: float, width_s: float) -> float:
    return math.floor(t / width_s) * width_s


def _check_width(width_s: float) -> None:
    if not (isinstance(width_s, (int, float)) and width_s > 0 and math.isfinite(width_s)):
        raise ValueError(f"window width must be a positive number, got {width_s!r}")


def rollup_samples(samples: Iterable[Sample], width_s: float) -> list[WindowStats]:
    """Roll raw samples (in time order) into fixed-width windows."""
    _check_width(width_s)
    out: list[WindowStats] = []
    bucket: list[Sample] = []
    cur: float | None = None
    prev_t = -math.inf
    for t, v in samples:
        if not (math.isfinite(t) and math.isfinite(v)):
            raise ValueError(f"sample ({t!r}, {v!r}) is not finite; refusing to average it in")
        if t < prev_t:
            raise ValueError("samples must be in time order")
        prev_t = t
        s = window_start(t, width_s)
        if cur is not None and s != cur:
            out.append(WindowStats.from_samples(cur, cur + width_s, bucket))
            bucket = []
        cur = s
        bucket.append((t, v))
    if bucket and cur is not None:
        out.append(WindowStats.from_samples(cur, cur + width_s, bucket))
    return out


def rollup_windows(windows: Sequence[WindowStats], width_s: float) -> list[WindowStats]:
    """Roll finer windows into a coarser tier. Each fine window must fit in one coarse window."""
    _check_width(width_s)
    out: list[WindowStats] = []
    cur: WindowStats | None = None
    for w in windows:
        span = w.end - w.start
        ratio = width_s / span
        if ratio < 1 - 1e-9 or abs(ratio - round(ratio)) > 1e-9:
            raise ValueError(f"coarse width {width_s} must be a whole multiple of the fine width {span}")
        s = window_start(w.start, width_s)
        if cur is not None and cur.start == s:
            cur = cur.merge(w)
            continue
        if cur is not None:
            out.append(cur)
        cur = WindowStats(**{**w.__dict__, "start": s, "end": s + width_s})
    if cur is not None:
        out.append(cur)
    return out
