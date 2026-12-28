# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The derive stage: transforms turn conformed readings into derived data.

ADR-20261207-1924. Conform records what it changed (the change feed) and how
far each feed is complete (its watermark); this stage runs after it. A
**transform** is registered the way a normalizer is and declares the roles it
reads, its version and the event family it writes. A **detector** is a
transform whose output is events. One runner (:mod:`.runner`) reads the change
feed, runs each transform over what moved, never past the watermark, and
writes its events so that a run **replaces** what the same transform wrote
for the same span (:mod:`.store`).

Nothing here knows what any reading or event means. The platform ships no
thresholds: a transform that needs site configuration does not run at a site
that has not declared it (:mod:`.config`).

## What a transform is given

``derive(reader, start, end, state, params)`` is called once per **chunk** (a
fixed stretch of time, a UTC day unless the transform says otherwise), in
time order, and returns ``(events, state)``:

- ``reader`` (:class:`.reader.Reader`) answers "the conformed readings of
  these channels over this span" and resolves roles to channels. It never
  reads past the watermark.
- ``state`` is whatever the transform returned for the chunk before, or None
  at the feed's start. It is how an event that spans two chunks is one event:
  the transform carries what it needs (an event still running, the last value
  seen) instead of reading backwards. It must be JSON.
- an event with ``end`` None is still running at the end of what was read.
  If that is the watermark it is written **open**; a later chunk closes it by
  returning the same start and kind with an end. The next chunk must account
  for a running event: one it does not return (closed, or still running) is
  retired, so a transform that sees it differently with more data, as another
  kind or from another start, simply returns what it now finds.

The runner saves the state at every chunk boundary. A late deposit re-derives
its own chunk from the saved state before it, and goes on only while the
state it hands forward differs from the one saved: a correction to one day
costs that day, unless it really changes what follows.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

#: The entry-point group a distribution registers its transforms under.
TRANSFORM_GROUP = "axiom.data_platform.transforms"
#: A chunk, unless the transform declares another: one UTC day.
DEFAULT_CHUNK = timedelta(days=1)


class TransformError(ValueError):
    """A transform or an event that cannot be registered or written, and why."""


class NotNow(Exception):  # noqa: N818 - a wait, not a failure
    """Raised by a transform that must not run at this moment (a site's quiet
    hours, say). The runner leaves its chunk for the next pass and records no
    failure: the transform is waiting, not broken."""


def _utc(value: Any, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise TransformError(f"{name}: an aware datetime, got {value!r}")
    return value.astimezone(UTC)


@dataclass(frozen=True)
class DerivedEvent:
    """One event a detector found: an interval, or one still running (``end`` None)."""

    start: datetime
    end: datetime | None
    kind: str
    label: str = ""
    confidence: float | None = None
    channels: tuple[str, ...] = ()
    attributes: Mapping[str, Any] = field(default_factory=dict, hash=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", _utc(self.start, "start"))
        if self.end is not None:
            object.__setattr__(self, "end", _utc(self.end, "end"))
            if self.end < self.start:
                raise TransformError(f"end {self.end.isoformat()} is before start")
        if not self.kind:
            raise TransformError("kind: an event says what it is")


Derive = Callable[..., tuple[Iterable[DerivedEvent], Any]]


@dataclass(frozen=True)
class Transform:
    """A registered transform.

    ``roles`` are the roles a site's channel map gives its channels, never a
    feed name or a schema ref, so one transform serves every source that has
    them. ``family`` is the event family its events belong to. With
    ``needs_config`` (the default) it runs only at a site that has declared
    its configuration.
    """

    name: str
    version: str
    roles: tuple[str, ...]
    family: str
    derive: Derive
    chunk: timedelta = DEFAULT_CHUNK
    needs_config: bool = True

    def __post_init__(self) -> None:
        if not self.name or not self.version:
            raise TransformError("a transform has a name and a version")
        if not self.roles:
            raise TransformError(f"{self.name}: declares the roles it reads")
        if self.chunk <= timedelta(0):
            raise TransformError(f"{self.name}: chunk must be positive")


class TransformRegistry:
    """The transforms this process may run, by name."""

    def __init__(self) -> None:
        self._by_name: dict[str, Transform] = {}

    def register(self, transform: Transform) -> Transform:
        held = self._by_name.get(transform.name)
        if held is not None and held is not transform:
            raise TransformError(f"transform {transform.name!r} is already registered")
        self._by_name[transform.name] = transform
        return transform

    def get(self, name: str) -> Transform | None:
        return self._by_name.get(name)

    def all(self) -> list[Transform]:
        return [self._by_name[n] for n in sorted(self._by_name)]


__all__ = [
    "DEFAULT_CHUNK",
    "TRANSFORM_GROUP",
    "DerivedEvent",
    "NotNow",
    "Transform",
    "TransformError",
    "TransformRegistry",
]
