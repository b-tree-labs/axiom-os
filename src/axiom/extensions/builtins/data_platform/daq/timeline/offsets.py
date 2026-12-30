# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Measuring a source clock's offset from arrivals alone (ADR-266 decision 3).

A source stamps each reading on its own clock. The receiver wants that time on
its own clock. Where the receiver may talk back, an exchange measures the
offset. Where the path is one way (a conduit into a control zone, ADR-270), the
receiver has only this: each reading's source time and the moment it arrived.

``arrival - source_time`` is the offset plus the time the reading spent on the
way. The delay is never negative, so over a window the smallest difference is
the reading that was delayed least, and it is the best estimate there is:

    offset  ~=  min over the window of (arrival - source_time)

That estimate is too large by the smallest delay on the path, which a one-way
receiver cannot measure. So it is reported with an uncertainty that has three
parts: half the resolution of the source's stamps, the path's declared smallest
delay bound, and how much the window's own minimum moves.

What is handled, and how:

* **Jitter and bursts.** A late reading has a large difference and does not
  move a minimum.
* **Drift.** The window slides, so an old minimum expires and the estimate
  follows a clock that runs fast or slow.
* **A step of the source clock** (set by hand, or by a time service). A step
  back shows at once as a difference well below the estimate; a step forward
  shows as every difference staying well above it. Either restarts the window,
  and is reported, so that times before and after are never mixed.
* **No information.** Until ``min_samples`` readings have arrived, and again
  after a step or a silence longer than the window, there is no estimate:
  ``estimate()`` is None, never zero. The caller then uses the arrival time
  and says so.

Arrival is taken on the receiver's monotonic clock, so a step of the
receiver's wall clock cannot move the estimate. The caller keeps the one
monotonic-to-wall reference it wants to present times on.

Standard library only (see the package docstring).
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

__all__ = ["AlignedTime", "OffsetEstimate", "OneWayOffset", "aligned_time"]


@dataclass(frozen=True)
class OffsetEstimate:
    """``source_time + offset_s`` is that instant on the receiver's monotonic clock."""

    offset_s: float
    uncertainty_s: float
    samples: int  # readings in the window
    since_mono: float  # the receiver's time the present window began
    steps: int  # how many times the source clock has been seen to step


@dataclass(frozen=True)
class AlignedTime:
    """When a reading was taken, on the receiver's monotonic clock, and how well that is known.

    ``basis`` is ``"source clock"`` (the source's stamp, moved by a measured offset) or
    ``"arrival"`` (no usable stamp or no estimate yet: the reading is only known to have
    been taken before it arrived, so ``uncertainty_s`` is None).
    """

    t_mono: float
    uncertainty_s: float | None
    basis: str


def _finite(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


class OneWayOffset:
    """The offset of one source clock from the receiver's, from arrivals alone.

    ``resolution_s`` is the resolution of the source's stamps. ``path_delay_bound_s`` is
    the site's declared bound on the smallest delay of the path, which this cannot
    measure. ``window_s`` is how long a minimum is trusted, and sets how fast drift is
    followed. ``step_s`` is how far a difference must lie from the estimate, for
    ``step_samples`` readings in a row when above it, to be taken as a step of the
    source clock.
    """

    def __init__(
        self,
        *,
        resolution_s: float = 0.0,
        path_delay_bound_s: float = 0.0,
        window_s: float = 60.0,
        min_samples: int = 5,
        step_s: float = 1.0,
        step_samples: int = 10,
        max_samples: int = 4096,
    ) -> None:
        self.resolution_s = _finite("resolution_s", resolution_s)
        self.path_delay_bound_s = _finite("path_delay_bound_s", path_delay_bound_s)
        self.window_s = _finite("window_s", window_s)
        self.step_s = _finite("step_s", step_s)
        if min(self.resolution_s, self.path_delay_bound_s) < 0 or self.window_s <= 0:
            raise ValueError("resolution and delay bound cannot be negative; window_s is positive")
        if self.step_s <= self.resolution_s:
            raise ValueError("step_s must be larger than the stamps' resolution")
        if min_samples < 1 or step_samples < 1 or max_samples < min_samples:
            raise ValueError("min_samples and step_samples are at least 1, max_samples no smaller")
        self.min_samples, self.step_samples, self.max_samples = (
            min_samples,
            step_samples,
            max_samples,
        )
        self._window: deque[tuple[float, float]] = deque()  # (arrival, arrival - source time)
        self._above = 0
        self._since: float | None = None
        self.steps = 0
        self.last_step: dict | None = None

    def observe(self, source_time: float, arrival_mono: float) -> dict | None:
        """Take one reading's stamp and arrival. Returns a description of a step of the
        source clock when this reading shows one, else None."""
        source_time = _finite("source_time", source_time)
        arrival_mono = _finite("arrival_mono", arrival_mono)
        difference = arrival_mono - source_time
        stepped = None
        current = self._minimum()
        if current is not None:
            if difference < current - self.step_s:
                stepped = self._restart(arrival_mono, current, difference, "back")
            elif difference > current + self.step_s:
                self._above += 1
                if self._above >= self.step_samples:
                    stepped = self._restart(arrival_mono, current, difference, "forward")
                else:
                    return None  # a late reading, or the start of a step: not evidence yet
            else:
                self._above = 0
        if self._since is None:
            self._since = arrival_mono
        self._window.append((arrival_mono, difference))
        while len(self._window) > self.max_samples:
            self._window.popleft()
        self._expire(arrival_mono)
        return stepped

    def _restart(self, at: float, was: float, now: float, direction: str) -> dict:
        self.steps += 1
        self._window.clear()
        self._above = 0
        self._since = at
        self.last_step = {
            "at_mono": at,
            "direction": direction,
            "was_offset_s": was,
            "now_offset_s": now,
            "by_s": now - was,
        }
        return self.last_step

    def _expire(self, now: float) -> None:
        while self._window and now - self._window[0][0] > self.window_s:
            self._window.popleft()
        if not self._window:
            self._since = None

    def _minimum(self) -> float | None:
        return min(d for _, d in self._window) if self._window else None

    def estimate(self, now_mono: float | None = None) -> OffsetEstimate | None:
        """The offset now, or None when there is not enough to say.

        With ``now_mono`` given, readings older than the window are dropped first, so a
        source that has gone silent stops having an estimate."""
        if now_mono is not None:
            self._expire(_finite("now_mono", now_mono))
        if len(self._window) < self.min_samples or self._since is None:
            return None
        differences = sorted(d for _, d in self._window)
        low = differences[0]
        # How firmly the minimum is held: the gap to the next-smallest tenth of the window.
        spread = differences[min(len(differences) - 1, max(1, len(differences) // 10))] - low
        return OffsetEstimate(
            offset_s=low,
            uncertainty_s=self.resolution_s / 2 + self.path_delay_bound_s + spread,
            samples=len(self._window),
            since_mono=self._since,
            steps=self.steps,
        )


def aligned_time(
    source_time: float | None, arrival_mono: float, estimate: OffsetEstimate | None
) -> AlignedTime:
    """When a reading was taken, on the receiver's monotonic clock.

    With a stamp and an estimate it is the stamp moved by the offset, never later than
    the arrival. Without either it is the arrival, with no uncertainty claimed."""
    if source_time is None or estimate is None:
        return AlignedTime(arrival_mono, None, "arrival")
    return AlignedTime(
        min(source_time + estimate.offset_s, arrival_mono), estimate.uncertainty_s, "source clock"
    )
