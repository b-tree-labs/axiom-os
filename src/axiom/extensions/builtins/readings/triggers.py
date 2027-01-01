# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``ReadingsTrigger``: what a trigger on a readings instrument is (ADR-275 D6, RDG-012..014).

A readings trigger is the contract a video trigger is, observing :class:`Record`\\ s
instead of frames: it is built from its attachment table alone, sees every journaled
record of its instrument in order, and emits ``TriggerEvent``\\ s, the one shape every
kind's triggers emit (ADR-256 D7). It names nobody who should hear about an event
(ADR-238 D2), may take the events of the triggers it is attached ``on`` (ADR-264), and
states the sensitivity of what it writes (ADR-267).

Triggers are discovered two ways, both behind the portfolio gate (ADR-023-A1 A1.3) and
before anything is imported:

* the manifest block ``[[readings_triggers]]`` (``name``, ``factory = "pkg.mod:attr"``)
  of an extension that ships in the platform or in a portfolio distribution;
* the entry-point group ``axiom.readings_triggers`` of a portfolio distribution.

No trigger ships with the extension. Attachment and discovery are every kind's
(``instrument/shared/triggers``); this module binds them to readings.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from axiom.extensions.builtins.instrument.shared import triggers as _shared
from axiom.extensions.builtins.instrument.shared.events import (
    DEFAULT_SENSITIVITY,
    DEFAULT_SEVERITY,
    EVENT_KINDS,
    SEVERITIES,
    TriggerEvent,
    incident_key,
)
from axiom.extensions.builtins.instrument.shared.triggers import (
    DuplicateTrigger,
    Refusal,
    TakesEvents,
    TriggerConfigError,
    TriggerEntry,
    TriggerFamily,
    UnknownTrigger,
    on_entries,
    severity_of,
)

from .record import Record

if TYPE_CHECKING:
    from axiom.extensions.contracts import Extension

#: The entry-point group a portfolio distribution ships a trigger under.
ENTRY_POINT_GROUP = "axiom.readings_triggers"
#: The manifest block an extension declares a trigger in.
MANIFEST_BLOCK = "readings_triggers"


def _command() -> str:
    from axiom.extensions.builtins.readings.naming import command

    return command()


@runtime_checkable
class ReadingsTrigger(Protocol):
    """What a trigger is. ``observe`` gets every record of its instrument, in order."""

    name: str
    version: str

    def start(self) -> None: ...

    def observe(self, record: Record) -> Iterable[TriggerEvent]: ...

    def health(self) -> dict[str, Any]:
        """The trigger's own counters; merged into ``instrument readings status``."""
        ...

    def stop(self) -> None: ...


#: Readings' triggers: ``[[readings_triggers]]``, ``axiom.readings_triggers``, observing records.
FAMILY = TriggerFamily(
    kind="readings",
    manifest_block=MANIFEST_BLOCK,
    entry_point_group=ENTRY_POINT_GROUP,
    protocol=ReadingsTrigger,
    command=_command,
)


def split_attachment(table: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """``(name, config)`` from one ``[[connector.params.triggers]]`` table."""
    return _shared.split_attachment(table, command=_command())


class BaseTrigger(_shared.BaseTrigger):
    """A convenient base for a readings trigger.

    A subclass sets ``name``, ``version`` and ``description`` and implements
    :meth:`observe`; :meth:`event` fills in the instrument and the time from the record.
    """

    def event(
        self,
        record: Record,
        kind: str,
        episode_id: str,
        *,
        score: float | None = None,
        detail: Mapping[str, Any] | None = None,
        ts: str | None = None,
    ) -> TriggerEvent:
        return self.make_event(
            record.stream, ts or record.ts, kind, episode_id, score=score, detail=detail
        )

    def observe(self, record: Record) -> Iterable[TriggerEvent]:
        raise NotImplementedError(f"{type(self).__name__} does not implement observe()")


@dataclass
class TriggerCatalog(_shared.TriggerCatalog):
    """Every readings trigger that may be attached, every one refused, every name declared twice."""

    family: TriggerFamily | None = field(default=FAMILY)


def discover_triggers(
    *,
    extensions: Iterable[Extension] | None = None,
    entry_points: Iterable[Any] | None = None,
    allow: Iterable[str] | None = None,
    packages: Mapping[str, list[str]] | None = None,
) -> TriggerCatalog:
    """Scan manifests and entry points, gate them, and catalogue what passed."""
    found = _shared.discover_triggers(
        FAMILY,
        extensions=extensions,
        entry_points=entry_points,
        allow=allow,
        packages=packages,
        builtins=builtins_dir(),
        catalog_type=TriggerCatalog,
    )
    assert isinstance(found, TriggerCatalog)
    return found


_CACHE: TriggerCatalog | None = None
_CACHE_LOCK = threading.Lock()


def catalog(*, refresh: bool = False) -> TriggerCatalog:
    """This process's catalogue, discovered once and again on ``refresh``."""
    global _CACHE
    with _CACHE_LOCK:
        if _CACHE is None or refresh:
            _CACHE = sys.modules[__name__].discover_triggers()
        return _CACHE


def builtins_dir() -> Path:
    """Where the platform's own extensions live: a manifest here is platform code."""
    return Path(__file__).resolve().parents[1]


__all__ = [
    "BaseTrigger",
    "DEFAULT_SENSITIVITY",
    "DEFAULT_SEVERITY",
    "DuplicateTrigger",
    "ENTRY_POINT_GROUP",
    "EVENT_KINDS",
    "FAMILY",
    "MANIFEST_BLOCK",
    "ReadingsTrigger",
    "Refusal",
    "SEVERITIES",
    "TakesEvents",
    "TriggerCatalog",
    "TriggerConfigError",
    "TriggerEntry",
    "TriggerEvent",
    "UnknownTrigger",
    "builtins_dir",
    "catalog",
    "discover_triggers",
    "incident_key",
    "on_entries",
    "severity_of",
    "split_attachment",
]
