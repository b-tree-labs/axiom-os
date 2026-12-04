# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A contract test kit for detector plugins.

A detector package runs this in its OWN CI against golden fixtures with known events, so a
detector upgrade is a test result, not a surprise in production::

    from axiom.extensions.builtins.data_platform.history.detector_contract import (
        GoldenCase, assert_detector_contract)

    def test_contract():
        assert_detector_contract(MyDetector, CASES)   # CASES: list[GoldenCase] or load_golden(path)

Checks: the detector declares a name and a release version; it returns ``EventWindow``s with a
confidence in [0, 1] and start <= end; it does not modify its input; it is deterministic; it
finishes in time; every expected event is covered by a returned window of the expected kind
(when one is named); and a quiet case yields no event.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from .events import ChannelMeta, Detector, EventWindow
from .rollup import Sample

SEMVER = re.compile(r"^\d+\.\d+\.\d+([.+-][0-9A-Za-z.-]+)?$")


@dataclass(frozen=True)
class ExpectedEvent:
    start: float
    end: float
    kind: str | None = None  # None: any kind


@dataclass(frozen=True)
class GoldenCase:
    name: str
    samples: list[Sample]
    expected: list[ExpectedEvent] = field(default_factory=list)  # empty: a quiet case, no event allowed
    meta: ChannelMeta = field(default_factory=lambda: ChannelMeta("sensor_a"))
    #: A window may sit this far from the expected one and still count as covering it.
    slack_s: float = 0.0


def load_golden(path: str | Path) -> list[GoldenCase]:
    """Golden cases from JSON: [{name, samples: [[t, v]...], expected: [{start, end, kind?}], slack_s?}]."""
    out = []
    for c in json.loads(Path(path).read_text(encoding="utf-8")):
        out.append(GoldenCase(c["name"], [(float(t), float(v)) for t, v in c["samples"]],
                              [ExpectedEvent(e["start"], e["end"], e.get("kind")) for e in c.get("expected", [])],
                              ChannelMeta(c.get("channel", "sensor_a"), c.get("unit"), c.get("native_interval_s")),
                              float(c.get("slack_s", 0.0))))
    return out


def check_detector_contract(factory: Callable[[], Detector], cases: Sequence[GoldenCase],
                            time_limit_s: float = 10.0) -> list[str]:
    """Every way the detector breaks the contract. Empty means it conforms."""
    problems: list[str] = []
    try:
        det = factory()
    except Exception as exc:  # noqa: BLE001
        return [f"cannot build the detector: {type(exc).__name__}: {exc}"]
    if not getattr(det, "name", None):
        problems.append("the detector must declare a name")
    ver = getattr(det, "version", None)
    if not isinstance(ver, str) or not SEMVER.match(ver):
        problems.append(f"the detector must declare a release version like 1.2.3 (got {ver!r})")
    if not cases:
        problems.append("no golden cases given; a contract needs at least one case with a known event")
    if cases and not any(c.expected for c in cases):
        problems.append("golden cases need at least one with a known event, not only quiet ones")
    for c in cases:
        where = f"case {c.name!r}"
        before = [tuple(s) for s in c.samples]
        t = time.monotonic()
        try:
            got = list(det.detect(tuple(c.samples), c.meta))
            again = list(factory().detect(tuple(c.samples), c.meta))
        except Exception as exc:  # noqa: BLE001
            problems.append(f"{where}: raised {type(exc).__name__}: {exc}")
            continue
        if time.monotonic() - t > time_limit_s:
            problems.append(f"{where}: took longer than {time_limit_s:g} s")
        if [tuple(s) for s in c.samples] != before:
            problems.append(f"{where}: modified its input")
        if got != again:
            problems.append(f"{where}: not deterministic (two runs differ)")
        for w in got:
            if not isinstance(w, EventWindow):
                problems.append(f"{where}: returned {type(w).__name__}, not EventWindow")
            elif not (w.start <= w.end and 0.0 <= w.confidence <= 1.0 and w.kind):
                problems.append(f"{where}: invalid window {w}")
        if not c.expected and got:
            problems.append(f"{where}: quiet case produced {len(got)} event(s)")
        for e in c.expected:
            hit = [w for w in got if isinstance(w, EventWindow)
                   and w.start <= e.end + c.slack_s and w.end >= e.start - c.slack_s
                   and (e.kind is None or e.kind in w.kind.split("+"))]
            if not hit:
                problems.append(f"{where}: expected event [{e.start:g}, {e.end:g}]"
                                f"{' ' + e.kind if e.kind else ''} was not detected")
    return problems


def assert_detector_contract(factory: Callable[[], Detector], cases: Sequence[GoldenCase],
                             time_limit_s: float = 10.0) -> None:
    problems = check_detector_contract(factory, cases, time_limit_s)
    assert not problems, "detector contract broken:\n  - " + "\n  - ".join(problems)
