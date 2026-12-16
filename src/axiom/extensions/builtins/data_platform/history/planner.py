# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The retention planner: given raw samples, a policy and detected events, say what happens.

It is a plan and nothing more. It never writes: ``RetentionPlan.writes`` is empty by
construction, and the only verb that uses it (``axi data history-plan``) is a read.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from statistics import median
from typing import Any

from .derivation import (
    DerivationRecord,
    ErrorBound,
    derive_event_record,
    derive_rollup_record,
    hash_samples,
    hash_windows,
    source_ranges,
)
from .events import (
    ChannelMeta,
    DetectorFailure,
    DetectorRegistry,
    EventResult,
    build_event_windows,
    default_registry,
)
from .policy import ChannelPolicy, HistoryPolicy
from .rollup import Sample, WindowStats, rollup_samples, rollup_windows


@dataclass(frozen=True)
class ArchivePlan:
    codec: str
    lossless: bool
    samples: int
    first_t: float | None
    last_t: float | None
    retention_days: int


@dataclass(frozen=True)
class TierPlan:
    name: str
    width_s: float
    status: str  # "build" or "skipped"
    reason: str
    windows: int
    source: str
    retention_days: int
    error_bound: ErrorBound | None
    derivation: DerivationRecord | None


@dataclass(frozen=True)
class FullResWindow:
    start: float
    end: float
    kind: str
    confidence: float
    samples: int


@dataclass(frozen=True)
class RetentionPlan:
    channel: str
    policy_id: str
    policy_version: int
    policy_fingerprint: str
    native_interval_s: float | None
    archive: ArchivePlan
    tiers: list[TierPlan]
    full_resolution: list[FullResWindow]
    events_retention_days: int | None
    events_detected: int
    events_dropped_by_cap: int
    capped: bool
    detectors: list[dict[str, str]] = field(default_factory=list)
    detector_failures: list[dict[str, str]] = field(default_factory=list)
    event_derivation: DerivationRecord | None = None
    notes: list[str] = field(default_factory=list)
    #: A plan writes nothing. Kept as an explicit, always-empty field so a caller can assert it.
    writes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        for t, src in zip(d["tiers"], self.tiers):
            if src.error_bound is not None:
                t["error_bound"]["statement"] = src.error_bound.statement()
            if src.derivation is not None:
                t["derivation"] = src.derivation.to_dict()
        if self.event_derivation is not None:
            d["event_derivation"] = self.event_derivation.to_dict()
        return d

    def render_text(self) -> str:
        a = self.archive
        out = [f"History plan for {self.channel}  (policy {self.policy_id} v{self.policy_version}, dry run, writes nothing)", ""]
        keep = "kept forever" if a.retention_days == 0 else f"kept {a.retention_days} d"
        out.append(f"Layer 1  archive: {a.samples} raw samples, {a.codec}, lossless, never thinned, {keep}")
        if self.native_interval_s:
            out.append(f"         recorded every {self.native_interval_s:g} s; nothing finer is invented")
        out.append("Layer 2  rollups (derived series; min, max, mean, first, last, count, stddev, t_min, t_max):")
        for t in self.tiers:
            if t.status == "skipped":
                out.append(f"  {t.name:>4}  skipped: {t.reason}")
            else:
                keep = "forever" if t.retention_days == 0 else f"{t.retention_days} d"
                out.append(f"  {t.name:>4}  {t.windows} windows from {t.source}, kept {keep}")
                if t.error_bound is not None:
                    out.append(f"        error bound: {t.error_bound.statement()}")
        out.append(f"Layer 3  event windows at full resolution: {len(self.full_resolution)} kept"
                   f" ({self.events_detected} detected, {self.events_dropped_by_cap} dropped by the cap)")
        for w in self.full_resolution:
            out.append(f"  [{w.start:g}, {w.end:g}] {w.kind} confidence {w.confidence:.2f}, {w.samples} samples")
        if self.detectors:
            out.append("detectors: " + ", ".join(f"{x['name']} {x['version']}" for x in self.detectors))
        for f in self.detector_failures:
            out.append(f"DETECTOR FAILED: {f['detector']}: {f['reason']} -- the whole span stays at full resolution")
        for n in self.notes:
            out.append(f"note: {n}")
        return "\n".join(out)


def infer_native_interval(samples: Sequence[Sample]) -> float | None:
    if len(samples) < 3:
        return None
    gaps = [b[0] - a[0] for a, b in zip(samples, samples[1:]) if b[0] > a[0]]
    return float(median(gaps)) if gaps else None


def plan_retention(samples: Sequence[Sample], meta: ChannelMeta, policy: HistoryPolicy,
                   registry: DetectorRegistry | None = None) -> RetentionPlan:
    """Plan layers 1 to 3 for one channel. Reads the samples; writes nothing."""
    return plan_with_artifacts(samples, meta, policy, registry)[0]


def plan_with_artifacts(samples: Sequence[Sample], meta: ChannelMeta, policy: HistoryPolicy,
                        registry: DetectorRegistry | None = None,
                        ) -> tuple[RetentionPlan, dict[str, list[WindowStats]], EventResult | None]:
    """The plan, plus the in-memory tier windows and event result it was computed from.

    The validation harness checks those against the raw. Still writes nothing.
    """
    rule: ChannelPolicy | None = policy.channel_for(meta.name)
    if rule is None:
        raise LookupError(f"policy {policy.id} has no rule for channel {meta.name!r}; nothing is defaulted")
    reg = registry or default_registry()
    notes: list[str] = []
    native = meta.native_interval_s or rule.native_interval_s or infer_native_interval(samples)
    meta = ChannelMeta(meta.name, meta.unit, native, meta.attrs)

    archive = ArchivePlan(rule.archive.codec, rule.archive.lossless, len(samples),
                          samples[0][0] if samples else None, samples[-1][0] if samples else None,
                          rule.archive.retention_days)

    tiers: list[TierPlan] = []
    built: dict[str, list[WindowStats]] = {}
    prev_windows: list[WindowStats] | None = None
    prev_name = meta.name
    prev_width = 0.0
    raw_hash = hash_samples(samples)
    pins = [{"name": x.ref, "version": x.version} for x in (rule.events.detectors if rule.events else ())]
    prev_hash = raw_hash
    for t in rule.tiers:
        if native and t.width_s < native:
            tiers.append(TierPlan(t.name, t.width_s, "skipped",
                                  f"finer than the {native:g} s the source recorded; the policy never invents resolution",
                                  0, "", t.retention_days, None, None))
            continue
        if prev_windows is not None and t.width_s / prev_width == int(t.width_s / prev_width):
            windows = rollup_windows(prev_windows, t.width_s)
            src_windows, src_name, src_hash = source_ranges(prev_windows), f"{meta.name}@{prev_name}", prev_hash
        else:
            windows = rollup_samples(samples, t.width_s)
            first, last = (samples[0][0], samples[-1][0]) if samples else (0.0, 0.0)
            src_windows = [(first, last, len(samples))] if samples else []
            src_name, src_hash = meta.name, raw_hash
        series_id = f"{meta.name}@{t.name}"
        rec = derive_rollup_record(series_id=series_id, source_series=src_name, width_s=t.width_s,
                                   stats=t.stats, source_windows=src_windows, source_hash=src_hash,
                                   output=windows, policy_id=policy.id, policy_version=policy.version, detectors=pins)
        tiers.append(TierPlan(t.name, t.width_s, "build", "", len(windows),
                              src_name.split("@")[-1] if "@" in src_name else "raw archive",
                              t.retention_days, rec.error_bound, rec))
        built[t.name] = windows
        prev_windows, prev_name, prev_width, prev_hash = windows, t.name, t.width_s, hash_windows(windows)

    full: list[FullResWindow] = []
    detected = dropped = 0
    capped = False
    ev_ret: int | None = None
    res: EventResult | None = None
    failures: list[dict[str, str]] = []
    ev_rec: DerivationRecord | None = None
    if rule.events is None:
        notes.append("no event rule for this channel: no windows are kept at full resolution in the fast layer")
    else:
        ev = rule.events
        ev_ret = ev.retention_days
        dets, pre = [], []
        for d in ev.detectors:
            installed = reg.version_of(d.ref)
            if installed is None:
                pre.append(DetectorFailure(d.ref, "detector is not installed"))
            elif installed != d.version:
                pre.append(DetectorFailure(
                    d.ref, f"installed version {installed} is not the approved {d.version}; the policy needs a new approved revision"))
            else:
                try:
                    dets.append(reg.build(d.ref, d.params))
                except Exception as exc:  # noqa: BLE001 - a detector that cannot be built has failed
                    pre.append(DetectorFailure(d.ref, f"cannot be built: {type(exc).__name__}: {exc}"))
        res = build_event_windows(samples, meta, dets, ev.pre_s, ev.post_s, ev.merge_gap_s, ev.cap_fraction,
                                  ev.max_windows, ev.timeout_s, ev.max_output_windows, pre)
        detected, dropped, capped = res.detected, len(res.dropped), res.capped
        failures = [{"detector": f.detector, "reason": f.reason} for f in res.failures]
        kept = res.select(samples)
        for w in res.windows:
            n = sum(1 for tt, _ in kept if w.start <= tt <= w.end)
            full.append(FullResWindow(w.start, w.end, w.kind, w.confidence, n))
        if failures:
            notes.append("a detector failed: nothing is dropped, the whole span stays at full resolution until it is fixed")
        if capped:
            notes.append(f"the cap dropped {dropped} event window(s); the archive still holds every raw sample")
        first, last = (samples[0][0], samples[-1][0]) if samples else (0.0, 0.0)
        ev_rec = derive_event_record(
            series_id=f"{meta.name}@events", source_series=meta.name,
            parameters={"pre_s": ev.pre_s, "post_s": ev.post_s, "merge_gap_s": ev.merge_gap_s,
                        "cap_fraction": ev.cap_fraction, "max_windows": ev.max_windows,
                        "detector_params": {d.ref: d.params for d in ev.detectors}},
            source_windows=[(first, last, len(samples))] if samples else [], source_hash=raw_hash,
            windows=res.windows, policy_id=policy.id, policy_version=policy.version, detectors=pins)
    plan = RetentionPlan(meta.name, policy.id, policy.version, policy.fingerprint, native, archive, tiers,
                         full, ev_ret, detected, dropped, capped, pins, failures, ev_rec, notes)
    return plan, built, res
