# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Event windows at full resolution (layer 3 of the history policy).

Which channels and what changes count as an event is owned by DOMAIN STAFF, not
Axiom. Events come from pluggable detectors behind the small ``Detector``
protocol; Axiom ships the protocol, one trivial reference detector, and the
merge / expand / cap logic around them.
"""

from __future__ import annotations

import bisect
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from .rollup import Sample

DEFAULT_CAP_FRACTION = 0.2


@dataclass(frozen=True)
class ChannelMeta:
    name: str
    unit: str | None = None
    #: Seconds between samples as the source records them, when known.
    native_interval_s: float | None = None
    attrs: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class EventWindow:
    start: float  # closed interval [start, end]
    end: float
    kind: str
    confidence: float  # 0..1
    detector: str


@runtime_checkable
class Detector(Protocol):
    """Given a window of samples and channel metadata, return event windows."""

    name: str
    #: The detector's own release version. Recorded in every derived series' provenance, and
    #: pinned by the policy: a change needs a newly approved policy revision.
    version: str

    def detect(self, samples: Sequence[Sample], meta: ChannelMeta) -> list[EventWindow]: ...


class ThresholdStepDetector:
    """The reference detector: a value past a threshold, or a jump between samples.

    It exists to show the protocol and to test the logic around it. What counts as
    an event for a real channel is the domain's call, through its own detector.
    """

    name = "builtin.threshold_step"
    version = "1.0.0"

    def __init__(self, high: float | None = None, low: float | None = None, step: float | None = None):
        if high is None and low is None and step is None:
            raise ValueError("threshold_step needs at least one of high, low or step")
        self.high, self.low, self.step = high, low, step

    def detect(self, samples: Sequence[Sample], meta: ChannelMeta) -> list[EventWindow]:
        out: list[EventWindow] = []
        run: list[float] | None = None  # [kind-index, start, end]
        run_kind = ""
        for i, (t, v) in enumerate(samples):
            kind = ("threshold_high" if self.high is not None and v >= self.high else
                    "threshold_low" if self.low is not None and v <= self.low else "")
            if kind and run is not None and run_kind == kind:
                run[1] = t
            else:
                if run is not None:
                    out.append(EventWindow(run[0], run[1], run_kind, 1.0, self.name))
                    run = None
                if kind:
                    run, run_kind = [t, t], kind
            if self.step is not None and i > 0:
                d = abs(v - samples[i - 1][1])
                if d >= self.step:
                    out.append(EventWindow(samples[i - 1][0], t, "step", min(1.0, d / (2 * self.step)), self.name))
        if run is not None:
            out.append(EventWindow(run[0], run[1], run_kind, 1.0, self.name))
        return sorted(out, key=lambda w: (w.start, w.end))


def expand(w: EventWindow, pre_s: float, post_s: float) -> EventWindow:
    return EventWindow(w.start - pre_s, w.end + post_s, w.kind, w.confidence, w.detector)


def merge_windows(windows: Sequence[EventWindow], gap_s: float = 0.0) -> list[EventWindow]:
    """Merge windows that overlap or sit within gap_s of each other."""
    out: list[EventWindow] = []
    for w in sorted(windows, key=lambda x: (x.start, x.end)):
        if out and w.start <= out[-1].end + gap_s:
            p = out[-1]
            kinds = sorted(set(p.kind.split("+")) | set(w.kind.split("+")))
            dets = sorted(set(p.detector.split("+")) | set(w.detector.split("+")))
            out[-1] = EventWindow(p.start, max(p.end, w.end), "+".join(kinds),
                                  max(p.confidence, w.confidence), "+".join(dets))
        else:
            out.append(w)
    return out


def apply_cap(windows: Sequence[EventWindow], span_s: float, cap_fraction: float,
              max_windows: int | None = None) -> tuple[list[EventWindow], list[EventWindow]]:
    """Keep the most confident windows within a duration budget and a count budget.

    Returns (kept in time order, dropped). A noisy detector cannot keep everything.
    """
    budget = cap_fraction * span_s
    used = 0.0
    kept: list[EventWindow] = []
    dropped: list[EventWindow] = []
    for w in sorted(windows, key=lambda x: (-x.confidence, x.start)):
        dur = w.end - w.start
        if (max_windows is not None and len(kept) >= max_windows) or used + dur > budget + 1e-9:
            dropped.append(w)
            continue
        kept.append(w)
        used += dur
    return sorted(kept, key=lambda x: x.start), sorted(dropped, key=lambda x: x.start)


DEFAULT_TIMEOUT_S = 30.0
DEFAULT_MAX_OUTPUT_WINDOWS = 100_000


@dataclass(frozen=True)
class DetectorFailure:
    detector: str
    reason: str


@dataclass(frozen=True)
class EventResult:
    windows: list[EventWindow]
    dropped: list[EventWindow]
    detected: int
    span_s: float
    capped: bool
    #: Detectors that were missing, errored, timed out or returned too much. Where one failed,
    #: ``windows`` holds the whole span at full resolution: a failed detector never drops data.
    failures: list[DetectorFailure] = field(default_factory=list)

    @property
    def retained_fraction(self) -> float:
        return sum(w.end - w.start for w in self.windows) / self.span_s if self.span_s > 0 else 0.0

    def select(self, samples: Sequence[Sample]) -> list[Sample]:
        """The raw samples inside the kept windows, untouched."""
        times = [t for t, _ in samples]
        out: list[Sample] = []
        last = -1
        for w in self.windows:
            lo = max(bisect.bisect_left(times, w.start), last)
            hi = bisect.bisect_right(times, w.end)
            out.extend(samples[lo:hi])
            last = max(last, hi)
        return out


def run_detector(det: Detector, samples: Sequence[Sample], meta: ChannelMeta, timeout_s: float,
                 max_output_windows: int) -> list[EventWindow]:
    """Run one detector with a time limit and a bound on what it may return.

    Raises ``DetectorError`` on an error, a timeout or an oversized answer. The thread cannot
    be killed, so a detector that never returns is abandoned (a daemon thread) rather than
    waited for; hard memory isolation needs a process boundary, which the production wrapper
    around a detector package provides (see ADR-20261202-2349).
    """
    box: dict = {}

    def _go() -> None:
        try:
            box["out"] = list(det.detect(tuple(samples), meta))
        except BaseException as exc:  # noqa: BLE001 - any failure is a failure of the detector
            box["err"] = exc

    th = threading.Thread(target=_go, daemon=True, name=f"detector-{getattr(det, 'name', '?')}")
    th.start()
    th.join(timeout_s)
    if th.is_alive():
        raise DetectorError(f"timed out after {timeout_s:g} s")
    if "err" in box:
        raise DetectorError(f"{type(box['err']).__name__}: {box['err']}")
    out = box["out"]
    if len(out) > max_output_windows:
        raise DetectorError(f"returned {len(out)} windows, more than the limit of {max_output_windows}")
    bad = [w for w in out if not isinstance(w, EventWindow) or not (w.start <= w.end)]
    if bad:
        raise DetectorError("returned something that is not a valid EventWindow")
    return out


class DetectorError(RuntimeError):
    pass


def build_event_windows(samples: Sequence[Sample], meta: ChannelMeta, detectors: Sequence[Detector],
                        pre_s: float = 0.0, post_s: float = 0.0, merge_gap_s: float = 0.0,
                        cap_fraction: float = DEFAULT_CAP_FRACTION,
                        max_windows: int | None = None, timeout_s: float = DEFAULT_TIMEOUT_S,
                        max_output_windows: int = DEFAULT_MAX_OUTPUT_WINDOWS,
                        prior_failures: Sequence[DetectorFailure] = ()) -> EventResult:
    """detect, expand by the margins, clip to the data, merge, then cap.

    Fail safe: if any detector failed (``prior_failures`` covers one that could not even be
    built), the whole span stays at full resolution, exempt from the cap, and the failure is
    reported. Data is never dropped because a detector failed.
    """
    if not samples:
        return EventResult([], [], 0, 0.0, False, list(prior_failures))
    t0, t1 = samples[0][0], samples[-1][0]
    failures = list(prior_failures)
    found: list[EventWindow] = []
    for d in detectors:
        try:
            found.extend(run_detector(d, samples, meta, timeout_s, max_output_windows))
        except DetectorError as exc:
            failures.append(DetectorFailure(getattr(d, "name", "?"), str(exc)))
    clipped = []
    for w in found:
        e = expand(w, pre_s, post_s)
        clipped.append(EventWindow(max(e.start, t0), min(e.end, t1), e.kind, e.confidence, e.detector))
    merged = merge_windows(clipped, merge_gap_s)
    span = t1 - t0
    kept, dropped = apply_cap(merged, span, cap_fraction, max_windows)
    if failures:
        names = "+".join(sorted({f.detector for f in failures}))
        kept = [EventWindow(t0, t1, f"detector_failure:{names}", 1.0, names)]
        dropped = []
    return EventResult(kept, dropped, len(found), span, bool(dropped), failures)


class DetectorRegistry:
    """Detectors by name. Domain staff register their own; the policy refers to them by name."""

    def __init__(self) -> None:
        self._factories: dict[str, Callable[..., Detector]] = {}
        self._versions: dict[str, str] = {}

    def register(self, name: str, factory: Callable[..., Detector], version: str) -> None:
        """``version`` is the installed detector package's release version."""
        self._factories[name] = factory
        self._versions[name] = version

    def version_of(self, name: str) -> str | None:
        return self._versions.get(name)

    def versions(self) -> dict[str, str]:
        return dict(self._versions)

    def names(self) -> list[str]:
        return sorted(self._factories)

    def build(self, name: str, params: dict | None = None) -> Detector:
        if name not in self._factories:
            raise KeyError(f"no detector named {name!r}; known: {', '.join(self.names())}")
        return self._factories[name](**(params or {}))


_DEFAULT = DetectorRegistry()
_DEFAULT.register(ThresholdStepDetector.name, ThresholdStepDetector, ThresholdStepDetector.version)


def default_registry() -> DetectorRegistry:
    return _DEFAULT
