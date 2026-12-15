# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The diagnose ladder: the first rung that fails names its exact fix (ADR-275 D8).

A kind climbs its own rungs in order. Every rung after the first failure is reported
with ``ok = None`` (skipped), not run against an instrument already known to be broken.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

SKIPPED = "skipped: an earlier rung failed"


@dataclass(frozen=True)
class Step:
    step: str
    ok: bool | None  # None: skipped, because an earlier rung failed
    detail: str = ""
    fix: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


class Ladder:
    def __init__(self) -> None:
        self.steps: list[Step] = []

    @property
    def failed(self) -> bool:
        return any(s.ok is False for s in self.steps)

    def rung(self, step: str, ok: bool | None, detail: str, fix: str = "") -> bool:
        """Record one rung; ``True`` only if it ran and passed."""
        if self.failed or ok is None:
            self.steps.append(Step(step, None, SKIPPED if self.failed else detail))
            return False
        self.steps.append(Step(step, ok, detail, "" if ok else fix))
        return ok

    def skip(self, *steps: str) -> None:
        for step in steps:
            self.steps.append(Step(step, None, SKIPPED))

    def result(self, name: str) -> dict[str, Any]:
        """``{name, ok, steps, fix}``: ``fix`` is the first failing rung's, or ``""``."""
        first = next((s for s in self.steps if s.ok is False), None)
        return {
            "name": name,
            "ok": first is None,
            "steps": [s.as_dict() for s in self.steps],
            "fix": first.fix if first else "",
        }


__all__ = ["Ladder", "SKIPPED", "Step"]
