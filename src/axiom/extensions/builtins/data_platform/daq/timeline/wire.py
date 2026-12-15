# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Versioned wire forms of a reading and a frame (ADR-266, last paragraph of the decision).

Plain JSON-able dicts, keys in a fixed order, so a compiled implementation can
replace the reference one where the rate demands it and two builds serialize
identically. An unknown schema is refused with a sentence.

Standard library only (see the package docstring).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .declaration import TimelineDecl
from .frame import Frame, Sample, StreamState
from .model import ClockRef, Derived, Reading, ReadingTime

READING_SCHEMA = "daq.reading/1"
FRAME_SCHEMA = "daq.frame/1"
EVENT_SCHEMA = "daq.event/1"
DECL_SCHEMA = "daq.decl/1"


def _expect(raw: Any, schema: str) -> None:
    if not isinstance(raw, Mapping):
        raise ValueError(f"a {schema} wire form is a mapping, got {type(raw).__name__}")
    got = raw.get("schema")
    if got != schema:
        raise ValueError(f"unknown schema {got!r}: this reader understands {schema!r}")


def _clock_to_wire(c: ClockRef | None) -> dict[str, str] | None:
    return None if c is None else {"id": c.id, "kind": c.kind}


def _clock_from_wire(raw: Mapping[str, Any] | None) -> ClockRef | None:
    return None if raw is None else ClockRef(raw["id"], raw["kind"])


def time_to_wire(t: ReadingTime) -> dict[str, Any]:
    return {
        "source_time": t.source_time,
        "source_clock": _clock_to_wire(t.source_clock),
        "received_time": t.received_time,
        "received_mono": t.received_mono,
        "offset_s": t.offset_s,
        "offset_uncertainty_s": t.offset_uncertainty_s,
    }


def time_from_wire(raw: Mapping[str, Any]) -> ReadingTime:
    return ReadingTime(
        source_time=raw["source_time"],
        source_clock=_clock_from_wire(raw["source_clock"]),
        received_time=raw["received_time"],
        received_mono=raw["received_mono"],
        offset_s=raw["offset_s"],
        offset_uncertainty_s=raw["offset_uncertainty_s"],
    )


def _derived_to_wire(d: Derived | None) -> dict[str, Any] | None:
    if d is None:
        return None
    return {
        "source_channel": d.source_channel,
        "filter": d.filter,
        "delay_s": d.delay_s,
        "params": dict(d.params),
    }


def _derived_from_wire(raw: Mapping[str, Any] | None) -> Derived | None:
    if raw is None:
        return None
    return Derived(raw["source_channel"], raw["filter"], raw["delay_s"], dict(raw["params"]))


def reading_to_wire(r: Reading) -> dict[str, Any]:
    return {
        "schema": READING_SCHEMA,
        "stream": r.stream,
        "channel": r.channel,
        "value": r.value,
        "unit": r.unit,
        "seq": r.seq,
        "time": time_to_wire(r.time),
        "quality": r.quality,
        "derived": _derived_to_wire(r.derived),
    }


def reading_from_wire(raw: Mapping[str, Any]) -> Reading:
    _expect(raw, READING_SCHEMA)
    return Reading(
        stream=raw["stream"],
        channel=raw["channel"],
        value=raw["value"],
        unit=raw["unit"],
        seq=raw["seq"],
        time=time_from_wire(raw["time"]),
        quality=raw["quality"],
        derived=_derived_from_wire(raw["derived"]),
    )


def _sample_to_wire(s: Sample) -> dict[str, Any]:
    return {
        "value": s.value,
        "unit": s.unit,
        "quality": s.quality,
        "age_s": s.age_s,
        "time": time_to_wire(s.time),
        "derived": _derived_to_wire(s.derived),
        "usable": s.usable,
        "why": s.why,
    }


def _sample_from_wire(raw: Mapping[str, Any]) -> Sample:
    return Sample(
        value=raw["value"],
        unit=raw["unit"],
        quality=raw["quality"],
        age_s=raw["age_s"],
        time=time_from_wire(raw["time"]),
        derived=_derived_from_wire(raw["derived"]),
        usable=raw["usable"],
        why=raw["why"],
    )


def frame_to_wire(f: Frame) -> dict[str, Any]:
    return {
        "schema": FRAME_SCHEMA,
        "t_mono": f.t_mono,
        "samples": {k: _sample_to_wire(f.samples[k]) for k in sorted(f.samples)},
        "streams": {
            k: {
                "alive": f.streams[k].alive,
                "age_s": f.streams[k].age_s,
                "packets": f.streams[k].packets,
                "missing": f.streams[k].missing,
                "epoch": f.streams[k].epoch,
                "epochs": f.streams[k].epochs,
            }
            for k in sorted(f.streams)
        },
        "faults": list(f.faults),
        "stale_for": {k: list(f.stale_for[k]) for k in sorted(f.stale_for)},
        "unknown": {k: f.unknown[k] for k in sorted(f.unknown)},
    }


def frame_from_wire(raw: Mapping[str, Any]) -> Frame:
    _expect(raw, FRAME_SCHEMA)
    return Frame(
        t_mono=raw["t_mono"],
        samples={k: _sample_from_wire(v) for k, v in raw["samples"].items()},
        streams={k: StreamState(**v) for k, v in raw["streams"].items()},
        faults=tuple(raw["faults"]),
        stale_for={k: tuple(v) for k, v in raw["stale_for"].items()},
        unknown=dict(raw.get("unknown", {})),
    )


def event_to_wire(e: Mapping[str, Any]) -> dict[str, Any]:
    """A recorded coordinator event (packet, reading or frame) as a versioned dict."""
    return {"schema": EVENT_SCHEMA, **e}


def event_from_wire(raw: Mapping[str, Any]) -> dict[str, Any]:
    _expect(raw, EVENT_SCHEMA)
    return {k: v for k, v in raw.items() if k != "schema"}


def decl_to_wire(d: TimelineDecl) -> dict[str, Any]:
    """A declaration as a versioned dict (the mapping a site writes, plus the schema)."""
    return {
        "schema": DECL_SCHEMA,
        "site_clock": {"id": d.site_clock.id, "kind": d.site_clock.kind},
        "streams": [{"name": s.name, "deadband_s": s.deadband_s} for s in d.streams],
        "channels": [
            {
                "key": c.key,
                "max_age_s": c.max_age_s,
                "held": c.held,
                "needed_by": list(c.needed_by),
                "usable_qualities": list(c.usable_qualities),
            }
            for c in d.channels
        ],
    }


def decl_from_wire(raw: Mapping[str, Any]) -> TimelineDecl:
    _expect(raw, DECL_SCHEMA)
    return TimelineDecl.from_mapping({k: v for k, v in raw.items() if k != "schema"})
