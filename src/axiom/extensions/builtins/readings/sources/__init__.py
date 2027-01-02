# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``ReadingsSource`` and the source-kind registry (ADR-275 D3, spec-readings §ReadingsSource).

A readings instrument is a connector of kind ``readings``; ``params.source.kind`` names
what reads the sensor, and this registry turns that name into a :class:`ReadingsSource`.
A source knows its channels from its settings alone, and opens sessions that yield
:class:`Instant`\\ s: the sensor's own time and every channel's value. A kind declares
the flags ``instrument readings add`` offers for it and a factory taking
``(source_params, credential)``. Everything else (the claim, the journal, status,
triggers) is held once by the extension, so a new kind is one registration.

The registry is the platform's one kind registry (ADR-110 §1): a duplicate is loud,
re-registering the same entry is harmless, and an unknown kind names the known ones.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from axiom.infra.connector_registry import ConnectorRegistry, UnknownConnectorKind

if TYPE_CHECKING:
    from axiom.extensions.builtins.connector.detect import DetectResult


class ReadingsSourceError(Exception):
    """A source could not do what was asked. ``code`` classifies it; ``fix`` is the exact remedy.

    Codes: ``invalid-config``, ``unreachable``, ``timeout``, ``no-record``, ``bad-record``,
    ``channel-map``, ``channels``, ``credential-unresolved``, ``not-declared``,
    ``not-verified``, ``error``.
    """

    def __init__(self, message: str, *, code: str = "error", fix: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix


class InvalidSourceConfig(ReadingsSourceError, ValueError):
    """The declaration itself is wrong; nothing was contacted."""

    def __init__(self, message: str, *, fix: str = "", code: str = "invalid-config") -> None:
        super().__init__(message, code=code, fix=fix)


class UnknownSourceKind(UnknownConnectorKind):
    """No kind is registered under that name. Both a KeyError and a ValueError."""


class StallTimeout(Exception):
    """No instant arrived in time; the session is over."""


@dataclass(frozen=True)
class Instant:
    """One instant of a sensor: its time in seconds since the epoch, and every channel's value."""

    ts: float
    values: Mapping[str, float | int | None]


@runtime_checkable
class ReadingsSession(Protocol):
    """One connection to the sensor."""

    partial: int

    def read(self, timeout_s: float) -> Instant | None:
        """The next instant; ``None`` when the sensor ended the session. Raises
        :class:`StallTimeout` after ``timeout_s`` with nothing, and
        :class:`ReadingsSourceError` for what cannot be read."""
        ...

    def close(self) -> None:
        """From any thread; a read blocked on the sensor returns."""
        ...


@runtime_checkable
class ReadingsSource(Protocol):
    """What reads one sensor."""

    kind: str
    channels: tuple[str, ...]

    def detect(self) -> DetectResult:
        """ADR-068 detection; ``details["steps"]`` lists the rungs diagnose climbs for this kind."""
        ...

    def open(self) -> ReadingsSession:
        """A session on the sensor. Raises :class:`ReadingsSourceError` with a fix."""
        ...

    def redacted(self) -> dict[str, Any]:
        """What ``status`` may print: never a credential."""
        ...


SourceFactory = Callable[[Mapping[str, Any], Any], ReadingsSource]


@dataclass(frozen=True)
class SourceParam:
    """One parameter a kind reads from ``[params.source]``; ``add`` offers it as a flag.

    A ``multiple`` parameter is a comma-separated flag and a list in the file; a ``kind``
    of ``int`` or ``float`` is written to the file as that number when it reads as one.
    """

    name: str
    help: str
    required: bool = False
    default: str | None = None
    choices: tuple[str, ...] = ()
    multiple: bool = False
    kind: str = "str"

    def __post_init__(self) -> None:
        if not self.name or not self.name.replace("_", "").isalnum():
            raise ValueError(
                f"a reader's setting needs a name of letters, digits and _, got {self.name!r}"
            )

    def value(self, given: Any) -> Any:
        """``given`` as the file holds it: a list for a ``multiple`` parameter."""
        if self.multiple and isinstance(given, str):
            return [part.strip() for part in given.split(",") if part.strip()]
        if isinstance(given, str) and self.kind in ("int", "float"):
            try:
                return int(given) if self.kind == "int" else float(given)
            except ValueError:
                return given  # the kind's factory says what is wrong with it
        return given

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "help": self.help,
            "required": self.required,
            "default": self.default,
            "choices": list(self.choices),
            "multiple": self.multiple,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class SourceKind:
    """A registered kind: its name, its parameters and its factory."""

    kind: str
    factory: SourceFactory
    params: tuple[SourceParam, ...] = ()
    description: str = ""

    def build(self, source_params: Mapping[str, Any], credential: Any = None) -> ReadingsSource:
        """Build an instance; ``kind`` is removed from the params first."""
        params = {k: v for k, v in dict(source_params).items() if k != "kind"}
        return self.factory(params, credential)

    def validate(self, source_params: Mapping[str, Any]) -> ReadingsSource:
        """Raise :class:`InvalidSourceConfig` if these params could never work. Contacts nothing.

        A kind's factory refuses bad params at construction, so validating is building
        without a credential. Returns what was built, for its channels.
        """
        given = dict(source_params)
        missing = [p.name for p in self.params if p.required and given.get(p.name) in (None, "")]
        if missing:
            raise InvalidSourceConfig(
                f"reader {self.kind!r} needs {', '.join(missing)}",
                fix=f"set {', '.join(missing)} under [connector.params.source]",
            )
        return self.build(given, None)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "description": self.description,
            "params": [p.as_dict() for p in self.params],
        }


_KINDS: ConnectorRegistry[SourceKind] = ConnectorRegistry("reader")


def register_source_kind(kind: SourceKind, *, replace: bool = False) -> None:
    _KINDS.register(kind.kind, kind, replace=replace)


def unregister_source_kind(name: str) -> None:
    _KINDS.unregister(name)


def source_kind(name: str) -> SourceKind:
    """The registered kind, or :class:`UnknownSourceKind` naming the known ones."""
    _builtins()
    try:
        return _KINDS.get(name)
    except UnknownConnectorKind as exc:
        raise UnknownSourceKind(str(exc)) from None


def source_kinds() -> list[SourceKind]:
    """Every registered kind, sorted by name."""
    _builtins()
    return [_KINDS.get(name) for name in _KINDS.available()]


def create_source(
    kind: str, source_params: Mapping[str, Any], credential: Any = None
) -> ReadingsSource:
    """Dispatch on ``kind`` and build the source."""
    return source_kind(kind).build(source_params, credential)


def _builtins() -> None:
    """The kinds the extension ships, registered the way any other kind is."""
    from . import tcp_struct

    register_source_kind(tcp_struct.KIND)


__all__ = [
    "Instant",
    "InvalidSourceConfig",
    "ReadingsSession",
    "ReadingsSource",
    "ReadingsSourceError",
    "SourceFactory",
    "SourceKind",
    "SourceParam",
    "StallTimeout",
    "UnknownSourceKind",
    "create_source",
    "register_source_kind",
    "source_kind",
    "source_kinds",
    "unregister_source_kind",
]
