# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Readings: instruments that yield quantities with a unit (ADR-275, spec-readings).

A readings instrument is a connector of kind ``readings``. Its ``source.kind`` says how
to read the sensor and where each channel sits in what it sends (``tcp_struct``, fixed
binary records over TCP, is the first kind); its channel map, a site file, says what each
channel is. A capture service holds each started instrument once, journals every record
first, timed by the sensor, and runs the instrument's triggers on its journal. Nothing
here interprets a reading: what one means is a consumer's trigger.

Public surface::

    from axiom.extensions.builtins.readings import (
        Record,                                          # what a trigger observes
        Instant, ReadingsSource, ReadingsSession,        # what a source kind implements
        ReadingsSourceError, InvalidSourceConfig, StallTimeout,
        SourceKind, SourceParam, register_source_kind, source_kind, source_kinds,
        ReadingsConnector,                               # a declared instrument
        ReadingsTrigger, BaseTrigger, TriggerEvent,      # what a trigger implements and emits
        TakesEvents, TriggerConfigError, incident_key,
    )

Importing the package imports none of them until one is asked for.
"""

from __future__ import annotations

import importlib
from typing import Any

_WHERE = {
    "Record": ".record",
    "Instant": ".sources",
    "ReadingsSource": ".sources",
    "ReadingsSession": ".sources",
    "ReadingsSourceError": ".sources",
    "InvalidSourceConfig": ".sources",
    "StallTimeout": ".sources",
    "SourceKind": ".sources",
    "SourceParam": ".sources",
    "register_source_kind": ".sources",
    "source_kind": ".sources",
    "source_kinds": ".sources",
    "ReadingsConnector": ".connector",
    "ReadingsTrigger": ".triggers",
    "BaseTrigger": ".triggers",
    "TriggerEvent": ".triggers",
    "TakesEvents": ".triggers",
    "TriggerConfigError": ".triggers",
    "incident_key": ".triggers",
}

__all__ = sorted(_WHERE)


def __getattr__(name: str) -> Any:
    where = _WHERE.get(name)
    if where is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    return getattr(importlib.import_module(where, __name__), name)
