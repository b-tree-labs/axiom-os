# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Timeline events: what a system was doing over a stretch of time, on every time chart.

ADR-20261204-1902. Axiom owns the record, the source contract, the five display roles and the
read; a domain brings only **families** (:mod:`.event_families`): a source plus a mapping of its
kinds to roles. Nothing here knows what any kind means.

**The record** (D1, :class:`TimelineEvent`) is an observation that something held over a span or
happened at an instant: ``start`` and ``end`` in UTC (``end`` None is an instant; an interval
still running has ``end`` None and ``open`` true), a ``scope`` (a site, and optionally feeds,
channels or a chart group), the domain's ``kind``, the display ``role`` it maps to, a ``label``,
an optional ``confidence`` (None is "not stated", which is not 1), the ``source`` and that
source's own row id, an optional ``basis`` and ``attributes`` carried through for hover.

**The source contract** (D2, :data:`CONTRACT`): a source is a gold view with these columns, each
of a usable type. :func:`check_contract` refuses a relation that lacks one, naming the column.
Within one family, events of one scope do not overlap (:func:`overlaps`, :func:`check_no_overlap`),
so a ribbon row is one band at a time; a read that finds an overlap says so and drops nothing.

**The read** (:func:`read_events`, the verb ``charts.events``): a site, a window and at most
:data:`MAX_LAYERS` family ids give one JSON document, ``{families, items, refused}``. A family's
source is either one registered in-process (:func:`register_source`, how a test or a built-in
derived source answers) or a gold view, read through the gold door (``data.describe`` to check
the contract, then ``data.table`` bound to the site) as the reader, never through a connection
of its own.

The drawing is gated by the release flag :data:`FLAG` (ADR-210), declared in this extension's
manifest; the verb and the group's ``event_layers`` answer whatever the flag says.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .event_families import EventFamily, Registry

log = logging.getLogger("axi.charts.timeline_events")

#: The five display roles (D3). Closed: a sixth is argued for in an ADR.
ROLES = ("steady", "transition", "notable", "fault", "off")
#: The role of a kind its family does not map: drawn, never hidden.
UNMAPPED_ROLE = "notable"
#: How many families a chart applies at once (D5). A constant to revisit, not a registry property.
MAX_LAYERS = 2
#: The release flag that gates drawing the events in the frontend (ADR-210).
FLAG = "chart_timeline_events"
#: The verb that answers a chart's events.
VERB = "charts.events"
#: Rows one family's read takes at most from a gold view, per stretch asked.
READ_LIMIT = 5_000
CAP_REASON = (f"a chart applies at most {MAX_LAYERS} event families at a time; "
              "remove one to add another")


class EventError(ValueError):
    """An event, a request or a source that cannot be answered, and why."""


class ContractRefused(EventError):
    """A relation that does not meet the timeline-events contract; the message names the column."""


# ---------------------------------------------------------------------------
# D1: the record.
# ---------------------------------------------------------------------------


def _utc(value: Any, name: str) -> datetime:
    """An instant as UTC. A stamp with no offset is refused: its zone is not known here."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            raise EventError(f"{name}: {value!r} is not an ISO 8601 instant") from None
    if not isinstance(value, datetime):
        raise EventError(f"{name}: an instant, not {type(value).__name__}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise EventError(f"{name}: {value.isoformat()} has no offset; give the instant with its offset "
                         "(for example ...Z)")
    return value.astimezone(UTC)


#: A link an event's details may be: a page of this app (``#/...``, ``/...``) or of the web.
_HREF = re.compile(r"^(#/|/(?!/)|https?://)\S*$", re.IGNORECASE)
#: A served verb's name: ``<extension>.<verb>``.
_VERB = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+$")


def details_of(raw: Any) -> dict[str, Any] | None:
    """An event's ``details`` as the record keeps it, or None when its family gave none.

    A reference a page can open, opaque to the platform: ``{href, label?}`` (a link) or ``{verb,
    params?, label?}`` (a served verb to call with those parameters). Anything else is refused:
    another key, a link that is not a page of this app or of the web, a name that is not a verb,
    or more than :data:`~axiom.extensions.builtins.scidisplay.figure_facts.DETAILS_MAX_BYTES`.
    """
    from axiom.extensions.builtins.scidisplay.figure_facts import DETAILS_MAX_BYTES, size_of

    if raw in (None, "", {}):
        return None
    if isinstance(raw, str):
        import json

        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    if not isinstance(raw, Mapping):
        raise EventError("details: a table of href and label, or of verb, params and label")
    extra = sorted(set(raw) - {"href", "verb", "params", "label"})
    if extra:
        raise EventError(f"details: unknown key(s) {', '.join(map(str, extra))}")
    href, verb, params, label = (raw.get(k) for k in ("href", "verb", "params", "label"))
    out: dict[str, Any] = {}
    if href is not None:
        if not isinstance(href, str) or not _HREF.match(href.strip()):
            raise EventError("details.href: a page of this app (#/... or /...) or of the web (https://...)")
        out["href"] = href.strip()
    if verb is not None:
        if not isinstance(verb, str) or not _VERB.match(verb):
            raise EventError("details.verb: a served verb's name, such as data.show")
        out["verb"] = verb
        if params is not None:
            if not isinstance(params, Mapping):
                raise EventError("details.params: a table of the verb's parameters")
            out["params"] = dict(params)
    if not out or ("href" in out and "verb" in out):
        raise EventError("details: one of href (a link) or verb (a verb to call)")
    if label is not None:
        if not isinstance(label, str):
            raise EventError("details.label: what to call it, as text")
        if label.strip():
            out["label"] = label.strip()
    if size_of(out) > DETAILS_MAX_BYTES:
        raise EventError(f"details: more than {DETAILS_MAX_BYTES} bytes; it is a reference, not the details")
    return out


@dataclass(frozen=True)
class Scope:
    """What an event applies to: a site, and optionally some of its feeds, channels or a chart group."""

    site: str
    feeds: tuple[str, ...] = ()
    channels: tuple[str, ...] = ()
    group: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.site, str) or not self.site.strip():
            raise EventError("scope.site: the site the event applies to")
        object.__setattr__(self, "feeds", tuple(str(f) for f in self.feeds))
        object.__setattr__(self, "channels", tuple(str(c) for c in self.channels))


@dataclass(frozen=True)
class TimelineEvent:
    """One event (D1): an interval, an instant (``end`` None), or an interval still running (``open``)."""

    start: datetime
    end: datetime | None
    kind: str
    role: str
    source: str
    source_id: str
    scope: Scope
    open: bool = False
    label: str = ""
    confidence: float | None = None
    basis: str | None = None
    attributes: Mapping[str, Any] = field(default_factory=dict, hash=False, compare=False)
    #: Where this event's details are (its statistics, its record), when its family says: a link
    #: (``href``) or a verb call (``verb``, ``params``), and what to call it (``label``).
    details: Mapping[str, Any] | None = field(default=None, hash=False, compare=False)

    def __post_init__(self) -> None:
        set_ = object.__setattr__
        set_(self, "start", _utc(self.start, "start"))
        if self.end is not None:
            set_(self, "end", _utc(self.end, "end"))
            if self.end < self.start:
                raise EventError(f"end: {self.end.isoformat()} is before start {self.start.isoformat()}")
        if not isinstance(self.open, bool):
            raise EventError("open: true or false")
        if self.open and self.end is not None:
            raise EventError("open: an interval still running has no end yet")
        if not isinstance(self.kind, str) or not self.kind.strip():
            raise EventError("kind: the source's own name for the event")
        if self.role not in ROLES:
            raise EventError(f"role: {self.role!r} is not one of {', '.join(ROLES)}")
        if not str(self.source or "").strip() or not str(self.source_id or "").strip():
            raise EventError("source and source_id: which source produced the event, and its own row id")
        set_(self, "source_id", str(self.source_id))
        if not isinstance(self.scope, Scope):
            raise EventError("scope: a Scope")
        if self.confidence is not None:
            if isinstance(self.confidence, bool) or not isinstance(self.confidence, int | float):
                raise EventError("confidence: a number from 0 to 1, or none when not stated")
            c = float(self.confidence)
            if math.isnan(c) or not 0.0 <= c <= 1.0:
                raise EventError(f"confidence: {self.confidence} is outside 0 to 1")
            set_(self, "confidence", c)
        set_(self, "label", str(self.label or "").strip() or self.kind)
        if self.basis is not None:
            set_(self, "basis", str(self.basis))
        if not isinstance(self.attributes, Mapping):
            raise EventError("attributes: a mapping the source carries through")
        set_(self, "attributes", dict(self.attributes))
        if "candidate" in self.attributes and not isinstance(self.attributes["candidate"], bool):
            raise EventError("attributes.candidate: true or false (an event nobody has confirmed yet)")
        set_(self, "details", details_of(self.details))

    @property
    def instant(self) -> bool:
        return self.end is None and not self.open

    def covers(self, start: datetime, end: datetime) -> bool:
        """Whether this event touches ``[start, end)``: an instant inside it, a span crossing it."""
        if self.instant:
            return start <= self.start < end
        return self.start < end and (self.end is None or self.end > start)


# ---------------------------------------------------------------------------
# D2: the source contract.
# ---------------------------------------------------------------------------

_TEXT = ("text", "character varying", "character", "varchar", "char", "name")
_INTEGER = ("integer", "bigint", "smallint", "int", "int4", "int8", "int2")
_NUMBER = ("double precision", "real", "numeric", "decimal", "float4", "float8", *_INTEGER)
_INSTANT = ("timestamp with time zone", "timestamptz")
_TYPES: dict[str, tuple[tuple[str, ...], str]] = {
    "id": ((*_TEXT, *_INTEGER, "uuid"), "text, an integer or a uuid"),
    "text": (_TEXT, "text"),
    "instant": (_INSTANT, "timestamp with time zone (an instant; a stamp with no zone is not one)"),
    "bool": (("boolean", "bool"), "boolean"),
    "number": (_NUMBER, "a number"),
    "json": (("jsonb", "json"), "json or jsonb"),
    "list": (("array", "jsonb", "json", "text[]", "character varying[]"), "an array of text, or json"),
}


@dataclass(frozen=True)
class ContractColumn:
    name: str
    type: str
    required: bool
    meaning: str


#: The columns a timeline-events gold view publishes (a projection of the record, D1). ``end`` is
#: a reserved word in SQL, so the instants are ``start_at`` and ``end_at``.
CONTRACT: tuple[ContractColumn, ...] = (
    ContractColumn("event_id", "id", True, "the source's own row id, stable across reads"),
    ContractColumn("site", "text", True, "the site the event applies to"),
    ContractColumn("start_at", "instant", True, "when it started, or the instant it happened"),
    ContractColumn("end_at", "instant", True, "when it ended; null for an instant or a running interval"),
    ContractColumn("open", "bool", True, "true while the interval is still running"),
    ContractColumn("kind", "text", True, "the domain's own name for the event"),
    ContractColumn("feed", "text", False, "the feed it applies to, below the site"),
    ContractColumn("channels", "list", False, "the channels it applies to"),
    ContractColumn("group_id", "text", False, "the chart group it applies to"),
    ContractColumn("label", "text", False, "human text; the family's label for the kind, else the kind"),
    ContractColumn("confidence", "number", False, "0 to 1; null is not stated"),
    ContractColumn("basis", "text", False, "how the source knows"),
    ContractColumn("attributes", "json", False, "carried through to hover and queries; "
                   "candidate (true or false) marks an event nobody has confirmed yet"),
    ContractColumn("details", "json", False, "where the event's details are: {href, label?} or "
                   "{verb, params?, label?}"),
)


def _base_type(dtype: str) -> str:
    """``character varying(64)`` as ``character varying``; ``timestamp(3) with time zone`` likewise."""
    return re.sub(r"\s+", " ", re.sub(r"\(\s*[\d\s,]*\)", "", str(dtype).strip().lower())).strip()


def contract_problems(columns: Mapping[str, str] | Iterable[tuple[str, str]]) -> list[str]:
    """Each way ``columns`` (name to SQL type) fails the contract, as a sentence naming the column."""
    have = {str(k): _base_type(v) for k, v in (columns.items() if isinstance(columns, Mapping) else columns)}
    problems = []
    for col in CONTRACT:
        dtype = have.get(col.name)
        allowed, words = _TYPES[col.type]
        if dtype is None:
            if col.required:
                problems.append(f"column {col.name} is missing ({col.meaning}; {words})")
            continue
        if dtype not in allowed and not (col.type == "list" and dtype.endswith("[]")):
            problems.append(f"column {col.name} is {dtype}, not {words}")
    return problems


def check_contract(columns: Mapping[str, str] | Iterable[tuple[str, str]], *, relation: str) -> None:
    """Refuse ``relation`` unless it meets :data:`CONTRACT`, naming every failing column."""
    problems = contract_problems(columns)
    if problems:
        raise ContractRefused(f"{relation} does not meet the timeline-events contract: " + "; ".join(problems))


# ---------------------------------------------------------------------------
# D2: no overlap within one family and scope.
# ---------------------------------------------------------------------------


def _span(ev: TimelineEvent) -> tuple[float, float]:
    s = ev.start.timestamp()
    return s, (math.inf if ev.open else ev.end.timestamp() if ev.end is not None else s)


def _overlap(a: TimelineEvent, b: TimelineEvent) -> bool:
    (s1, e1), (s2, e2) = _span(a), _span(b)
    if a.instant and b.instant:
        return s1 == s2
    if a.instant:
        return s2 <= s1 < e2
    if b.instant:
        return s1 <= s2 < e1
    return s1 < e2 and s2 < e1


def overlaps(events: Iterable[TimelineEvent]) -> list[tuple[TimelineEvent, TimelineEvent]]:
    """Every pair of events of one scope that overlap (spans are half-open: touching is not overlap)."""
    by_scope: dict[Scope, list[TimelineEvent]] = {}
    for ev in events:
        by_scope.setdefault(ev.scope, []).append(ev)
    out = []
    for group in by_scope.values():
        group.sort(key=lambda e: (_span(e), e.source_id))
        for i, a in enumerate(group):
            for b in group[i + 1:]:
                if _span(b)[0] > _span(a)[1]:
                    break
                if _overlap(a, b):
                    out.append((a, b))
    return out


def _overlap_words(pairs: Sequence[tuple[TimelineEvent, TimelineEvent]], family: str) -> str:
    shown = "; ".join(f"{a.source_id} ({a.kind}, from {a.start.isoformat()}) and {b.source_id} "
                      f"({b.kind}, from {b.start.isoformat()})" for a, b in pairs[:5])
    more = f" and {len(pairs) - 5} more" if len(pairs) > 5 else ""
    return f"family {family}: events of one scope overlap: {shown}{more}"


def check_no_overlap(events: Iterable[TimelineEvent], *, family: str) -> None:
    """Refuse a family's events when two of one scope overlap, naming both."""
    pairs = overlaps(events)
    if pairs:
        raise EventError(_overlap_words(pairs, family))


# ---------------------------------------------------------------------------
# Sources.
# ---------------------------------------------------------------------------

#: ``(site, start, end, principal) -> rows`` in the contract's columns.
Reader = Callable[[str, datetime, datetime, str], Iterable[Mapping[str, Any]]]
#: ``(verb, params, principal) -> value``: a served data verb through the gold door.
Door = Callable[[str, dict[str, Any], Any], Mapping[str, Any]]

_sources: dict[str, Reader] = {}
_lock = threading.Lock()


def register_source(name: str, reader: Reader) -> None:
    """Answer ``name`` from ``reader`` in this process (a fixture, or a built-in derived source)."""
    with _lock:
        _sources[str(name)] = reader


def unregister_source(name: str) -> None:
    with _lock:
        _sources.pop(str(name), None)


def _gold_door(verb: str, params: dict[str, Any], principal: Any) -> Mapping[str, Any]:
    """The served data verbs through the dispatch door, as the reader: what the table charts read by."""
    from .table_groups import _call

    return _call(verb, params, principal)


def _view_of(source: str) -> str:
    """``<extension>.<gold view>`` as the gold relation's name."""
    head, dot, rest = str(source).partition(".")
    return rest if dot and rest else head


def read_gold_view(source: str, site: str, start: datetime, end: datetime, principal: Any, *,
                   door: Door | None = None) -> list[Mapping[str, Any]]:
    """A gold view's rows touching ``[start, end)`` for ``site``, after checking it meets the contract.

    Read through the gold door as ``principal``, bound to the site: what the door's own labels and
    the caller's key allow. The door's filter is a conjunction, so the window is three reads: what
    starts inside it, what started before it and ends inside or after it, and what is still open.
    """
    door = door or _gold_door
    view = _view_of(source)
    described = door("data.describe", {"table": view}, principal)
    cols = (described.get("data") or {}).get("columns") or []
    check_contract({str(c.get("column")): str(c.get("type")) for c in cols}, relation=f"gold.{view}")
    lo, hi = start.isoformat(), end.isoformat()
    site_eq = {"column": "site", "op": "eq", "value": site}
    wheres = (
        [site_eq, {"column": "start_at", "op": "ge", "value": lo}, {"column": "start_at", "op": "lt", "value": hi}],
        [site_eq, {"column": "start_at", "op": "lt", "value": lo}, {"column": "end_at", "op": "gt", "value": lo}],
        [site_eq, {"column": "start_at", "op": "lt", "value": lo}, {"column": "open", "op": "eq", "value": True}],
    )
    rows: dict[str, Mapping[str, Any]] = {}
    for where in wheres:
        got = door("data.table", {"dataset": view, "where": where, "sort": ["start_at:asc"], "limit": READ_LIMIT},
                   principal)
        for row in got.get("rows") or []:
            if isinstance(row, Mapping):
                rows.setdefault(str(row.get("event_id")), row)
    return list(rows.values())


def _rows(family: EventFamily, site: str, start: datetime, end: datetime, principal: Any,
          door: Door | None) -> list[Mapping[str, Any]]:
    with _lock:
        reader = _sources.get(family.source)
    if reader is None:
        from .node_events import builtin_reader

        reader = builtin_reader(family.source)
    if reader is not None:
        return list(reader(site, start, end, principal))
    return read_gold_view(family.source, site, start, end, principal, door=door)


def readable(family: EventFamily, site: str, principal: Any, *, door: Door | None = None) -> bool:
    """Whether ``principal`` may read ``family``'s events for ``site``: what a layer menu asks
    before it offers the family.

    A source answered in-process (a registered or built-in reader) is the node's own account and
    is offered. A gold view is asked for one row as the reader, bound to the site, through the
    door every read of it goes through; a reader the door refuses, or nobody, is offered nothing.
    """
    with _lock:
        reader = _sources.get(family.source)
    if reader is None:
        from .node_events import builtin_reader

        reader = builtin_reader(family.source)
    if reader is not None:
        return True
    if not str(getattr(principal, "handle", principal) or ""):
        return False
    try:
        (door or _gold_door)("data.table", {"dataset": _view_of(family.source), "limit": 1,
                                             "where": [{"column": "site", "op": "eq", "value": site}]}, principal)
    except Exception:  # noqa: BLE001 - any refusal is "not offered"; the read itself says why when asked
        return False
    return True


def _listed(raw: Any) -> tuple[str, ...]:
    if raw in (None, ""):
        return ()
    if isinstance(raw, str):
        import json

        try:
            got = json.loads(raw)
        except ValueError:
            got = [p.strip() for p in raw.split(",")]
        raw = got if isinstance(got, list) else [got]
    return tuple(str(x) for x in raw if str(x).strip())


def event_from_row(row: Mapping[str, Any], family: EventFamily) -> TimelineEvent:
    """One contract row as an event of ``family``: its kind mapped to a role (unmapped: notable)."""
    kind = str(row.get("kind") or "")
    mapped = kind in family.roles
    attributes = row.get("attributes") or {}
    if isinstance(attributes, str):
        import json

        try:
            attributes = json.loads(attributes)
        except ValueError:
            attributes = {"value": attributes}
    conf = row.get("confidence")
    return TimelineEvent(
        start=row.get("start_at"), end=row.get("end_at"), open=bool(row.get("open") or False), kind=kind,
        role=family.role_of(kind), source=family.source, source_id=str(row.get("event_id") or ""),
        scope=Scope(site=str(row.get("site") or ""), feeds=(str(row["feed"]),) if row.get("feed") else (),
                    channels=_listed(row.get("channels")), group=str(row["group_id"]) if row.get("group_id") else None),
        # An unmapped kind is drawn under its raw name, so a new kind is never hidden or renamed.
        label=(str(row.get("label") or "") or family.label_of(kind)) if mapped else kind,
        confidence=float(conf) if conf is not None and not isinstance(conf, bool) else conf,
        basis=str(row["basis"]) if row.get("basis") is not None else None,
        attributes=attributes if isinstance(attributes, Mapping) else {"value": attributes},
        details=row.get("details"),
    )


# ---------------------------------------------------------------------------
# The verb.
# ---------------------------------------------------------------------------


def _iso(t: datetime | None) -> str | None:
    return t.astimezone(UTC).isoformat() if t is not None else None


def _refused(reason: str) -> dict[str, Any]:
    return {"families": [], "items": [], "refused": {"reason": reason}}


def read_events(params: Mapping[str, Any], *, registry: Registry, principal: Any = "",
                door: Door | None = None) -> dict[str, Any]:
    """The events of at most two families over a site's window, as one JSON document.

    ``{"families": [{id, title, slot}], "items": [{family, id, start, end, open, kind, role, label,
    note, confidence, basis, attributes}], "refused": null | {reason}}``. Anything that cannot be
    answered is refused as a whole, in a sentence, with nothing else answered.
    """
    site = str(params.get("site") or "").strip()
    if not site:
        return _refused("site: the site whose events to read")
    try:
        start = _utc(params.get("from"), "from")
        end = _utc(params.get("to"), "to")
    except EventError as exc:
        return _refused(str(exc))
    if not start < end:
        return _refused(f"from ({start.isoformat()}) must be before to ({end.isoformat()})")
    ids = list(dict.fromkeys(_listed(params.get("families"))))
    if len(ids) > MAX_LAYERS:
        return _refused(f"{len(ids)} event families asked for: {CAP_REASON}")
    families = []
    for fid in ids:
        fam = registry.get(fid)
        if fam is None:
            return _refused(f"no event family {fid!r} on this node")
        if not fam.scope.matches(site):
            return _refused(f"event family {fid} applies to {fam.scope.site}, not {site}")
        families.append(fam)
    # A site the caller may not read answers as a site with no events: its sources are not asked.
    from .site_bound import reads

    readable = reads(site)
    items: list[tuple[datetime, int, dict[str, Any]]] = []
    for slot, fam in enumerate(families):
        try:
            rows = _rows(fam, site, start, end, principal, door) if readable else []
            events = [event_from_row(r, fam) for r in rows]
        except (ValueError, TypeError, LookupError, RuntimeError, OSError) as exc:
            return _refused(f"event family {fam.id} could not be read: {exc}")
        events = [e for e in events if e.scope.site == site and e.covers(start, end)]
        pairs = overlaps(events)
        if pairs:
            # Answered all the same: a reader sees both rather than one silently missing.
            log.warning("%s", _overlap_words(pairs, fam.id))
        for ev in events:
            items.append((ev.start, slot, {
                "family": fam.id, "id": ev.source_id, "start": _iso(ev.start), "end": _iso(ev.end),
                "open": ev.open, "kind": ev.kind, "role": ev.role, "label": ev.label,
                "note": fam.note_of(ev.kind), "confidence": ev.confidence, "basis": ev.basis,
                "attributes": dict(ev.attributes),
                **({"details": dict(ev.details)} if ev.details else {}),
            }))
    items.sort(key=lambda x: (x[0], x[1], x[2]["id"]))
    return {"families": [{"id": f.id, "title": f.title, "slot": i} for i, f in enumerate(families)],
            "items": [x[2] for x in items], "refused": None}


__all__ = [
    "CAP_REASON", "CONTRACT", "FLAG", "MAX_LAYERS", "ROLES", "UNMAPPED_ROLE", "VERB", "ContractRefused",
    "EventError", "Scope", "TimelineEvent", "check_contract", "check_no_overlap", "contract_problems",
    "details_of", "event_from_row", "overlaps", "readable", "read_events", "read_gold_view", "register_source", "unregister_source",
]
