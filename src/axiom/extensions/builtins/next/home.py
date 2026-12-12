# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The chat home's cards: at most three, under the prompt, chosen for this reader now.

spec-chat-command-catalog-and-predicted-cards.md, "The chat home" (SC-H.1 to SC-H.7).

Two halves, kept apart on purpose (ADR-128):

- :func:`project` BUILDS one reader's row of the gold object ``gold.reader_home_context``: it
  takes the reader's context from the sources (the collectors in :mod:`.collectors` read the
  action ledger, the conversation store, the saved views and the shares; that is building gold)
  and folds the card telemetry into what is withheld, what was dismissed, when the reader last
  visited, and where onboarding stands.
- :func:`cards` SERVES from that row alone. When the row is stale (an event since it was built,
  or older than two refresh intervals) it re-projects that one reader inline first, so a card
  reflects what the reader just did.

Cards come in the spec's order of weight: the last session (a conversation left unfinished, a
group opened, uploads not yet asked about), then what is new since the last visit (new readings,
a newly shared group, a document shared with the reader), with the next onboarding step in one
slot and ``default_first`` only when nothing else is known. Every card is a complete prompt the
reader can edit before sending; ``payload.read`` says it only asks, so the home may offer "Run".

Nothing here reads another reader's row: every read and write is keyed by account and principal.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from .engine import Card, default_first
from .onboarding import Step

log = logging.getLogger(__name__)

HOME_MAX = 3
#: A card shown this many times and never picked is withheld for :data:`WITHHOLD`.
SHOWN_LIMIT = 3
WITHHOLD = timedelta(days=7)
#: Visits on which the onboarding card was passed over before the sequence retires.
PASSED_OVER_VISITS = 3
#: Shown events closer together than this are one visit: a card is counted once per visit, and a
#: reload or a return to the home within a visit is not another visit.
VISIT_GAP = timedelta(minutes=30)
#: The PULSE job's cadence; a row older than two of these is stale.
REFRESH_INTERVAL = timedelta(minutes=15)
#: A reader with no event in this window is not recomputed by the job.
ACTIVE_WITHIN = timedelta(days=28)
#: How far back the last session's context reaches.
RECENT = timedelta(days=7)

PICKED = ("picked", "edited_sent", "sent_unchanged")
EVENTS = ("shown", "picked", "edited_sent", "sent_unchanged", "dismissed", "onboarding_requested")
ONBOARDING_PREFIX = "onboard-"


@dataclass(frozen=True)
class Reader:
    account: str
    principal: str


@dataclass(frozen=True)
class Activity:
    """One fact about the reader's context, as the projection collected it.

    ``kind`` is one of ``conversation``, ``group_opened``, ``upload``, ``ran`` (a command the
    reader ran; ``ref`` is its name), ``new_readings``, ``group_shared``, ``document_shared``.
    """

    kind: str
    ref: str
    label: str
    at: datetime
    detail: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "ref": self.ref, "label": self.label, "at": self.at.isoformat(),
                "detail": dict(self.detail)}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Activity:
        return cls(kind=str(d["kind"]), ref=str(d["ref"]), label=str(d.get("label") or ""),
                   at=_aware(d["at"]), detail=dict(d.get("detail") or {}))


@dataclass(frozen=True)
class CardEvent:
    """Card telemetry: one card shown, picked, edited then sent, sent unchanged or dismissed."""

    account: str
    principal: str
    card_id: str
    source: str
    event: str
    at: datetime


@dataclass(frozen=True)
class ReaderContext:
    """One reader's row of ``gold.reader_home_context``."""

    account: str
    principal: str
    computed_at: datetime
    activity: tuple[Activity, ...] = ()
    last_visit_at: datetime | None = None
    withheld: Mapping[str, datetime] = field(default_factory=dict)
    dismissed: Mapping[str, datetime] = field(default_factory=dict)
    onboarding_done: frozenset[str] = frozenset()
    onboarding_retired: bool = False


class HomeGold(Protocol):
    def read(self, reader: Reader) -> ReaderContext | None: ...
    def write(self, row: ReaderContext) -> None: ...


class CardEvents(Protocol):
    def append(self, event: CardEvent) -> None: ...
    def for_reader(self, reader: Reader) -> list[CardEvent]: ...
    def active_readers(self, since: datetime) -> list[Reader]: ...


#: ``(reader, *, previous, now) -> activity``: what the projection reads the sources with.
Collect = Callable[..., Iterable[Activity]]


def _aware(value: Any) -> datetime:
    when = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return when if when.tzinfo else when.replace(tzinfo=UTC)


# -- the projection: builds the reader's gold row --------------------------------------------


def _fold_events(events: list[CardEvent], steps: tuple[Step, ...], now: datetime) -> dict[str, Any]:
    """Telemetry into what serving needs: withheld and dismissed cards, the last visit, and
    where onboarding stands.

    Shown events are grouped into visits (:data:`VISIT_GAP`). A card counts as shown once per
    visit, onboarding is passed over once per visit, and "your last visit" is the visit before
    the one in progress, so what is new stays new until the reader comes back another time.
    """
    visits: list[list[datetime]] = []  # [start, end] of each visit
    counted: dict[str, int] = {}  # card id -> the visit it was last counted in
    onboarding_visit = -1
    withheld: dict[str, datetime] = {}
    dismissed: dict[str, datetime] = {}
    shown_since_pick: dict[str, int] = {}
    sent_steps: set[str] = set()
    passed_over = 0
    retired = False
    for e in sorted(events, key=lambda e: e.at):
        onboarding = e.card_id.startswith(ONBOARDING_PREFIX) or e.event == "onboarding_requested"
        if e.event == "shown":
            if visits and e.at - visits[-1][1] <= VISIT_GAP:
                visits[-1][1] = e.at
            else:
                visits.append([e.at, e.at])
            visit = len(visits) - 1
            if counted.get(e.card_id) == visit:
                continue  # already counted on this visit
            counted[e.card_id] = visit
            if onboarding:
                if onboarding_visit != visit:
                    onboarding_visit = visit
                    passed_over += 1
                    retired = retired or passed_over >= PASSED_OVER_VISITS
                continue
            n = shown_since_pick.get(e.card_id, 0) + 1
            if n >= SHOWN_LIMIT:
                withheld[e.card_id] = e.at + WITHHOLD
                n = 0
            shown_since_pick[e.card_id] = n
        elif e.event in PICKED:
            shown_since_pick[e.card_id] = 0
            withheld.pop(e.card_id, None)
            if onboarding:
                passed_over = 0
                onboarding_visit = len(visits) - 1  # picked on this visit: not passed over
                if e.event != "picked":
                    sent_steps.add(e.card_id.removeprefix(ONBOARDING_PREFIX))
        elif e.event == "dismissed":
            if onboarding:
                retired = True
            else:
                dismissed[e.card_id] = e.at
        elif e.event == "onboarding_requested":
            retired, passed_over = False, 0
    if visits and now - visits[-1][1] <= VISIT_GAP:
        visits = visits[:-1]  # the visit in progress is not the "last visit"
    last_visit = visits[-1][1] if visits else None
    return {"withheld": withheld, "dismissed": dismissed, "last_visit_at": last_visit,
            "sent_steps": sent_steps, "retired": retired}


def project(
    reader: Reader, *, gold: HomeGold, events: CardEvents, collect: Collect,
    steps: tuple[Step, ...] = (), now: datetime | None = None,
) -> ReaderContext:
    """Build and write one reader's row of ``gold.reader_home_context``."""
    now = now or datetime.now(UTC)
    previous = gold.read(reader)
    activity = tuple(a for a in collect(reader, previous=previous, now=now) if a.at <= now)
    folded = _fold_events([e for e in events.for_reader(reader) if e.at <= now], steps, now)
    ran = {a.ref for a in activity if a.kind == "ran"}
    done = frozenset(
        s.id for s in steps if s.id in folded["sent_steps"] or any(name in ran for name in s.done_when)
    )
    row = ReaderContext(
        account=reader.account, principal=reader.principal, computed_at=now, activity=activity,
        last_visit_at=folded["last_visit_at"], withheld=folded["withheld"],
        dismissed=folded["dismissed"], onboarding_done=done, onboarding_retired=folded["retired"],
    )
    gold.write(row)
    return row


# -- serving: reads the gold row only --------------------------------------------------------


def _when_words(at: datetime, now: datetime) -> str:
    if at.date() == now.date():
        return "this morning" if at.hour < 12 else "today"
    if at.date() == (now - timedelta(days=1)).date():
        return "yesterday"
    return "recently"


def _card(cid: str, label: str, why: str, prompt: str, source: str, **payload: Any) -> Card:
    return Card(id=cid, label=label, kind="prompt", why=why, prompt=prompt,
                payload={"source": source, "read": True, **payload})


def _last_session(row: ReaderContext, now: datetime) -> list[Card]:
    recent = [a for a in row.activity if now - a.at <= RECENT]
    out: list[Card] = []
    convs = sorted((a for a in recent if a.kind == "conversation" and a.label.strip()), key=lambda a: a.at,
                   reverse=True)
    if convs:
        c = convs[0]
        out.append(_card(
            f"pick-up-{c.ref}", f"Continue “{c.label}”", "You left this conversation unfinished",
            f"Let's pick up where we left off on “{c.label}”.", "last_session", conversation_id=c.ref,
        ))
    groups = sorted((a for a in recent if a.kind == "group_opened"), key=lambda a: a.at, reverse=True)
    if groups:
        g = groups[0]
        out.append(_card(
            f"group-{g.ref}", f"What changed in “{g.label}”?", "You opened this group recently",
            f"What has changed in the “{g.label}” charts since I last looked?", "last_session",
        ))
    uploads = sorted((a for a in recent if a.kind == "upload" and not a.detail.get("asked")), key=lambda a: a.at)
    if uploads:
        n = len(uploads)
        when = _when_words(uploads[-1].at, now)
        if n == 1:
            prompt, label = f"Summarize “{uploads[0].label}”.", f"Ask about “{uploads[0].label}”"
            why = f"You uploaded a file {when}"
        else:
            names = ", ".join(f"“{u.label}”" for u in uploads[:5]) + (" and the rest" if n > 5 else "")
            prompt, label = f"Summarize the {n} files I uploaded {when}: {names}.", f"Ask about your {n} uploads"
            why = f"You uploaded {n} files {when}"
        out.append(_card("uploads", label, why, prompt, "last_session"))
    return out


def _new_since(row: ReaderContext) -> list[Card]:
    since = row.last_visit_at
    if since is None:
        return []  # a first visit: everything is new, so nothing is "new since"
    fresh = sorted((a for a in row.activity if a.at > since), key=lambda a: a.at, reverse=True)
    out: list[Card] = []
    if any(a.kind == "new_readings" for a in fresh):
        out.append(_card("new-readings", "What's new in the readings?", "New readings since your last visit",
                         "What changed in the readings since my last visit?", "new_since"))
    for a in fresh:
        if a.kind == "group_shared":
            out.append(_card(f"shared-group-{a.ref}", f"Open “{a.label}”", "Shared with you since your last visit",
                             f"Show me the “{a.label}” charts and what stands out.", "new_since"))
        elif a.kind == "document_shared":
            out.append(_card(f"shared-doc-{a.ref}", f"Read “{a.label}”", "Shared with you since your last visit",
                             f"Summarize “{a.label}”, which was shared with me.", "new_since"))
    return out


def _onboarding(row: ReaderContext, steps: tuple[Step, ...]) -> Card | None:
    if row.onboarding_retired:
        return None
    todo = [s for s in steps if s.id not in row.onboarding_done]
    if not todo:
        return None
    s = todo[0]
    n = steps.index(s) + 1
    return _card(f"{ONBOARDING_PREFIX}{s.id}", s.label, f"Getting started ({n} of {len(steps)})", s.prompt,
                 "onboarding")


def _withheld(card: Card, row: ReaderContext, now: datetime) -> bool:
    until = row.withheld.get(card.id)
    if until is not None and now < until:
        return True
    at = row.dismissed.get(card.id)
    return at is not None and now - at < WITHHOLD


def _stale(row: ReaderContext | None, events: CardEvents, reader: Reader, now: datetime) -> bool:
    if row is None or now - row.computed_at > 2 * REFRESH_INTERVAL:
        return True
    return any(row.computed_at < e.at <= now for e in events.for_reader(reader))


def cards(
    reader: Reader, *, gold: HomeGold, events: CardEvents, collect: Collect,
    steps: tuple[Step, ...] = (), now: datetime | None = None, limit: int = HOME_MAX,
) -> dict[str, Any]:
    """The home's cards for one reader: ``{"cards", "home", "greeting", "stale", "skipped"}``.

    ``greeting`` is ``None``: the home shows no greeting paragraph while any card exists, and a
    card always does (``default_first`` when nothing else is known).
    """
    now = now or datetime.now(UTC)
    limit = max(1, min(limit, HOME_MAX))
    skipped: dict[str, str] = {}
    stale = False
    row = gold.read(reader)
    if _stale(row, events, reader, now):
        try:
            row = project(reader, gold=gold, events=events, collect=collect, steps=steps, now=now)
        except Exception as exc:  # noqa: BLE001 - serve what gold holds, and say it is stale
            log.warning("next home: projecting %s failed: %s", reader.principal, exc)
            skipped["project"] = f"{type(exc).__name__}: {exc}"
            stale = True
    if row is None:
        row = ReaderContext(account=reader.account, principal=reader.principal, computed_at=now)
    pool = [c for c in _last_session(row, now) + _new_since(row) if not _withheld(c, row, now)]
    seen: set[str] = set()
    ranked = [c for c in pool if not (c.id in seen or seen.add(c.id))]
    step = _onboarding(row, steps)
    room = limit - (1 if step else 0)
    chosen = ranked[:room] + ([step] if step else [])
    if not chosen:
        chosen = default_first(None)  # type: ignore[arg-type]
    return {"cards": [c.to_dict() for c in chosen[:limit]], "home": True, "greeting": None,
            "stale": stale, "skipped": skipped}


def resolve() -> tuple[HomeGold, CardEvents, Collect, tuple[Step, ...]]:
    """The node's stores, collectors and onboarding steps (a seam tests replace)."""
    from .collectors import collect
    from .onboarding import declared_steps
    from .store import resolve_stores

    gold, events = resolve_stores()
    return gold, events, collect, declared_steps()


def record(event: CardEvent) -> None:
    if event.event not in EVENTS:
        raise ValueError(f"unknown card event {event.event!r}; one of {', '.join(EVENTS)}")
    _, events, _, _ = resolve()
    events.append(event)


def refresh(*, now: datetime | None = None) -> dict[str, Any]:
    """The PULSE job's body: re-project every reader active in the last 28 days."""
    now = now or datetime.now(UTC)
    gold, events, collect, steps = resolve()
    done, failed = 0, {}
    for reader in events.active_readers(now - ACTIVE_WITHIN):
        try:
            project(reader, gold=gold, events=events, collect=collect, steps=steps, now=now)
            done += 1
        except Exception as exc:  # noqa: BLE001 - one reader never blocks the rest
            failed[f"{reader.account}/{reader.principal}"] = f"{type(exc).__name__}: {exc}"
    return {"readers": done, "failed": failed, "computed_at": now.isoformat()}


__all__ = [
    "EVENTS", "HOME_MAX", "Activity", "CardEvent", "CardEvents", "HomeGold", "Reader", "ReaderContext",
    "cards", "project", "record", "refresh", "resolve",
]
