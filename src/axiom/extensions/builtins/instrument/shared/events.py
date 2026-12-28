# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``TriggerEvent``: what every instrument kind's triggers emit (ADR-256 D7, ADR-275 D7).

An event carries the instrument it came from (``stream``), its trigger
(``name@version``), its time, whether it starts or ends an episode or is a moment, a
stable incident key (``<stream>:<name>@<version>:<episode>``), a severity from the
trigger's own configuration (``info`` by default), a score, a detail and its
sensitivity (ADR-267). It names nobody who should hear about it: routing decides that
(ADR-238 D2). Nothing in it depends on what the trigger observed.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

#: ``started`` and ``ended`` bracket an episode; ``occurred`` is a moment with no duration.
EVENT_KINDS = ("started", "ended", "occurred")
#: The severities an event may carry. ``critical`` is the one ADR-238 D3 gives a floor.
SEVERITIES = ("info", "warning", "critical")
DEFAULT_SEVERITY = "info"
#: What a trigger writes unless it says otherwise (ADR-267).
DEFAULT_SENSITIVITY = "internal"


def sensitivities() -> tuple[str, ...]:
    """The classes an event may carry: the DAQ envelope's."""
    from axiom.extensions.builtins.data_platform.daq.envelope import SENSITIVITY_CLASSES

    return SENSITIVITY_CLASSES


def incident_key(stream: str, trigger: str, episode_id: str) -> str:
    """``<stream>:<name>@<version>:<episode>``: one key for every event of one episode."""
    return f"{stream}:{trigger}:{episode_id}"


@dataclass(frozen=True)
class TriggerEvent:
    """Something a trigger saw. Refused at construction if it is outside the contract."""

    stream: str
    trigger: str
    ts: str
    kind: str
    incident_key: str
    severity: str = DEFAULT_SEVERITY
    score: float | None = None
    detail: Mapping[str, Any] = field(default_factory=dict)
    sensitivity: str = DEFAULT_SENSITIVITY

    def __post_init__(self) -> None:
        if not self.stream or not self.trigger or not self.ts:
            raise ValueError("an event names its stream, its trigger (name@version) and its time")
        if self.kind not in EVENT_KINDS:
            raise ValueError(
                f"an event's kind is one of {', '.join(EVENT_KINDS)}, not {self.kind!r}"
            )
        if self.severity not in SEVERITIES:
            raise ValueError(
                f"an event's severity is one of {', '.join(SEVERITIES)}, not {self.severity!r}"
            )
        prefix = f"{self.stream}:{self.trigger}:"
        if not self.incident_key.startswith(prefix) or len(self.incident_key) == len(prefix):
            raise ValueError(
                f"incident key {self.incident_key!r} is not {prefix}<episode>: a key names its stream, "
                "its trigger and one episode"
            )
        if self.sensitivity not in sensitivities():
            raise ValueError(
                f"an event's sensitivity is one of {', '.join(sensitivities())}, not {self.sensitivity!r}"
            )
        if self.score is not None and not isinstance(self.score, (int, float)):
            raise ValueError(f"an event's score is a number or nothing, not {self.score!r}")
        object.__setattr__(self, "detail", dict(self.detail or {}))

    def as_dict(self) -> dict[str, Any]:
        """The ledger row."""
        return {
            "stream": self.stream,
            "trigger": self.trigger,
            "ts": self.ts,
            "kind": self.kind,
            "incident_key": self.incident_key,
            "severity": self.severity,
            "score": self.score,
            "detail": dict(self.detail),
            "sensitivity": self.sensitivity,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TriggerEvent:
        return cls(
            stream=str(data.get("stream") or ""),
            trigger=str(data.get("trigger") or ""),
            ts=str(data.get("ts") or ""),
            kind=str(data.get("kind") or ""),
            incident_key=str(data.get("incident_key") or ""),
            severity=str(data.get("severity") or DEFAULT_SEVERITY),
            score=data.get("score"),
            detail=dict(data.get("detail") or {}),
            sensitivity=str(data.get("sensitivity") or DEFAULT_SENSITIVITY),
        )


__all__ = [
    "DEFAULT_SENSITIVITY",
    "DEFAULT_SEVERITY",
    "EVENT_KINDS",
    "SEVERITIES",
    "TriggerEvent",
    "incident_key",
    "sensitivities",
]
