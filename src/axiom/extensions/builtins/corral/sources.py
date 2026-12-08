# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Where the lookup reads records from: sources, gathered into one catalog.

A source yields entries (a revision and its transitions) and says whether it is verified and
when the registry behind it was last confirmed. The site registry's store, the node's signed
copy and a read adapter over a legacy configuration (``legacy:<adapter>``, spec section 10) are
all sources. Nothing here writes.

A read adapter registers a factory with :func:`register_source`; :func:`default_catalog` builds
one source from each. A factory that fails is skipped and reported, never fatal: the lookup then
answers from what it could read, and its receipt names the sources it read.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from . import lifecycle
from .kinds import KindRegistry
from .records import Revision

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Entry:
    revision: Revision
    transitions: tuple[lifecycle.Transition, ...] = ()

    def state(self, scope: str = lifecycle.REGISTRY_SCOPE) -> str | None:
        return lifecycle.state_of(self.transitions, scope)


@dataclass(frozen=True)
class Confirmation:
    """When the registry behind a copy was last confirmed, against the node's expected cadence.

    Owner decision 2026-12-01 (question 1): copy age never refuses; past the expected cadence every
    result carries a warning saying how long since confirmation. The cadence is calibrated from
    the observed change rate by the signed-copy slice; there is no fixed default age.
    """

    last_confirmed_at: datetime
    expected_cadence_s: float | None

    def since_s(self, now: datetime) -> float:
        return max(0.0, (now - self.last_confirmed_at).total_seconds())

    def warning(self, now: datetime) -> bool:
        return self.expected_cadence_s is not None and self.since_s(now) > self.expected_cadence_s

    def to_dict(self, now: datetime) -> dict[str, Any]:
        return {"last_confirmed_at": self.last_confirmed_at.isoformat(), "expected_cadence_s": self.expected_cadence_s,
                "since_s": round(self.since_s(now), 1), "warning": self.warning(now)}


class RecordSource(Protocol):
    name: str
    verified: bool
    confirmation: Confirmation | None
    copy_id: str | None
    segment: int | None

    def entries(self) -> Iterable[Entry]: ...


@dataclass
class MemorySource:
    """A source over a list of entries (tests, and read adapters that build their entries up front)."""

    name: str
    items: list[Entry] = field(default_factory=list)
    verified: bool = True
    confirmation: Confirmation | None = None
    copy_id: str | None = None
    segment: int | None = None

    def entries(self) -> Iterable[Entry]:
        return list(self.items)


def with_derived(rev: Revision, **derived: Any) -> Revision:
    """A revision with Corral-computed fields set (never a caller's; not part of its content hash)."""
    return dataclasses.replace(rev, derived={**dict(rev.derived), **derived})


class Catalog:
    """Every source's entries, by ref. A ref two sources disagree on is reported and the first kept."""

    def __init__(self, sources: Iterable[RecordSource], kinds: KindRegistry, *, problems: Iterable[str] = ()) -> None:
        self.sources = list(sources)
        self.kinds = kinds
        self.problems = list(problems)
        self._by_ref: dict[str, tuple[Entry, RecordSource]] = {}
        for src in self.sources:
            try:
                items = list(src.entries())
            except Exception as exc:  # noqa: BLE001 - one unreadable source never hides the others
                self.problems.append(f"{src.name}: {_said(exc)}")
                continue
            for e in items:
                seen = self._by_ref.get(e.revision.ref)
                if seen is None:
                    self._by_ref[e.revision.ref] = (e, src)
                elif seen[0].revision.content_sha256 != e.revision.content_sha256:
                    self.problems.append(f"{e.revision.ref}: {src.name} disagrees with {seen[1].name}; kept {seen[1].name}")

    def entries(self) -> list[tuple[Entry, RecordSource]]:
        return [self._by_ref[k] for k in sorted(self._by_ref)]

    def get(self, ref: str) -> tuple[Entry, RecordSource] | None:
        return self._by_ref.get(ref)

    def find(self, *, kind: str | None = None, record_type: str | None = None, state: str | None = None,
             name: str | None = None) -> list[tuple[Entry, RecordSource]]:
        out = []
        for e, src in self.entries():
            r = e.revision
            if (kind and r.kind != kind) or (record_type and r.record_type != record_type) or (
                    name and r.name != name) or (state and e.state() != state):
                continue
            out.append((e, src))
        return out


#: name -> factory returning a source. Read adapters register here.
_FACTORIES: dict[str, Callable[[Mapping[str, Any]], RecordSource]] = {}
#: Kind declarations core and adapters register (``(spec, core)``).
_KINDS: list[tuple[Any, bool]] = []


def register_source(name: str, factory: Callable[[Mapping[str, Any]], RecordSource]) -> None:
    _FACTORIES[name] = factory


#: kind id -> policy hooks an extension attaches (``KindRegistry.attach``).
_POLICIES: dict[str, dict[str, Any]] = {}


def register_policy(kind_id: str, **hooks: Any) -> None:
    """Attach a kind's policy from the extension that owns it; the default catalog applies it.

    The workloads extension registers its match as the execution-target kind's strict policy,
    so placement is one registry lookup with one receipt and the core imports nothing of it.
    """
    _POLICIES.setdefault(kind_id, {}).update(hooks)


def register_kind(spec: Any, *, core: bool = False) -> None:
    if all(s.id != spec.id for s, _ in _KINDS):
        _KINDS.append((spec, core))


def default_kinds() -> KindRegistry:
    from . import builtin_kinds  # noqa: F401 - registers the core kinds

    reg = KindRegistry.with_core()
    for spec, core in _KINDS:
        reg.register(spec, core=core)
    for kind_id, hooks in _POLICIES.items():
        if reg.get(kind_id) is not None:
            reg.attach(kind_id, **hooks)
    return reg


def default_catalog(options: Mapping[str, Any] | None = None) -> Catalog:
    """One source per registered factory, over the core and registered kinds."""
    reg = default_kinds()
    srcs: list[RecordSource] = []
    problems: list[str] = []
    for name in sorted(_FACTORIES):
        try:
            srcs.append(_FACTORIES[name](dict(options or {}, kinds=reg)))
        except Exception as exc:  # noqa: BLE001 - a broken adapter is a reported problem, not an outage
            log.warning("corral source %s could not be read: %s", name, _said(exc))
            problems.append(f"{name}: {_said(exc)}")
    return Catalog(srcs, reg, problems=problems)


def _said(exc: Exception) -> str:
    """One line naming the failure, never the statement, parameters or address a driver echoes."""
    first = (str(exc).strip().splitlines() or [""])[0]
    return f"{type(exc).__name__}: {first[:160]}" if "://" not in first else type(exc).__name__


def now_utc() -> datetime:
    return datetime.now(UTC)


__all__ = ["Catalog", "Confirmation", "Entry", "MemorySource", "RecordSource", "default_catalog", "default_kinds",
           "register_kind", "register_policy", "register_source", "with_derived"]
