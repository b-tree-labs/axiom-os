# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What a reading's time means: clocks, the time fields, and the reading itself.

Standard library only (see the package docstring).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

#: The kinds of clock a time can come from (ADR-266 decision 1), best first.
CLOCK_KINDS: tuple[str, ...] = ("hardware", "network", "host", "inferred")

#: ADR-132's closed quality vocabulary. A test asserts this equals the
#: platform's own definition, so the two cannot drift.
QUALITY: tuple[str, ...] = ("good", "suspect", "bad", "saturated", "stale")


def _finite(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number, got {value!r}")
    return float(value)


@dataclass(frozen=True)
class ClockRef:
    """A named clock and what kind it is."""

    id: str
    kind: str

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("a clock needs a non-empty id")
        if self.kind not in CLOCK_KINDS:
            raise ValueError(
                f"clock kind {self.kind!r} is not one of the allowed kinds: "
                + ", ".join(CLOCK_KINDS)
            )


@dataclass(frozen=True)
class ReadingTime:
    """Every time a reading carries, and which clock each is on.

    ``source_time`` is on the source's own clock (``source_clock``); both are
    None when the source sent no time. ``received_time`` is the receiving
    machine's wall clock and is for the record and for alignment only.
    ``received_mono`` is the receiving process's monotonic clock and is the
    only thing an age is ever computed from. ``offset_s`` is the receiving
    machine's estimated offset from the site clock and ``offset_uncertainty_s``
    its uncertainty, both None when not estimated: absent is absent, never zero.
    """

    source_time: float | None
    source_clock: ClockRef | None
    received_time: float
    received_mono: float
    offset_s: float | None = None
    offset_uncertainty_s: float | None = None

    def __post_init__(self) -> None:
        if (self.source_time is None) != (self.source_clock is None):
            raise ValueError(
                "source_time and source_clock go together: a source time without "
                "the clock it came from (or a clock without a time) is refused"
            )
        if self.source_time is not None:
            _finite("source_time", self.source_time)
        _finite("received_time", self.received_time)
        _finite("received_mono", self.received_mono)
        if self.offset_s is not None:
            _finite("offset_s", self.offset_s)
        if self.offset_uncertainty_s is not None:
            if self.offset_s is None:
                raise ValueError("an offset uncertainty without an offset is refused")
            if _finite("offset_uncertainty_s", self.offset_uncertainty_s) < 0:
                raise ValueError("offset uncertainty cannot be negative")


@dataclass(frozen=True)
class Derived:
    """A value computed by a declared filter from a measured channel.

    It is never presented as a measurement; ``delay_s`` is the filter's delay
    and is added to the value's age.
    """

    source_channel: str
    filter: str
    delay_s: float = 0.0
    params: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.source_channel or not self.filter:
            raise ValueError("a derived value names its source channel and its filter")
        if _finite("delay_s", self.delay_s) < 0:
            raise ValueError("a filter delay cannot be negative")
        object.__setattr__(self, "params", {k: self.params[k] for k in sorted(self.params)})


@dataclass(frozen=True)
class Reading:
    """One value of one channel of one stream, with what its time means."""

    stream: str
    channel: str
    value: float | int | str
    unit: str | None
    seq: int | None
    time: ReadingTime
    quality: str = "good"
    derived: Derived | None = None

    def __post_init__(self) -> None:
        if not self.stream or "." in self.stream:
            raise ValueError(
                f"stream name {self.stream!r} must be non-empty and contain no '.' "
                "(a channel key is stream.channel)"
            )
        if not self.channel:
            raise ValueError("a reading needs a channel name")
        if isinstance(self.value, str):
            pass
        else:
            _finite("value", self.value)
        if self.quality not in QUALITY:
            raise ValueError(
                f"quality {self.quality!r} is not in the closed vocabulary: " + ", ".join(QUALITY)
            )

    @property
    def key(self) -> str:
        return f"{self.stream}.{self.channel}"
