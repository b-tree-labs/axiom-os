# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What guest code registers, and the types it returns."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


class GuestError(ValueError):
    """Guest code registered or returned something the node will not accept."""


class Declined(Exception):  # noqa: N818 - a verdict, not a failure
    """Raised by a deposit normalizer, before its first row, for a file it will not read.

    ``reason`` is told to whoever deposited the file. Returning nothing also declines,
    with no reason given.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = str(reason)


class NotNow(Exception):  # noqa: N818 - a wait, not a failure
    """Raised by a transform that cannot decide yet (its inputs are not all in).

    The node tries again on a later pass. It is not recorded as a failure.
    """


@dataclass(frozen=True)
class DerivedEvent:
    """One thing a transform found: a span of time with a kind.

    ``end`` is ``None`` while the event is still running.
    """

    start: datetime
    end: datetime | None
    kind: str
    label: str = ""
    confidence: float | None = None
    channels: tuple[str, ...] = ()
    attributes: Mapping[str, Any] = field(default_factory=dict, hash=False, compare=False)

    def to_wire(self) -> dict[str, Any]:
        if not isinstance(self.start, datetime) or self.start.tzinfo is None:
            raise GuestError("an event's start must be a datetime with a zone")
        if self.end is not None and (not isinstance(self.end, datetime) or self.end.tzinfo is None):
            raise GuestError("an event's end must be a datetime with a zone, or None")
        if not self.kind:
            raise GuestError("an event needs a kind")
        return {
            "start": self.start.isoformat(),
            "end": None if self.end is None else self.end.isoformat(),
            "kind": self.kind,
            "label": self.label,
            "confidence": self.confidence,
            "channels": list(self.channels),
            "attributes": dict(self.attributes),
        }


@dataclass(frozen=True)
class _Transform:
    name: str
    version: str
    roles: tuple[str, ...]
    derive: Callable[..., Any]
    family: str = ""
    chunk_seconds: float | None = None


class Registry:
    """The normalizers and transforms one guest process holds."""

    def __init__(self) -> None:
        self.normalizers: dict[str, Callable[..., Any]] = {}
        self.deposits: dict[str, Callable[..., Any]] = {}
        #: One entry per kit file loaded: what it registered, or why it did not load.
        self.files: list[dict[str, Any]] = []
        self.transforms: dict[str, _Transform] = {}

    def normalizer(self, ref: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        if not ref or not isinstance(ref, str):
            raise GuestError("a normalizer is registered under a schema ref")

        def add(fn: Callable[..., Any]) -> Callable[..., Any]:
            if ref in self.normalizers:
                raise GuestError(f"two normalizers are registered for {ref!r}")
            self.normalizers[ref] = fn
            return fn

        return add

    def deposit_normalizer(self, ref: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        if not ref or not isinstance(ref, str):
            raise GuestError("a deposit normalizer is registered under a schema ref")

        def add(fn: Callable[..., Any]) -> Callable[..., Any]:
            if ref in self.deposits:
                raise GuestError(f"two deposit normalizers are registered for {ref!r}")
            self.deposits[ref] = fn
            return fn

        return add

    def transform(
        self,
        name: str,
        *,
        version: str,
        roles: tuple[str, ...] = (),
        family: str = "",
        chunk_seconds: float | None = None,
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        if not name or not version:
            raise GuestError("a transform needs a name and a version")

        def add(fn: Callable[..., Any]) -> Callable[..., Any]:
            if name in self.transforms:
                raise GuestError(f"two transforms are registered as {name!r}")
            self.transforms[name] = _Transform(
                name, str(version), tuple(roles), fn, str(family), chunk_seconds
            )
            return fn

        return add

    def describe(self) -> dict[str, Any]:
        return {
            "normalizers": sorted(self.normalizers),
            "deposits": sorted(self.deposits),
            "files": list(self.files),
            "transforms": [
                {
                    "name": t.name,
                    "version": t.version,
                    "roles": list(t.roles),
                    "family": t.family,
                    "chunk_seconds": t.chunk_seconds,
                }
                for t in sorted(self.transforms.values(), key=lambda t: t.name)
            ],
        }


#: The registry the module-level decorators fill; one per guest process.
registry = Registry()


def normalizer(ref: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a function that turns one deposited record into rows."""
    return registry.normalizer(ref)


def deposit_normalizer(ref: str) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a function that turns one deposited file into rows."""
    return registry.deposit_normalizer(ref)


def transform(
    name: str,
    *,
    version: str,
    roles: tuple[str, ...] = (),
    family: str = "",
    chunk_seconds: float | None = None,
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a function that derives events from conformed readings.

    ``roles`` are the roles it reads; ``family`` is the event family its events belong to
    (a node needs both). ``chunk_seconds`` is the stretch of time one call covers, a UTC
    day unless given.
    """
    return registry.transform(
        name, version=version, roles=roles, family=family, chunk_seconds=chunk_seconds
    )
