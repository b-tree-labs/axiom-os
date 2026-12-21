# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Triggers for any instrument kind: attachment, ``BaseTrigger`` and gated discovery (ADR-275 D8).

A kind names its triggers' **family**: the manifest block and entry-point group they are
declared in, the protocol a built trigger must satisfy (what it observes is the kind's:
frames for video, records for readings), and the command its fixes name. Discovery is
then the same for every kind, and behind the portfolio gate (ADR-023-A1 A1.3) before
anything is imported, because importing is already execution:

* a manifest block (``[[video_triggers]]``, ``name`` and ``factory = "pkg.mod:attr"``) of
  an extension that ships in the platform or in a portfolio distribution. Where the
  manifest lives decides it, never what the manifest says about itself;
* an entry point in the family's group (``name = "pkg.mod:attr"``) of a portfolio
  distribution.

A name declared twice fails loudly: neither copy is used, and both origins are named.
An attachment (``[[connector.params.triggers]]``) names its trigger, may set
``severity``, and may take other attachments' events with ``on`` (ADR-264); ``on`` is
the runner's and never reaches the factory, and a key that would name a recipient is
refused (ADR-238 D2).
"""

from __future__ import annotations

import importlib
import logging
import re
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, runtime_checkable

from .events import (
    DEFAULT_SENSITIVITY,
    DEFAULT_SEVERITY,
    EVENT_KINDS,
    SEVERITIES,
    TriggerEvent,
    incident_key,
    sensitivities,
)

if TYPE_CHECKING:
    from axiom.extensions.contracts import Extension

#: Attachment keys that would name who hears about an event. Refused (ADR-238 D2).
ADDRESSING_KEYS = ("recipient", "recipients", "notify", "to", "route", "routing", "endpoint")
#: Attachment keys that are the runner's and never reach the factory (ADR-264).
RUNNER_KEYS = ("on",)

log = logging.getLogger(__name__)

NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
FACTORY = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*:[A-Za-z_][A-Za-z0-9_.]*$")


def canonical(name: str) -> str:
    """PEP 503, so ``Consumer_Pkg`` and ``consumer-pkg`` are one distribution."""
    return name.lower().replace("_", "-").replace(".", "-")


class TriggerConfigError(ValueError):
    """A trigger's attachment cannot work as written. ``fix`` says what to change."""

    def __init__(self, message: str, *, fix: str = "") -> None:
        super().__init__(message)
        self.fix = fix


class UnknownTrigger(TriggerConfigError, LookupError):
    """No trigger is registered under that name; the message names the ones that are."""


class DuplicateTrigger(TriggerConfigError):
    """Two origins declare one trigger name; neither is used, and both are named."""


@dataclass(frozen=True)
class TriggerFamily:
    """One kind's triggers: where they are declared, what they are, what fixes name."""

    kind: str
    manifest_block: str
    entry_point_group: str
    protocol: type
    command: Callable[[], str]


def on_entries(config: Mapping[str, Any]) -> list[tuple[str, str | None]]:
    """``[(attachment, kind or None)]`` from a checked config's ``on``."""
    out: list[tuple[str, str | None]] = []
    for entry in config.get("on") or ():
        upstream, _, kind = str(entry).partition(":")
        out.append((upstream, kind or None))
    return out


def checked_on(name: str, value: Any) -> list[str]:
    """``on`` as a list of ``<name>`` / ``<name>:<kind>``; :class:`TriggerConfigError` if not."""
    example = (
        f'on = ["<attachment>:ended"] (an attachment on this instrument, and optionally '
        f"{'|'.join(EVENT_KINDS)})"
    )
    entries = [value] if isinstance(value, str) else value
    if not isinstance(entries, list) or not entries:
        raise TriggerConfigError(
            f"trigger {name!r}: on is {value!r}, not a list of the attachments whose events it takes",
            fix=f"write {example}, or remove on",
        )
    for entry in entries:
        if not isinstance(entry, str):
            raise TriggerConfigError(
                f"trigger {name!r}: on has {entry!r}, which is not an attachment's name",
                fix=f"write {example}",
            )
        upstream, colon, kind = entry.partition(":")
        if not upstream or (colon and kind not in EVENT_KINDS):
            raise TriggerConfigError(
                f"trigger {name!r}: on has {entry!r}; an entry is <name> or <name>:<kind>, "
                f"and a kind is one of {', '.join(EVENT_KINDS)}",
                fix=f"write {example}",
            )
    return list(entries)


def severity_of(config: Mapping[str, Any]) -> str:
    """The configured severity, ``info`` if none; :class:`TriggerConfigError` naming the choices."""
    severity = config.get("severity", DEFAULT_SEVERITY)
    if severity not in SEVERITIES:
        raise TriggerConfigError(
            f"severity {severity!r} is not one of {', '.join(SEVERITIES)}",
            fix=f'set severity = "{DEFAULT_SEVERITY}" (or warning, or critical)',
        )
    return str(severity)


def split_attachment(table: Mapping[str, Any], *, command: str) -> tuple[str, dict[str, Any]]:
    """``(name, config)`` from one ``[[connector.params.triggers]]`` table.

    The config is what the factory is given: the table without ``name``, with the
    severity checked and defaulted. A table with no name, or with a key that names a
    recipient, is refused. ``command`` is the kind's (``<cli> instrument video``), for
    the fix.
    """
    if not isinstance(table, Mapping):
        raise TriggerConfigError(
            f"a trigger attachment is a table, not {table!r}",
            fix='write it as [[connector.params.triggers]] with name = "<trigger>"',
        )
    name = table.get("name")
    if not isinstance(name, str) or not name:
        raise TriggerConfigError(
            "a trigger attachment has no name",
            fix=f'add name = "<trigger>"; `{command} list --triggers` lists them',
        )
    addressing = sorted(k for k in table if k in ADDRESSING_KEYS)
    if addressing:
        raise TriggerConfigError(
            f"trigger {name!r} names who should hear about it ({', '.join(addressing)}): a trigger never "
            "names a recipient; routing decides who is told (ADR-238 D2)",
            fix=f"remove {', '.join(addressing)} from the attachment",
        )
    config = {k: v for k, v in table.items() if k != "name"}
    config["severity"] = severity_of(config)
    if "on" in config:
        config["on"] = checked_on(name, config["on"])
    return name, {"severity": config.pop("severity"), **config}


@runtime_checkable
class TakesEvents(Protocol):
    """A trigger that takes the events of the triggers it is attached ``on`` (ADR-264).

    ``on_event`` is called on the trigger's own thread, never at the same time as
    ``observe``, with a copy of each event an upstream wrote, in order with what the
    trigger observes. What it returns is checked and journaled like what ``observe``
    returns.
    """

    def on_event(self, event: TriggerEvent) -> Iterable[TriggerEvent]: ...


class BaseTrigger:
    """A convenient base for a trigger of any kind: its config, and events the runner accepts.

    A subclass sets ``name``, ``version`` and ``description`` and implements ``observe``.
    Each kind's own base adds ``event(<what it observed>, kind, episode_id, ...)``, which
    fills in the stream and time from what was observed; :meth:`make_event` does the rest:
    the trigger's ``name@version``, the configured severity, the incident key and the
    trigger's ``sensitivity`` (ADR-267; ``internal`` unless the subclass says).
    """

    name: ClassVar[str] = ""
    version: ClassVar[str] = "0.0.0"
    description: ClassVar[str] = ""
    sensitivity: ClassVar[str] = DEFAULT_SENSITIVITY

    def __init__(self, config: Mapping[str, Any] | None = None) -> None:
        self.config = dict(config or {})
        self.severity = severity_of(self.config)

    @property
    def label(self) -> str:
        """``name@version``, as every event of this trigger names it."""
        return f"{self.name}@{self.version}"

    def make_event(
        self,
        stream: str,
        ts: str,
        kind: str,
        episode_id: str,
        *,
        score: float | None = None,
        detail: Mapping[str, Any] | None = None,
    ) -> TriggerEvent:
        return TriggerEvent(
            stream=stream,
            trigger=self.label,
            ts=ts,
            kind=kind,
            incident_key=incident_key(stream, self.label, episode_id),
            severity=self.severity,
            score=score,
            detail=dict(detail or {}),
            sensitivity=self.sensitivity,
        )

    def start(self) -> None:
        return None

    def observe(self, item: Any) -> Iterable[TriggerEvent]:
        raise NotImplementedError(f"{type(self).__name__} does not implement observe()")

    def health(self) -> dict[str, Any]:
        return {}

    def stop(self) -> None:
        return None


Factory = Callable[[Mapping[str, Any]], Any]


@dataclass(frozen=True)
class TriggerEntry:
    """A trigger that passed the gate: its name, its factory and where it came from.

    ``factory`` is ``"pkg.module:attr"`` (resolved on first use, after the gate)
    or, in tests, the callable itself.
    """

    name: str
    factory: str | Factory
    origin: str
    distribution: str | None = None

    def load(self) -> Factory:
        """The factory; :class:`TriggerConfigError` if it cannot be imported."""
        if callable(self.factory):
            return self.factory
        module, _, attr = str(self.factory).partition(":")
        try:
            found: Any = importlib.import_module(module)
            for part in attr.split("."):
                found = getattr(found, part)
        except Exception as exc:  # noqa: BLE001 - a broken package is that trigger's problem only
            raise TriggerConfigError(
                f"trigger {self.name!r} ({self.origin}) cannot be loaded from {self.factory}: "
                f"{type(exc).__name__}: {exc}",
                fix=f"reinstall the package that ships it, or detach {self.name!r}",
            ) from None
        if not callable(found):
            raise TriggerConfigError(
                f"trigger {self.name!r}: {self.factory} is not callable",
                fix="a factory is build(config) -> a trigger, or the trigger class",
            )
        return found

    def describe(self) -> dict[str, Any]:
        """``name``, ``version``, ``origin``, ``description``, read from the factory."""
        try:
            factory = self.load()
        except TriggerConfigError as exc:
            return {
                "name": self.name,
                "version": None,
                "origin": self.origin,
                "description": "",
                "state": "broken",
                "reason": str(exc),
                "sensitivity": None,
            }
        # A class says what it writes; a build() function does not until it is built.
        declared = DEFAULT_SENSITIVITY if isinstance(factory, type) else None
        return {
            "name": self.name,
            "version": getattr(factory, "version", None),
            "origin": self.origin,
            "description": getattr(factory, "description", "") or (factory.__doc__ or "").strip(),
            "state": "registered",
            "reason": None,
            "sensitivity": getattr(factory, "sensitivity", declared),
        }


@dataclass(frozen=True)
class Refusal:
    """A trigger the gate refused, or whose declaration is broken, and why."""

    name: str
    origin: str
    reason: str


@dataclass
class TriggerCatalog:
    """Every trigger of one family that may be attached, every one refused, every name
    declared twice."""

    entries: dict[str, TriggerEntry] = field(default_factory=dict)
    refused: list[Refusal] = field(default_factory=list)
    conflicts: dict[str, list[str]] = field(default_factory=dict)
    family: TriggerFamily | None = None

    def _command(self) -> str:
        return self.family.command() if self.family is not None else "instrument <kind>"

    def names(self) -> list[str]:
        return sorted(self.entries)

    def entry(self, name: str) -> TriggerEntry:
        """The entry; :class:`DuplicateTrigger` or :class:`UnknownTrigger` (naming the known ones)."""
        if name in self.conflicts:
            raise DuplicateTrigger(
                f"trigger {name!r} is declared more than once ({'; '.join(self.conflicts[name])}), so "
                "neither is used",
                fix="uninstall one of the packages, or ask its owner to rename the trigger",
            )
        if name not in self.entries:
            refused = [r for r in self.refused if r.name == name]
            why = f"; it was refused: {refused[0].reason}" if refused else ""
            known = ", ".join(self.names()) or "none"
            raise UnknownTrigger(
                f"no trigger named {name!r} is registered (known: {known}){why}",
                fix=f"`{self._command()} list --triggers` lists the triggers that can be attached",
            )
        return self.entries[name]

    def build(self, table: Mapping[str, Any]) -> tuple[str, dict[str, Any], Any]:
        """``(name, config, trigger)`` for one attachment table. Builds; does not start."""
        name, config = split_attachment(table, command=self._command())
        factory = self.entry(name).load()
        try:
            trigger = factory({k: v for k, v in config.items() if k not in RUNNER_KEYS})
        except TriggerConfigError as exc:
            raise TriggerConfigError(f"trigger {name!r}: {exc}", fix=exc.fix) from None
        except Exception as exc:  # noqa: BLE001 - a factory refusing its config says why
            raise TriggerConfigError(
                f"trigger {name!r} could not be built: {type(exc).__name__}: {exc}",
                fix=f"check the attachment's settings for {name!r}",
            ) from None
        protocol = self.family.protocol if self.family is not None else None
        if protocol is not None and not isinstance(trigger, protocol):
            raise TriggerConfigError(
                f"trigger {name!r}: its factory returned {type(trigger).__name__}, not a "
                f"{protocol.__name__}",
                fix="a factory returns an object with name, version, start, observe, health and stop",
            )
        declared = getattr(trigger, "sensitivity", DEFAULT_SENSITIVITY)
        if declared not in sensitivities():
            raise TriggerConfigError(
                f"trigger {name!r} declares sensitivity {declared!r}, which is not a class "
                f"({', '.join(sensitivities())})",
                fix=f"the package that ships {name!r} declares one of them, for example "
                '"restricted" for what a site controls by its own rules (ADR-267)',
            )
        if config.get("on") and not isinstance(trigger, TakesEvents):
            raise TriggerConfigError(
                f"trigger {name!r} is attached on {', '.join(config['on'])}, but it does not take "
                "events: it has no on_event",
                fix=f"remove on from {name!r}'s attachment",
            )
        return name, config, trigger

    def rows(self) -> list[dict[str, Any]]:
        """What ``list --triggers`` shows: registered, refused and conflicting, by name."""
        rows = [entry.describe() for entry in self.entries.values()]
        rows += [
            {
                "name": name,
                "version": None,
                "origin": "; ".join(origins),
                "description": "",
                "state": "conflict",
                "reason": "declared more than once, so neither is used",
                "sensitivity": None,
            }
            for name, origins in self.conflicts.items()
        ]
        rows += [
            {
                "name": r.name,
                "version": None,
                "origin": r.origin,
                "description": "",
                "state": "refused",
                "reason": r.reason,
                "sensitivity": None,
            }
            for r in self.refused
        ]
        return sorted(rows, key=lambda r: (r["name"], r["state"]))


# ---- checking a set of attachments ---------------------------------------------------

#: ``detail.closed_by`` of an episode the capture service closed.
CLOSED_BY = "capture"


def reason(exc: TriggerConfigError) -> str:
    """An error and its fix, as one line."""
    return f"{exc}. Fix: {exc.fix}" if exc.fix else str(exc)


def attachment_names(
    tables: Iterable[Mapping[str, Any]], *, command: str
) -> tuple[dict[str, dict[str, Any] | None], list[str]]:
    """``{name: config}`` in order. ``None`` means "keep whatever runs under this name": the
    name is attached twice, or its table does not read. Either is a problem."""
    names: dict[str, dict[str, Any] | None] = {}
    problems: list[str] = []
    for table in tables:
        try:
            name, config = split_attachment(table, command=command)
        except TriggerConfigError as exc:
            problems.append(reason(exc))
            named = table.get("name") if isinstance(table, Mapping) else None
            if isinstance(named, str) and named:
                names[named] = None  # a broken change does not detach what runs
            continue
        if name in names:
            if names[name] is not None:
                problems.append(
                    f"trigger {name!r} is attached twice; an instrument has one attachment per "
                    f"trigger. Fix: keep one [[connector.params.triggers]] table for {name!r}"
                )
            names[name] = None
            continue
        names[name] = config
    return names, problems


def cycles(edges: Mapping[str, list[str]]) -> list[list[str]]:
    """Each cycle in ``edges`` once, starting at its smallest name."""
    found: list[list[str]] = []
    seen: set[tuple[str, ...]] = set()

    def walk(node: str, path: list[str]) -> None:
        for nxt in edges.get(node, ()):
            if nxt in path:
                cycle = path[path.index(nxt) :]
                at = cycle.index(min(cycle))
                cycle = cycle[at:] + cycle[:at]
                if tuple(cycle) not in seen:
                    seen.add(tuple(cycle))
                    found.append(cycle)
            elif len(path) <= len(edges):
                walk(nxt, [*path, nxt])

    for start in sorted(edges):
        walk(start, [start])
    return found


def unworkable_on(
    names: Mapping[str, Mapping[str, Any] | None],
) -> list[tuple[tuple[str, ...], TriggerConfigError]]:
    """Every ``on`` that cannot work across these attachments, with the attachments it
    refuses: one on itself, one on an attachment not on this instrument, and every
    attachment in a cycle (each cycle once, named in order)."""
    refused: list[tuple[tuple[str, ...], TriggerConfigError]] = []
    edges: dict[str, list[str]] = {}
    for name, config in names.items():
        if config is None:
            continue
        for upstream, _ in on_entries(config):
            if upstream == name:
                refused.append(
                    (
                        (name,),
                        TriggerConfigError(
                            f"trigger {name!r} is on itself",
                            fix=f"remove {name!r} from its own on",
                        ),
                    )
                )
            elif upstream not in names:
                refused.append(
                    (
                        (name,),
                        TriggerConfigError(
                            f"trigger {name!r} is on {upstream!r}, which is not attached to this instrument",
                            fix=f"attach {upstream!r} to this instrument, or remove it from {name!r}'s on",
                        ),
                    )
                )
            elif upstream not in edges.setdefault(name, []):
                edges[name].append(upstream)
    for cycle in cycles(edges):
        path = " → ".join([*cycle, cycle[0]])
        refused.append(
            (
                tuple(cycle),
                TriggerConfigError(
                    f"triggers {', '.join(repr(n) for n in cycle)} are on each other in a cycle: "
                    f"{path} (each is on the next), so none would be given a first event",
                    fix="remove one of these from the on of the trigger before it in the cycle",
                ),
            )
        )
    return refused


def check_attachments(tables: Iterable[Mapping[str, Any]], catalog: TriggerCatalog) -> list[str]:
    """Every reason these attachments cannot run, each with its fix; ``[]`` if they all build.

    Builds each trigger (that is what checks its config) and starts none.
    """
    errors: list[str] = []
    names, problems = attachment_names(tables, command=catalog._command())
    errors += problems
    for name, config in names.items():
        if config is None:
            continue
        try:
            catalog.build({"name": name, **config})
        except TriggerConfigError as exc:
            errors.append(reason(exc))
    errors += [reason(exc) for _, exc in unworkable_on(names)]
    return errors


def closing(started: TriggerEvent, why: str, *, at: str) -> TriggerEvent:
    """The ``ended`` the capture service writes for an episode its trigger cannot close."""
    return TriggerEvent(
        stream=started.stream,
        trigger=started.trigger,
        ts=at,
        kind="ended",
        incident_key=started.incident_key,
        severity=started.severity,
        detail={"reason": why, "closed_by": CLOSED_BY, "started": started.ts},
        sensitivity=started.sensitivity,
    )


def close_open_episodes(
    stream: str,
    state_dir: Path,
    *,
    why: str,
    at: str,
    state: Any,
    append: Callable[[TriggerEvent, Path], None],
) -> list[TriggerEvent]:
    """Write ``ended`` for every episode left open on disk for ``stream``, and forget them.

    ``state`` is the kind's state (its open episodes); ``append`` journals an event.
    """
    closed = []
    for row in state.read_open_episodes(stream, Path(state_dir)).values():
        try:
            started = TriggerEvent.from_dict(row)
        except ValueError:
            continue
        ended = closing(started, why, at=at)
        append(ended, Path(state_dir))
        closed.append(ended)
    state.write_open_episodes(stream, {}, Path(state_dir))
    return closed


NOT_PORTFOLIO = (
    "not shipped by the platform or a portfolio distribution, and importing is already execution "
    "(ADR-023-A1 A1.3): package it in a distribution that declares axiom.portfolio_member"
)


def builtins_dir() -> Path:
    """Where the platform's own extensions live: a manifest here is platform code."""
    return Path(__file__).resolve().parents[2]


def discover_triggers(
    family: TriggerFamily,
    *,
    extensions: Iterable[Extension] | None = None,
    entry_points: Iterable[Any] | None = None,
    allow: Iterable[str] | None = None,
    packages: Mapping[str, list[str]] | None = None,
    builtins: Path | None = None,
    catalog_type: type[TriggerCatalog] = TriggerCatalog,
) -> TriggerCatalog:
    """Scan manifests and entry points for ``family``, gate them, and catalogue what passed.

    ``extensions`` defaults to every discovered extension, ``entry_points`` to the
    family's group, ``allow`` to the portfolio distributions, ``packages`` to
    ``importlib.metadata.packages_distributions()`` and ``builtins`` to the platform's
    builtins directory; tests pass them.
    """
    if allow is None:
        from axiom.extensions.builtins.data_platform.conformance.discovery import (
            portfolio_distributions,
        )

        allowed = portfolio_distributions()
    else:
        allowed = frozenset(canonical(a) for a in allow)
    trusted_root = (builtins or builtins_dir()).resolve()
    found: list[TriggerEntry] = []
    refused: list[Refusal] = []
    for ext in _extensions(family) if extensions is None else extensions:
        entries, refusals = _from_manifest(family, ext, allowed, packages, trusted_root)
        found += entries
        refused += refusals
    for ep in _entry_points(family) if entry_points is None else entry_points:
        dist = canonical(getattr(getattr(ep, "dist", None), "name", "") or "")
        origin = f"entry point from {dist or '<unknown distribution>'}"
        if not dist or dist not in allowed:
            refused.append(_refuse(family, ep.name, origin, NOT_PORTFOLIO))
            continue
        if not FACTORY.match(str(getattr(ep, "value", ""))):
            refused.append(
                _refuse(family, ep.name, origin, f"its value {ep.value!r} is not pkg.module:attr")
            )
            continue
        found.append(TriggerEntry(ep.name, ep.value, origin, distribution=dist))
    return _catalogue(family, found, refused, catalog_type)


def _refuse(family: TriggerFamily, name: str, origin: str, reason: str) -> Refusal:
    log.warning("refusing %s trigger %r from %s: %s", family.kind, name, origin, reason)
    return Refusal(name, origin, reason)


def _catalogue(
    family: TriggerFamily,
    found: list[TriggerEntry],
    refused: list[Refusal],
    catalog_type: type[TriggerCatalog],
) -> TriggerCatalog:
    by_name: dict[str, list[TriggerEntry]] = {}
    for entry in found:
        by_name.setdefault(entry.name, []).append(entry)
    entries = {n: e[0] for n, e in by_name.items() if len(e) == 1}
    conflicts = {n: [x.origin for x in e] for n, e in by_name.items() if len(e) > 1}
    for name, origins in conflicts.items():
        log.error(
            "%s trigger %r is declared more than once (%s); neither is used",
            family.kind,
            name,
            "; ".join(origins),
        )
    return catalog_type(entries=entries, refused=refused, conflicts=conflicts, family=family)


def _extensions(family: TriggerFamily) -> list[Extension]:
    from axiom.extensions.discovery import discover_extensions

    try:
        return discover_extensions()
    except Exception as exc:  # noqa: BLE001 - discovery never takes capture down
        log.warning("%s triggers: extension discovery failed: %s", family.kind, exc)
        return []


def _entry_points(family: TriggerFamily) -> list[Any]:
    from importlib.metadata import entry_points

    try:
        return list(entry_points(group=family.entry_point_group))
    except Exception as exc:  # noqa: BLE001
        log.warning("%s triggers: entry-point lookup failed: %s", family.kind, exc)
        return []


def _source_package(root: Path) -> str | None:
    """``<pkg>`` for an extension at ``.../<pkg>/extensions/builtins/<name>``, else ``None``.

    A project or user extension directory is not inside any package, so no
    distribution vouches for it.
    """
    parts = root.parts
    if len(parts) >= 4 and parts[-2] == "builtins" and parts[-3] == "extensions":
        return parts[-4]
    return None


def _distribution_of(root: Path, packages: Mapping[str, list[str]] | None) -> str | None:
    """The distribution that ships an installed package's extension, from where it lives."""
    package = _source_package(root)
    if package is None:
        return None
    if packages is None:
        from importlib.metadata import packages_distributions

        packages = packages_distributions()
    dists = packages.get(package) or []
    return canonical(dists[0]) if dists else None


def _from_manifest(
    family: TriggerFamily,
    ext: Extension,
    allowed: frozenset[str],
    packages: Mapping[str, list[str]] | None,
    trusted_root: Path,
) -> tuple[list[TriggerEntry], list[Refusal]]:
    path = Path(ext.root) / "axiom-extension.toml"
    try:
        blocks = tomllib.loads(path.read_text(encoding="utf-8")).get(family.manifest_block) or []
    except (OSError, tomllib.TOMLDecodeError):
        return [], []
    if not blocks:
        return [], []
    root = Path(ext.root).resolve()
    origin = f"extension {ext.name}"
    distribution: str | None = None
    if root.parent == trusted_root:
        trusted, origin = True, "builtin"
    else:
        distribution = _distribution_of(root, packages)
        trusted = bool(distribution and distribution in allowed)
        if distribution:
            origin = f"extension {ext.name} ({distribution})"
    entries: list[TriggerEntry] = []
    refusals: list[Refusal] = []
    for block in blocks if isinstance(blocks, list) else [blocks]:
        name = str(block.get("name") or "") if isinstance(block, Mapping) else ""
        if not trusted:
            refusals.append(_refuse(family, name or "<unnamed>", origin, NOT_PORTFOLIO))
            continue
        factory = block.get("factory") if isinstance(block, Mapping) else None
        if not NAME.match(name):
            refusals.append(
                _refuse(
                    family,
                    name or "<unnamed>",
                    origin,
                    "a trigger's name is lowercase letters, digits, - and _",
                )
            )
        elif not isinstance(factory, str) or not FACTORY.match(factory):
            refusals.append(
                _refuse(family, name, origin, 'its block needs factory = "pkg.module:attr"')
            )
        else:
            entries.append(TriggerEntry(name, factory, origin, distribution=distribution))
    return entries, refusals


__all__ = [
    "ADDRESSING_KEYS",
    "CLOSED_BY",
    "attachment_names",
    "check_attachments",
    "close_open_episodes",
    "closing",
    "cycles",
    "reason",
    "unworkable_on",
    "BaseTrigger",
    "DuplicateTrigger",
    "FACTORY",
    "Factory",
    "NAME",
    "NOT_PORTFOLIO",
    "RUNNER_KEYS",
    "Refusal",
    "TakesEvents",
    "TriggerCatalog",
    "TriggerConfigError",
    "TriggerEntry",
    "TriggerFamily",
    "UnknownTrigger",
    "builtins_dir",
    "canonical",
    "checked_on",
    "discover_triggers",
    "on_entries",
    "severity_of",
    "split_attachment",
]
