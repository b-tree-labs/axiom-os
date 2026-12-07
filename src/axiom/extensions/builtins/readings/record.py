# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``Record``: one journaled instant of one instrument, as a trigger observes it (ADR-275 D6).

A record holds every channel's reading at one instant: the sensor's time (``ts``), the
node's (``received_at``), the values and their units, and its ``seq`` in the
instrument's feed, so what a trigger concludes can name the exact record it came from.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from axiom.extensions.builtins.data_platform.daq import JournaledRecord


def iso(epoch_s: float) -> str:
    """Seconds since the epoch as ISO-8601 UTC, to the microsecond: a record's identity."""
    return datetime.fromtimestamp(epoch_s, UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class Record:
    """One instant of one instrument, with every channel's reading."""

    stream: str
    ts: str
    received_at: str
    values: Mapping[str, float | int | None]
    units: Mapping[str, str] = field(default_factory=dict)
    seq: int = 0

    @classmethod
    def of(cls, journaled: JournaledRecord, *, stream: str, units: Mapping[str, str]) -> Record:
        r = journaled.record
        return cls(
            stream=stream,
            ts=r.ts,
            received_at=str(r.tags.get("received_at") or ""),
            values=dict(r.values),
            units=dict(units),
            seq=journaled.envelope.seq,
        )


__all__ = ["Record", "iso"]
