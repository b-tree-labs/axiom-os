# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``StreamTrigger`` and ``TriggerEvent``: the only seam between a source and processing.

ADR-240 D3, spec-video §StreamTrigger. A trigger is built from its attachment
table alone (``build(config) -> StreamTrigger``), sees ``Frame``s and never the
source kind, and emits ``TriggerEvent``s. An event carries a stable incident key
(``<stream>:<name>@<version>:<episode>``), a severity from the trigger's own
configuration (``info`` by default) and nothing that names who should hear about
it: routing decides that (ADR-238 D2).

Triggers are discovered two ways, both behind the portfolio gate (ADR-023-A1
A1.3) and both BEFORE anything is imported, because importing is already
execution:

* the manifest block ``[[video_triggers]]`` (``name``, ``factory = "pkg.mod:attr"``)
  of an extension that ships in the platform or in a portfolio distribution. Where
  the manifest lives decides it, never what the manifest says about itself;
* the entry-point group ``axiom.video_triggers`` (``name = "pkg.mod:attr"``) of a
  portfolio distribution.

Built-ins register the same way (``motion`` is a block in this extension's
manifest), so a consumer's trigger is a package and never a core change. A name
declared twice fails loudly: neither copy is used, and both origins are named.

A trigger can also take the events of other triggers on its source (ADR-264): its
attachment names them with ``on``, and it implements :class:`TakesEvents`. ``on`` is
the runner's, like ``name``; the factory never sees it.

The event shape, attachment and gated discovery are every kind's
(``instrument/shared/``, ADR-275 D8); this module binds them to video's block, group
and command, and adds what a video trigger observes: a ``Frame``.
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
    ADDRESSING_KEYS,
    RUNNER_KEYS,
    DuplicateTrigger,
    Factory,
    Refusal,
    TakesEvents,
    TriggerConfigError,
    TriggerEntry,
    TriggerFamily,
    UnknownTrigger,
    on_entries,
    severity_of,
)

if TYPE_CHECKING:
    from axiom.extensions.contracts import Extension

    from .frame import Frame

#: The entry-point group a portfolio distribution ships a trigger under.
ENTRY_POINT_GROUP = "axiom.video_triggers"
#: The manifest block an extension declares a trigger in.
MANIFEST_BLOCK = "video_triggers"


def _command() -> str:
    """``<cli> instrument video``, in whichever video process writes the fix (ADR-256 D4)."""
    from axiom.extensions.builtins.video.naming import command

    return command()


@runtime_checkable
class StreamTrigger(Protocol):
    """What a trigger is. ``observe`` gets every frame its subscription delivers, in order."""

    name: str
    version: str

    def start(self) -> None: ...

    def observe(self, frame: Frame) -> Iterable[TriggerEvent]: ...

    def health(self) -> dict[str, Any]:
        """The trigger's own counters; merged into ``instrument video status``."""
        ...

    def stop(self) -> None: ...


#: Video's triggers: ``[[video_triggers]]``, ``axiom.video_triggers``, observing frames.
FAMILY = TriggerFamily(
    kind="video",
    manifest_block=MANIFEST_BLOCK,
    entry_point_group=ENTRY_POINT_GROUP,
    protocol=StreamTrigger,
    command=_command,
)


def split_attachment(table: Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """``(name, config)`` from one ``[[connector.params.triggers]]`` table.

    The config is what the factory is given: the table without ``name``, with the
    severity checked and defaulted. A table with no name, or with a key that
    names a recipient, is refused.
    """
    return _shared.split_attachment(table, command=_command())


class BaseTrigger(_shared.BaseTrigger):
    """A convenient base for a trigger: holds its config and builds events the runner accepts.

    A subclass sets ``name``, ``version`` and ``description`` and implements
    :meth:`observe`; :meth:`event` fills in the stream and time from the frame,
    the trigger's ``name@version``, the configured severity, the incident key and
    the trigger's ``sensitivity`` (ADR-267; ``internal`` unless the subclass says).
    """

    def event(
        self,
        frame: Frame,
        kind: str,
        episode_id: str,
        *,
        score: float | None = None,
        detail: Mapping[str, Any] | None = None,
        ts: str | None = None,
    ) -> TriggerEvent:
        return self.make_event(
            frame.stream, ts or frame.ts, kind, episode_id, score=score, detail=detail
        )

    def observe(self, frame: Frame) -> Iterable[TriggerEvent]:
        raise NotImplementedError(f"{type(self).__name__} does not implement observe()")


@dataclass
class TriggerCatalog(_shared.TriggerCatalog):
    """Every video trigger that may be attached, every one refused, every name declared twice."""

    family: TriggerFamily | None = field(default=FAMILY)


def discover_triggers(
    *,
    extensions: Iterable[Extension] | None = None,
    entry_points: Iterable[Any] | None = None,
    allow: Iterable[str] | None = None,
    packages: Mapping[str, list[str]] | None = None,
) -> TriggerCatalog:
    """Scan manifests and entry points, gate them, and catalogue what passed.

    ``extensions`` defaults to every discovered extension, ``entry_points`` to the
    ``axiom.video_triggers`` group, ``allow`` to the portfolio distributions and
    ``packages`` to ``importlib.metadata.packages_distributions()``; tests pass them.
    """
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
            # The module attribute, read at call time, so a test can count discoveries.
            _CACHE = sys.modules[__name__].discover_triggers()
        return _CACHE


def builtins_dir() -> Path:
    """Where the platform's own extensions live: a manifest here is platform code."""
    return Path(__file__).resolve().parents[1]


__all__ = [
    "ADDRESSING_KEYS",
    "BaseTrigger",
    "DEFAULT_SENSITIVITY",
    "DEFAULT_SEVERITY",
    "DuplicateTrigger",
    "ENTRY_POINT_GROUP",
    "EVENT_KINDS",
    "FAMILY",
    "Factory",
    "MANIFEST_BLOCK",
    "RUNNER_KEYS",
    "Refusal",
    "SEVERITIES",
    "StreamTrigger",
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
