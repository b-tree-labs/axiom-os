# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Layer 4: validation with synthetic series that contain known transients.

For each shape (spike, step, ramp, pulse, glitch) the harness runs the policy
through the planner and checks that the transient is still visible after rollup:

* the peak survives within the tier's DECLARED bound, and every raw sample lies inside
  its window's [min, max] envelope;
* the event window around it is retained, and holds the raw samples untouched;

and reports the reconstruction error per class, plus the peak error a mean-only rollup
would have had, which is why a mean-only rollup is not allowed.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

from .events import ChannelMeta
from .planner import plan_with_artifacts
from .policy import HistoryPolicy
from .rollup import Sample, WindowStats

BASELINE = 1.0
NOISE = 0.02

#: shape -> what it models. The anchor time is where the transient is.
SHAPES = {
    "spike": "a few samples of large excursion",
    "step": "a persistent level shift",
    "ramp": "a slow rise and fall",
    "pulse": "a short flat-topped excursion",
    "glitch": "one wild sample",
}


@dataclass(frozen=True)
class Waveform:
    shape: str
    samples: list[Sample]
    anchor_t: float  # where the transient is
    dt: float


def synthesize(shape: str, seed: int = 0, n: int = 7200, dt: float = 1.0) -> Waveform:
    if shape not in SHAPES:
        raise KeyError(f"unknown shape {shape!r}; known: {', '.join(SHAPES)}")
    rng = random.Random(f"{shape}:{seed}")
    t0 = (n // 2) * dt  # anchor, mid-record
    out: list[Sample] = []
    for i in range(n):
        t = i * dt
        v = BASELINE + rng.gauss(0, NOISE)
        if shape == "spike" and t0 <= t < t0 + 3 * dt:
            v += 50.0
        elif shape == "step" and t >= t0:
            v += 6.0
        elif shape == "ramp" and t0 <= t < t0 + 600 * dt:
            x = (t - t0) / (600 * dt)
            v += 19.0 * (1 - abs(2 * x - 1))
        elif shape == "pulse" and t0 <= t < t0 + 20 * dt:
            v += 10.0
        elif shape == "glitch" and t == t0:
            v += 200.0
        out.append((t, v))
    anchor = t0 + (300 * dt if shape == "ramp" else 0.0)
    return Waveform(shape, out, anchor, dt)


@dataclass(frozen=True)
class TierCheck:
    tier: str
    declared_peak_bound: float
    peak_error: float
    envelope_contains_raw: bool
    mean_only_peak_error: float
    reconstruction_rmse: float
    reconstruction_max_abs: float

    @property
    def ok(self) -> bool:
        return self.peak_error <= self.declared_peak_bound + 1e-12 and self.envelope_contains_raw


@dataclass(frozen=True)
class ShapeResult:
    shape: str
    tiers: list[TierCheck]
    event_retained: bool
    full_resolution_exact: bool

    @property
    def ok(self) -> bool:
        return bool(self.tiers) and all(t.ok for t in self.tiers) and self.event_retained and self.full_resolution_exact


@dataclass(frozen=True)
class ValidationReport:
    policy_id: str
    policy_version: int
    results: list[ShapeResult] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.results) and all(r.ok for r in self.results)

    def render_text(self) -> str:
        out = [f"History validation, policy {self.policy_id} v{self.policy_version}: {'PASS' if self.ok else 'FAIL'}"]
        for r in self.results:
            out.append(f"  {r.shape:<7} {'ok' if r.ok else 'FAIL'}  event retained: {r.event_retained}, "
                       f"full-resolution samples exact: {r.full_resolution_exact}")
            for t in r.tiers:
                out.append(f"    tier {t.tier:>3}: peak error {t.peak_error:g} (bound {t.declared_peak_bound:g}), "
                           f"envelope holds raw: {t.envelope_contains_raw}, "
                           f"mean-only would miss the peak by {t.mean_only_peak_error:.3g}, "
                           f"reconstruction rmse {t.reconstruction_rmse:.3g}, max {t.reconstruction_max_abs:.3g}")
        return "\n".join(out)


def _check_tier(name: str, bound: float, samples: list[Sample], windows: list[WindowStats]) -> TierCheck:
    raw_max = max(v for _, v in samples)
    raw_min = min(v for _, v in samples)
    peak_err = max(abs(max(w.max for w in windows) - raw_max), abs(min(w.min for w in windows) - raw_min))
    mean_err = max(abs(raw_max - max(w.mean for w in windows)), abs(raw_min - min(w.mean for w in windows)))
    starts = [w.start for w in windows]
    envelope = True
    se = 0.0
    worst = 0.0
    wi = 0
    for t, v in samples:
        while wi + 1 < len(windows) and starts[wi + 1] <= t:
            wi += 1
        w = windows[wi]
        if not (w.min <= v <= w.max):
            envelope = False
        d = v - w.mean
        se += d * d
        worst = max(worst, abs(d))
    return TierCheck(name, bound, peak_err, envelope, mean_err, math.sqrt(se / len(samples)), worst)


def validate_policy_on_shapes(policy: HistoryPolicy, channel: str = "sensor_a",
                               classes: list[str] | None = None, seed: int = 0) -> ValidationReport:
    results: list[ShapeResult] = []
    for cls in classes or list(SHAPES):
        sig = synthesize(cls, seed=seed)
        meta = ChannelMeta(channel, None, sig.dt)
        plan, built, ev = plan_with_artifacts(sig.samples, meta, policy)
        checks = [_check_tier(t.name, t.error_bound.peak_abs, sig.samples, built[t.name])
                  for t in plan.tiers if t.status == "build" and t.error_bound is not None]
        retained = exact = False
        if ev is not None:
            retained = any(w.start <= sig.anchor_t <= w.end for w in ev.windows)
            expected = [(t, v) for t, v in sig.samples if any(w.start <= t <= w.end for w in ev.windows)]
            exact = ev.select(sig.samples) == expected and bool(expected)
        results.append(ShapeResult(cls, checks, retained, exact))
    return ValidationReport(policy.id, policy.version, results)
