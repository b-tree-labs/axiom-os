# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Measuring the lag between two channels that follow one quantity (ADR-266 decision 6).

Two sources that measure the same physical quantity by different paths arrive with
different delays. No clock says how different. The readings themselves do: slide one against
the other and the lag at which they agree best is the difference of their delays.

``LagTracker`` keeps the recent values of a declared pair, each held on a common grid, and
``measure()`` cross-correlates their movement about a running mean over a range of lags. It answers with the lag,
how sharply the agreement peaks there, and whether the lag has moved from the one first
settled on by more than a tolerance.

It refuses to answer where the data cannot say: too little history, a channel that did not
move (a flat series of readings agrees with itself at every lag), or a peak that is not clearly better
than the rest. ``measure()`` then returns None and ``why`` says which. A lag is never
assumed.

This is analysis beside the realtime path, not on it: call it about once a second. Values
are held between samples only for this comparison and never reach a frame.

Standard library only (see the package docstring).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

__all__ = ["Lag", "LagTracker"]


@dataclass(frozen=True)
class Lag:
    """``lag_s`` > 0: the second channel shows a change that long after the first."""

    lag_s: float
    uncertainty_s: float  # half a grid step, plus the width of the peak
    correlation: float  # at the peak, -1 to 1
    samples: int
    drifted: bool  # it has moved from the settled lag by more than the tolerance
    settled_lag_s: float | None


class LagTracker:
    def __init__(
        self,
        *,
        step_s: float,
        window_s: float,
        max_lag_s: float,
        tolerance_s: float,
        min_correlation: float = 0.6,
    ) -> None:
        if step_s <= 0 or window_s <= step_s or max_lag_s < 0 or tolerance_s < 0:
            raise ValueError(
                "step_s and window_s are positive, window_s the larger; lags not negative"
            )
        if max_lag_s * 2 >= window_s:
            raise ValueError("the window must be more than twice the largest lag looked for")
        self.step_s, self.window_s = step_s, window_s
        self.max_lag_s, self.tolerance_s, self.min_correlation = (
            max_lag_s,
            tolerance_s,
            min_correlation,
        )
        size = int(round(window_s / step_s))
        self._a: deque[float] = deque(maxlen=size)
        self._b: deque[float] = deque(maxlen=size)
        self._last_a: float | None = None
        self._last_b: float | None = None
        self._next: float | None = None
        self.settled: float | None = None
        self.why = "no samples yet"

    def observe(self, t_mono: float, a: float | None = None, b: float | None = None) -> None:
        """A value of either channel (or both) as received at ``t_mono``. Each is held until
        its next value, on a grid of ``step_s``."""
        if a is not None and math.isfinite(a):
            self._last_a = float(a)
        if b is not None and math.isfinite(b):
            self._last_b = float(b)
        if self._last_a is None or self._last_b is None:
            return
        if self._next is None:
            self._next = t_mono
        while t_mono >= self._next:
            self._a.append(self._last_a)
            self._b.append(self._last_b)
            self._next += self.step_s

    def measure(self) -> Lag | None:
        n = len(self._a)
        lags = int(round(self.max_lag_s / self.step_s))
        if n < max(8 * lags + 16, 32):
            self.why = "not enough history yet"
            return None
        # Compare each channel with its own running mean, not its level: a slow trend shared
        # by both would agree at every lag. The mean runs over four times the largest lag,
        # so what is left is the movement on the scale a lag can be read from, and noise is
        # not amplified as it would be by differencing.
        span = max(4 * lags, 8)
        da, db = _detrended(list(self._a), span), _detrended(list(self._b), span)
        m = len(da)
        power_a, power_b = sum(x * x for x in da), sum(x * x for x in db)
        if power_a <= 0 or power_b <= 0:
            self.why = "a channel did not change in the window, so no lag can be read from it"
            return None
        scale = math.sqrt(power_a * power_b)
        scores = {}
        for k in range(-lags, lags + 1):
            lo, hi = max(0, -k), min(m, m - k)
            scores[k] = sum(da[i] * db[i + k] for i in range(lo, hi)) / scale
        best = max(scores, key=scores.get)
        peak = scores[best]
        if peak < self.min_correlation:
            self.why = (
                f"the two do not agree well enough at any lag (best {peak:.2f}, "
                f"needs {self.min_correlation:g})"
            )
            return None
        # The peak's width: how many neighbouring lags score nearly as well.
        near = [k for k, s in scores.items() if s >= 0.9 * peak]
        width = (max(near) - min(near)) * self.step_s
        lag_s = best * self.step_s
        if self.settled is None:
            self.settled = lag_s
        self.why = ""
        return Lag(
            lag_s=lag_s,
            uncertainty_s=self.step_s / 2 + width / 2,
            correlation=peak,
            samples=n,
            drifted=abs(lag_s - self.settled) > self.tolerance_s,
            settled_lag_s=self.settled,
        )


def _detrended(values: list[float], span: int) -> list[float]:
    """Each value less the mean of the ``span`` values centred on it (shorter at the ends)."""
    n = len(values)
    prefix = [0.0]
    for v in values:
        prefix.append(prefix[-1] + v)
    half = span // 2
    out = []
    for i in range(n):
        lo, hi = max(0, i - half), min(n, i + half + 1)
        out.append(values[i] - (prefix[hi] - prefix[lo]) / (hi - lo))
    return out
