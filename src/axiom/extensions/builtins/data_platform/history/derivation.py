# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Provenance for a derived series: what made it, from what, and how far to trust it.

A rollup is a DERIVED series (source class ``derived``, ADR-265 C1): a fixed
computation on measurements with no model in it. The record keeps the method, the
parameters and their hash, the source windows and a hash of the source, a hash of the
output, and the declared error bound.
"""

from __future__ import annotations

import hashlib
import json
import struct
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from typing import Any

from .rollup import Sample, WindowStats

METHOD = "rollup/1"
DERIVATION = "window-rollup"


@dataclass(frozen=True)
class ErrorBound:
    """What the tier can and cannot say about the raw data under it."""

    #: Error in a window's min or max against the raw: 0, they are stored exactly.
    peak_abs: float
    #: The worst a mean-only reader could be off in any window: the widest window range.
    value_abs: float
    #: A tier cannot place anything finer than its window.
    time_resolution_s: float

    def statement(self) -> str:
        return (f"min/max exact (error {self.peak_abs:g}); any raw value in a window lies within "
                f"[min, max], at most {self.value_abs:g} from its mean; time resolved to {self.time_resolution_s:g} s")


def canonical_hash(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def hash_samples(samples: Sequence[Sample]) -> str:
    h = hashlib.sha256()
    for t, v in samples:
        h.update(struct.pack("<dd", t, v))
    return h.hexdigest()


def hash_windows(windows: Sequence[WindowStats]) -> str:
    h = hashlib.sha256()
    for w in windows:
        h.update(struct.pack("<ddq8d", w.start, w.end, w.count, w.sum, w.min, w.max, w.first, w.last, w.m2,
                             w.t_min, w.t_max))
        h.update(struct.pack("<dd", w.t_first, w.t_last))
    return h.hexdigest()


def source_ranges(windows: Sequence[WindowStats]) -> list[tuple[float, float, int]]:
    """Source windows as (start, end, count), contiguous ones joined."""
    out: list[list[float]] = []
    for w in windows:
        if out and out[-1][1] == w.start:
            out[-1][1] = w.end
            out[-1][2] += w.count
        else:
            out.append([w.start, w.end, w.count])
    return [(a, b, int(n)) for a, b, n in out]


@dataclass(frozen=True)
class DerivationRecord:
    series_id: str
    source_series: str
    parameters: dict[str, Any]
    parameters_hash: str
    source_windows: list[tuple[float, float, int]]
    source_hash: str
    output_hash: str
    error_bound: ErrorBound
    policy_id: str
    policy_version: int
    #: Every detector in play, as {name, version}: makes the derived series reproducible.
    detectors: list[dict[str, str]] = field(default_factory=list)
    source_class: str = "derived"
    derivation: str = DERIVATION
    method: str = METHOD
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["error_bound"]["statement"] = self.error_bound.statement()
        return d


def derive_rollup_record(*, series_id: str, source_series: str, width_s: float, stats: Sequence[str],
                         source_windows: list[tuple[float, float, int]], source_hash: str,
                         output: Sequence[WindowStats], policy_id: str, policy_version: int,
                         detectors: Sequence[dict[str, str]] = ()) -> DerivationRecord:
    params = {"width_s": width_s, "stats": sorted(stats), "stddev": "population", "origin_s": 0.0}
    bound = ErrorBound(0.0, max((w.range for w in output), default=0.0), float(width_s))
    return DerivationRecord(series_id, source_series, params, canonical_hash(params), source_windows,
                            source_hash, hash_windows(output), bound, policy_id, policy_version,
                            detectors=[dict(x) for x in detectors])


def derive_event_record(*, series_id: str, source_series: str, parameters: dict[str, Any],
                        source_windows: list[tuple[float, float, int]], source_hash: str,
                        windows: Sequence[Any], policy_id: str, policy_version: int,
                        detectors: Sequence[dict[str, str]]) -> DerivationRecord:
    """Provenance for the event windows kept at full resolution. They are raw samples, so exact."""
    out = [(w.start, w.end, w.kind, w.confidence, w.detector) for w in windows]
    return DerivationRecord(series_id, source_series, parameters, canonical_hash(parameters), source_windows,
                            source_hash, canonical_hash(out), ErrorBound(0.0, 0.0, 0.0), policy_id,
                            policy_version, detectors=[dict(x) for x in detectors],
                            derivation="event-windows", method="events/1")
