# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Event families: registered, owned and scoped, and retired, never deleted (ADR-20261204-1923).

A **family** is one source of timeline events plus a mapping of its kinds to the five display
roles (:mod:`.timeline_events`). A chart lays at most two over its time axis; the node keeps any
number, in one registry, so a layer menu, chat or a query looks them up in one place.

**Identity** (D1). An id is ``<owner>.<name>``, lower case, and never changes; its ``title`` may.
An id is never reused: a retired family keeps its id for good, so an old link can never pick up
another family's events.

**Origins** (D2). An ``extension`` family is declared in its extension's manifest::

    [[timeline_events.families]]
    id = "<extension>.<name>"
    title = "<what a reader calls it>"
    source = "<extension>.<gold view>"
    visibility = "shown"                # or "hidden"
    [timeline_events.families.roles]   # kind -> role
    "<kind>" = "steady"
    [timeline_events.families.notes]   # optional, kind -> one sentence for hover
    [timeline_events.families.labels]  # optional, kind -> the label a reader sees
    [timeline_events.families.confers] # optional, kind -> "bad" or "suspect": the verdict the
                                       # readings inside an event of that kind are read with

and changes only with a release of that extension. A ``site`` family is declared in the site's
config beside its chart groups (the same table in a role-group TOML), its id owned by the site,
and registered on the node when that config is registered. The same id declared twice is refused,
naming the first origin.

**Scope and visibility** (D3). ``scope`` says where its events may apply: ``site`` (absent: any
site, for an extension family; the declaring site, for a site family), and optionally ``feeds``,
``channels`` and ``groups``. ``shown`` families are offered in layer menus; ``hidden`` ones are
resolvable by id and offered nowhere.

**Lifecycle and the door** (D4, D5). A family is ``active`` or ``retired``; there is no delete.
Every change to a site family (create, update, retire, reactivate) goes through
:func:`change_site_family`, which needs the site admin role, keeps the previous mapping in the
family's history, and records the change on the node's audit trail
(:mod:`axiom.infra.audit_trail`, the chain every admin write lands on). An extension family
refuses every edit, naming its extension.

**Where it lives** (D6). Site families are kept in ``<state>/charts/event_families.json``;
extension families are read from installed manifests on each load and merged in first, so one
lookup answers for both.
"""

from __future__ import annotations

import logging
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .timeline_events import ROLES, UNMAPPED_ROLE

log = logging.getLogger("axi.charts.event_families")

ORIGINS = ("extension", "site")
VISIBILITIES = ("shown", "hidden")
STATES = ("active", "retired")
#: What the one door does. There is no delete (D4).
ACTIONS = ("create", "update", "retire", "reactivate")
#: What an update may change; identity, origin and lifecycle are not among them.
EDITABLE = ("title", "source", "roles", "notes", "labels", "confers", "scope", "visibility")
#: The verdicts an event kind may confer on the readings inside it (ADR-20261207-1924 A2).
CONFERRED = ("bad", "suspect")
#: The role a person needs to change a site family.
ADMIN_ROLE = "site-admin"
#: The owner of the families the platform itself declares (``axiom.<name>``), read from
#: ``axiom_event_families.toml`` beside this module rather than from an extension's manifest.
CORE_OWNER = "axiom"
CORE_FILE = "axiom_event_families.toml"
#: Where the node keeps its site families, under the state directory.
REGISTRY_FILE = ("charts", "event_families.json")
#: The skill name the audit trail records a change under.
AUDIT_SKILL = "charts.event_family"

_ID = re.compile(r"^(?P<owner>[a-z0-9][a-z0-9_-]*)\.(?P<name>[a-z0-9][a-z0-9_]*)$")


class FamilyError(ValueError):
    """A family declaration, or a change to one, that cannot be accepted, and why."""


def _strings(raw: Any, where: str) -> tuple[str, ...]:
    if raw in (None, ""):
        return ()
    if isinstance(raw, str):
        return (raw,)
    if not isinstance(raw, Sequence) or not all(isinstance(x, str) for x in raw):
        raise FamilyError(f"{where}: a list of names")
    return tuple(raw)


def _kind_map(raw: Any, where: str) -> dict[str, str]:
    if raw in (None, ""):
        return {}
    if not isinstance(raw, Mapping):
        raise FamilyError(f"{where}: a table of kind = text")
    return {str(k): str(v) for k, v in raw.items()}


@dataclass(frozen=True)
class FamilyScope:
    """Where a family's events may apply. ``site`` None is any site."""

    site: str | None = None
    feeds: tuple[str, ...] = ()
    channels: tuple[str, ...] = ()
    groups: tuple[str, ...] = ()

    def matches(self, site: str, group: str | None = None) -> bool:
        if self.site is not None and self.site != site:
            return False
        return not self.groups or group is None or group in self.groups

    def applies_to(self, feeds: Sequence[str] = (), channels: Sequence[str] = ()) -> bool:
        """Whether its events may apply to a chart of these feeds and channels. A scope that
        names feeds (or channels) applies only where the chart draws one of them; a chart that
        names none is not ruled out."""
        if self.feeds and feeds and not set(self.feeds) & set(feeds):
            return False
        return not (self.channels and channels and not set(self.channels) & set(channels))

    def as_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.site is not None:
            out["site"] = self.site
        for key in ("feeds", "channels", "groups"):
            if getattr(self, key):
                out[key] = list(getattr(self, key))
        return out

    @classmethod
    def from_mapping(cls, raw: Any, where: str) -> FamilyScope:
        if raw in (None, ""):
            return cls()
        if not isinstance(raw, Mapping):
            raise FamilyError(f"{where}.scope: a table of site, feeds, channels, groups")
        site = raw.get("site")
        return cls(site=str(site) if site else None, feeds=_strings(raw.get("feeds"), f"{where}.scope.feeds"),
                   channels=_strings(raw.get("channels"), f"{where}.scope.channels"),
                   groups=_strings(raw.get("groups"), f"{where}.scope.groups"))


@dataclass(frozen=True)
class EventFamily:
    """One family: a source and the mapping of its kinds, with an owner, a scope and a lifecycle."""

    id: str
    origin: str
    owner: str
    title: str
    source: str
    roles: Mapping[str, str] = field(default_factory=dict, hash=False)
    notes: Mapping[str, str] = field(default_factory=dict, hash=False)
    labels: Mapping[str, str] = field(default_factory=dict, hash=False)
    #: kind -> the verdict readings inside such an event are read with; an undeclared kind confers none.
    confers: Mapping[str, str] = field(default_factory=dict, hash=False)
    scope: FamilyScope = field(default_factory=FamilyScope)
    visibility: str = "shown"
    state: str = "active"
    retired_at: str | None = None
    retired_by: str | None = None

    def __post_init__(self) -> None:
        where = f"event family {self.id or '?'}"
        m = _ID.match(str(self.id or ""))
        if not m:
            raise FamilyError(f"{where}: id is <owner>.<name>, lower case letters, digits and _ "
                              "(the owner may also use -)")
        if m.group("owner") != self.owner:
            raise FamilyError(f"{where}: its id must start with its owner, {self.owner}")
        if self.origin not in ORIGINS:
            raise FamilyError(f"{where}: origin is one of {', '.join(ORIGINS)}")
        if not str(self.title or "").strip():
            raise FamilyError(f"{where}: title, what a reader calls it")
        if not str(self.source or "").strip():
            raise FamilyError(f"{where}: source, the gold view (<extension>.<view>) its events come from")
        bad = {k: v for k, v in self.roles.items() if v not in ROLES}
        if bad:
            raise FamilyError(f"{where}: " + "; ".join(f"kind {k} is mapped to {v!r}, which is not a role"
                                                       for k, v in bad.items())
                              + f" (the roles are {', '.join(ROLES)})")
        odd = {k: v for k, v in self.confers.items() if v not in CONFERRED}
        if odd:
            raise FamilyError(f"{where}: " + "; ".join(f"kind {k} confers {v!r}" for k, v in odd.items())
                              + f" (a kind confers one of {', '.join(CONFERRED)})")
        if self.visibility not in VISIBILITIES:
            raise FamilyError(f"{where}: visibility is one of {', '.join(VISIBILITIES)}")
        if self.state not in STATES:
            raise FamilyError(f"{where}: state is one of {', '.join(STATES)}")
        if self.origin == "site" and self.scope.site not in (None, self.owner):
            raise FamilyError(f"{where}: a site family applies to its own site, {self.owner}")
        if self.origin == "site" and self.scope.site is None:
            object.__setattr__(self, "scope", replace(self.scope, site=self.owner))
        for name in ("roles", "notes", "labels", "confers"):
            object.__setattr__(self, name, dict(getattr(self, name)))

    @property
    def name(self) -> str:
        return self.id.partition(".")[2]

    def role_of(self, kind: str) -> str:
        """The role ``kind`` is drawn as: its mapping, else ``notable`` (never hidden)."""
        return self.roles.get(kind, UNMAPPED_ROLE)

    def label_of(self, kind: str) -> str:
        """What a reader sees for ``kind``: the mapping's label for a mapped kind, else its raw name."""
        return self.labels.get(kind) or kind if kind in self.roles else kind

    def note_of(self, kind: str) -> str | None:
        return self.notes.get(kind) or None

    def origin_words(self) -> str:
        if self.origin == "extension" and self.owner == CORE_OWNER:
            return "Axiom itself"
        return f"the extension {self.owner}" if self.origin == "extension" else f"the site config of {self.owner}"

    def as_mapping(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "origin": self.origin, "owner": self.owner, "title": self.title,
                               "source": self.source, "roles": dict(self.roles), "notes": dict(self.notes),
                               "labels": dict(self.labels), "scope": self.scope.as_mapping(),
                               "visibility": self.visibility, "state": self.state}
        if self.confers:
            out["confers"] = dict(self.confers)
        if self.state == "retired":
            out.update(retired_at=self.retired_at, retired_by=self.retired_by)
        return out

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any], *, origin: str, owner: str) -> EventFamily:
        if not isinstance(raw, Mapping):
            raise FamilyError("an event family is a table: id, title, source, roles")
        fid = str(raw.get("id") or "")
        where = f"event family {fid or '?'}"
        return cls(id=fid, origin=origin, owner=owner, title=str(raw.get("title") or ""),
                   source=str(raw.get("source") or ""), roles=_kind_map(raw.get("roles"), f"{where}.roles"),
                   notes=_kind_map(raw.get("notes"), f"{where}.notes"),
                   labels=_kind_map(raw.get("labels"), f"{where}.labels"),
                   confers=_kind_map(raw.get("confers"), f"{where}.confers"),
                   scope=FamilyScope.from_mapping(raw.get("scope"), where),
                   visibility=str(raw.get("visibility") or "shown"), state=str(raw.get("state") or "active"),
                   retired_at=raw.get("retired_at"), retired_by=raw.get("retired_by"))


# ---------------------------------------------------------------------------
# Declarations.
# ---------------------------------------------------------------------------


def _declared(raw: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """``[[timeline_events.families]]`` entries, or the keyed form ``[timeline_events.families.<name>]``."""
    got = (raw.get("timeline_events") or {}).get("families") if isinstance(raw.get("timeline_events"), Mapping) \
        else None
    if got is None:
        return []
    if isinstance(got, Mapping):
        return [{"id": k if "." in k else "", **dict(v)} if isinstance(v, Mapping) else v for k, v in got.items()]
    if not isinstance(got, list):
        raise FamilyError("timeline_events.families: a list of family tables")
    return list(got)


def parse_manifest_families(manifest: Mapping[str, Any], *, extension: str) -> list[EventFamily]:
    """The families an extension's manifest declares; each id must be ``<extension>.<name>``."""
    return [EventFamily.from_mapping(raw, origin="extension", owner=extension) for raw in _declared(manifest)]


def parse_site_families(raw_config: Mapping[str, Any], *, site: str) -> list[EventFamily]:
    """The families a site's config declares beside its chart groups; each id must be ``<site>.<name>``."""
    return [EventFamily.from_mapping(raw, origin="site", owner=site) for raw in _declared(raw_config)]


def core_families() -> list[EventFamily]:
    """The families Axiom itself owns (``axiom.<name>``), declared in ``axiom_event_families.toml``."""
    manifest = tomllib.loads((Path(__file__).resolve().parent / CORE_FILE).read_text(encoding="utf-8"))
    return parse_manifest_families(manifest, extension=CORE_OWNER)


def extension_families(search_dirs: Iterable[Path] = ()) -> list[EventFamily]:
    """Axiom's own families, then every family the installed extensions declare.

    One broken manifest does not hide the rest; the platform's own come first, so an extension can
    never take an ``axiom.`` id (the registry refuses the second declaration, naming the first).
    """
    from axiom.extensions.discovery import discover_extensions

    out: list[EventFamily] = list(core_families())
    for ext in discover_extensions(*search_dirs):
        try:
            manifest = tomllib.loads(ext.manifest_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        if "timeline_events" not in manifest:
            continue
        try:
            out.extend(parse_manifest_families(manifest, extension=ext.name))
        except FamilyError as exc:
            log.warning("event families of extension %s not registered: %s", ext.name, exc)
    return out


# ---------------------------------------------------------------------------
# The registry.
# ---------------------------------------------------------------------------


class Registry:
    """Every family the node knows, by id, in the order they were added."""

    def __init__(self) -> None:
        self._families: dict[str, EventFamily] = {}

    def add(self, family: EventFamily) -> None:
        first = self._families.get(family.id)
        if first is not None:
            raise FamilyError(f"event family {family.id} is already declared by {first.origin_words()}; "
                              f"{family.origin_words()} cannot declare it again (an id is never reused)")
        self._families[family.id] = family

    def get(self, family_id: str) -> EventFamily | None:
        return self._families.get(str(family_id))

    def all(self) -> list[EventFamily]:
        return list(self._families.values())

    def offered(self, site: str, group: str | None = None) -> list[EventFamily]:
        """What a layer menu offers: shown, active families whose scope matches, by id."""
        return sorted((f for f in self._families.values()
                       if f.visibility == "shown" and f.state == "active" and f.scope.matches(site, group)),
                      key=lambda f: f.id)


def _path(state_dir: Path) -> Path:
    return Path(state_dir).joinpath(*REGISTRY_FILE)


def _read(state_dir: Path | None) -> dict[str, Any]:
    if state_dir is None:
        return {"families": {}, "history": {}}
    path = _path(state_dir)
    if not path.is_file():
        return {"families": {}, "history": {}}
    from axiom.infra.state import locked_read

    doc = locked_read(path) or {}
    return {"families": dict(doc.get("families") or {}), "history": dict(doc.get("history") or {})}


def _site_records(doc: Mapping[str, Any]) -> list[EventFamily]:
    out = []
    for fid, raw in (doc.get("families") or {}).items():
        try:
            out.append(EventFamily.from_mapping(raw, origin="site", owner=str(raw.get("owner") or "")))
        except FamilyError as exc:
            log.warning("site event family %s not loaded: %s", fid, exc)
    return out


def load(state_dir: Path | None, *, extensions: Iterable[EventFamily] | None = None,
         declared: Iterable[EventFamily] = ()) -> Registry:
    """The node's registry: extension families first, then the site families kept in ``state_dir``.

    ``declared`` adds site families a config names that are not kept yet (a group built before
    its config is registered); one the registry already holds is the registry's.
    """
    reg = Registry()
    for fam in extension_families() if extensions is None else extensions:
        try:
            reg.add(fam)
        except FamilyError as exc:
            log.warning("%s", exc)
    for fam in _site_records(_read(state_dir)):
        try:
            reg.add(fam)
        except FamilyError as exc:
            log.warning("%s", exc)
    for fam in declared:
        if reg.get(fam.id) is None:
            reg.add(fam)
    return reg


def history(state_dir: Path, family_id: str) -> list[dict[str, Any]]:
    """Every change made to a site family through the door: ``{at, by, action, old, new}``."""
    return list(_read(state_dir)["history"].get(family_id) or [])


def _audit(state_dir: Path, *, family_id: str, action: str, principal: str, site: str | None,
           old: Any, new: Any) -> None:
    """One record on the node's audit chain, as every admin write leaves (never fails the change)."""
    from axiom.infra import audit_trail

    try:
        audit_trail.note_change(kind="event-family", subject=family_id, old=old, new=new)
        audit_trail.record_invocation(
            state_dir=Path(state_dir), skill=AUDIT_SKILL, params={"id": family_id, "action": action},
            principal=principal or audit_trail.DEFAULT_PRINCIPAL, site=site, outcome="ok", errors_count=0,
            change=audit_trail.take_change(),
        )
    except Exception as exc:  # noqa: BLE001 - the audit never fails the change it records
        log.warning("event family %s: audit write failed: %s", family_id, exc)


def _write(state_dir: Path, fam: EventFamily, *, action: str, principal: str, old: EventFamily | None,
           now: datetime) -> None:
    from axiom.infra.state import LockedJsonFile

    path = _path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"at": now.astimezone(UTC).isoformat(), "by": principal, "action": action,
             "old": old.as_mapping() if old else None, "new": fam.as_mapping()}
    with LockedJsonFile(path, exclusive=True) as f:
        doc = f.read() or {}
        families, hist = dict(doc.get("families") or {}), dict(doc.get("history") or {})
        families[fam.id] = fam.as_mapping()
        hist[fam.id] = [*(hist.get(fam.id) or []), entry]
        f.write({"families": families, "history": hist})
    _audit(state_dir, family_id=fam.id, action=action, principal=principal, site=fam.scope.site,
           old=entry["old"], new=entry["new"])


def declare_site_families(families: Iterable[EventFamily], state_dir: Path, *,
                          extensions: Iterable[EventFamily] | None = None, principal: str = "",
                          now: datetime | None = None) -> list[str]:
    """Keep the families a site's config declares; the ids newly registered.

    Registering the config is the site's own act, so a declared family is created on the node and
    recorded as such. One the registry already holds from that site is left as it is: its later
    changes went through the door, and a retired family stays retired (its id is never reused).
    An id another origin holds is refused, naming it, and nothing is kept.
    """
    families = list(families)
    reg = load(state_dir, extensions=extensions)
    fresh = []
    for fam in families:
        if fam.origin != "site":
            raise FamilyError(f"event family {fam.id}: only a site family is declared by a site's config")
        held = reg.get(fam.id)
        if held is None:
            fresh.append(fam)
        elif not (held.origin == "site" and held.owner == fam.owner):
            raise FamilyError(f"event family {fam.id} is already declared by {held.origin_words()}; "
                              f"{fam.origin_words()} cannot declare it again (an id is never reused)")
    when = now or datetime.now(UTC)
    for fam in fresh:
        _write(state_dir, fam, action="create", principal=principal, old=None, now=when)
    return [f.id for f in fresh]


def change_site_family(state_dir: Path, family_id: str, *, action: str, principal: str, roles: Iterable[str],
                       fields: Mapping[str, Any] | None = None, extensions: Iterable[EventFamily] | None = None,
                       now: datetime | None = None) -> EventFamily:
    """The one door for a change to a site family: create, update, retire or reactivate.

    Needs the site admin role (``roles`` are the caller's, as the session or key states them).
    Refuses an extension family, naming its extension, and any change that would leave the family
    invalid (an id not its site's, a kind mapped outside the five roles). Keeps the previous
    record in the family's history and writes one record on the audit trail.
    """
    from axiom.governance.roles import canonical_roles

    if action not in ACTIONS:
        raise FamilyError(f"{action!r} is not a change a family takes: one of {', '.join(ACTIONS)} "
                          "(a family is retired, never deleted)")
    if ADMIN_ROLE not in canonical_roles(list(roles or ())):
        raise PermissionError(f"changing an event family needs the {ADMIN_ROLE} role")
    fields = dict(fields or {})
    reg = load(state_dir, extensions=extensions)
    held = reg.get(family_id)
    when = (now or datetime.now(UTC)).astimezone(UTC)
    if action == "create":
        if held is not None:
            raise FamilyError(f"event family {family_id} is already declared by {held.origin_words()} "
                              "(an id is never reused)")
        m = _ID.match(str(family_id))
        if not m:
            raise FamilyError(f"event family {family_id}: id is <site>.<name>, lower case")
        fam = EventFamily.from_mapping({**fields, "id": family_id}, origin="site", owner=m.group("owner"))
        _write(state_dir, fam, action=action, principal=principal, old=None, now=when)
        return fam
    if held is None:
        raise FamilyError(f"no event family {family_id!r} on this node")
    if held.origin == "extension":
        raise FamilyError(f"event family {family_id} belongs to the extension {held.owner}; it changes only "
                          f"with a release of {held.owner}")
    if action == "update":
        unknown = sorted(set(fields) - set(EDITABLE))
        if unknown:
            raise FamilyError(f"an update changes only {', '.join(EDITABLE)}; not {', '.join(unknown)}")
        merged = {**held.as_mapping(), **fields}
        fam = EventFamily.from_mapping(merged, origin="site", owner=held.owner)
    elif action == "retire":
        if held.state == "retired":
            return held
        fam = replace(held, state="retired", retired_at=when.isoformat(), retired_by=principal)
    else:
        fam = replace(held, state="active", retired_at=None, retired_by=None)
    _write(state_dir, fam, action=action, principal=principal, old=held, now=when)
    return fam


def layers_payload(registry: Registry, *, site: str, group: str | None, default: Sequence[str],
                   cap: int, feeds: Sequence[str] = (), channels: Sequence[str] = (),
                   can_read: Any = None) -> dict[str, Any]:
    """A chart's ``event_layers``: the cap, its defaults still active, and what may be added.

    The one account of a chart's layers, for a group on the Charts page and for a chart in a
    chat answer. ``available`` lists the shown, active families whose scope matches the site (and
    the group, and the chart's ``feeds`` and ``channels`` where it names them), each ``{id, title,
    label, origin, state, roles, shown}``: ``label`` is what a reader calls it (its title),
    ``roles`` the display roles its kinds are drawn as, ``shown`` whether it is on by default.
    ``can_read(family)`` leaves out a family whose events this reader may not read. The list is
    cut to what fits :data:`~axiom.extensions.builtins.scidisplay.figure_facts.LAYERS_MAX_BYTES`.
    """
    from axiom.extensions.builtins.scidisplay.figure_facts import LAYERS_MAX_BYTES, MAX_WORDS, size_of

    offered = [f for f in registry.offered(site, group)
               if f.scope.applies_to(feeds, channels) and (can_read is None or can_read(f))]
    live = {f.id for f in offered}
    on = [fid for fid in default if fid in live][:cap]
    out: dict[str, Any] = {"max": cap, "default": on, "available": []}
    for f in sorted(offered, key=lambda f: (f.id not in on, f.id)):
        title = f.title[:MAX_WORDS]
        one = {"id": f.id, "title": title, "label": title, "origin": f.origin, "state": f.state,
               "roles": sorted(set(f.roles.values())), "shown": f.id in on}
        if size_of({**out, "available": [*out["available"], one]}) > LAYERS_MAX_BYTES:
            break
        out["available"].append(one)
    out["available"].sort(key=lambda a: a["id"])
    return out


__all__ = [
    "ACTIONS", "ADMIN_ROLE", "EDITABLE", "ORIGINS", "STATES", "VISIBILITIES", "EventFamily", "FamilyError",
    "FamilyScope", "Registry", "change_site_family", "declare_site_families", "extension_families", "history",
    "layers_payload", "load", "parse_manifest_families", "parse_site_families",
]
