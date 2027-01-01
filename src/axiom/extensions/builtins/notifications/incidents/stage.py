# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The incident stage (ADR-249 D2, D6; ADR-252): one incident per cause, held, then sent once.

There is one notification path. ``notifications.send(..., cause=Cause(...))``
hands a notification about a detected condition to this stage instead of
delivering it. The stage groups notifications by :attr:`Cause.fingerprint`
into one :class:`~.model.Incident`, holds it for a window so the rest of the
cause's subjects can join, asks the heal seam to try first (ADR-249 D3,
filled in a later phase), and only then delivers it, once, through the same
``send`` with the cause stripped. Repeats update the open incident and send
nothing; a recurrence after it closed reopens the same one.

Whether a released incident goes out on its own is decided in :mod:`.urgency`
(prd-notices NT-SL-1, NT-SL-3): suppression first (snoozed or expected until a
date, handled, owned by another role, explained by another open cause, a 7-day
cool-down unless worse), then the three-part urgency rule. Everything else
waits for the digest.

The stage is deterministic: the clock, the heal seam and the delivery seam are
injected, and every decision reads and writes the durable store, so a new
stage over the same store (a restart, or another process) carries on where the
last one stopped.
"""

from __future__ import annotations

import html
import inspect
import logging
import re
import uuid
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.exc import IntegrityError

from axiom.extensions.builtins.notifications.preferences import role_name

from .model import (
    GREW,
    TOLD,
    Attempt,
    Cause,
    Incident,
    Rendered,
    grown_subjects,
    held_since,
    subject_key,
    subject_name,
    subject_names,
)
from .store import IncidentStore
from .urgency import (
    DEFAULT_COOL_DOWN,
    MAX_QUIET,
    Decision,
    NoticeKind,
    decide,
    declared_kinds,
    lookup,
    owner_recipient,
    with_threshold,
)

_log = logging.getLogger("axiom.notifications.incidents")

DEFAULT_HOLD = timedelta(minutes=10)
DEFAULT_URGENT_HOLD = timedelta(minutes=1)
DEFAULT_RESOLVE_AFTER = timedelta(hours=48)
DEFAULT_DIGEST_WINDOW = timedelta(days=7)

OPEN_STATES = ("holding", "healing", "notified", "snoozed", "muted")
CLOSED_STATES = ("healed", "resolved")
_RANK = {"low": 0, "normal": 1, "high": 2, "urgent": 3}
_CLASS_RANK = {"public": 0, "internal": 1, "regulated": 2, "controlled": 3}

HealFn = Callable[[Incident], list[Attempt]]
DeliverFn = Callable[[Incident, Rendered], object]


def _no_heal(incident: Incident) -> list[Attempt]:
    """No remedies run yet (ADR-249 D3 comes later): nothing is tried, and the message says so."""
    return []


@dataclass
class Digest:
    """What one digest covers (ADR-249 D6): a week, for one person (prd-notices NT-SL-2)."""

    since: datetime
    until: datetime
    healed: list[Incident] = field(default_factory=list)
    resolved: list[Incident] = field(default_factory=list)
    open_quiet: list[Incident] = field(default_factory=list)
    """``normal`` / ``low`` incidents past their hold: never sent on their own."""
    open_told: list[Incident] = field(default_factory=list)
    """Incidents a person was already sent that are still open."""
    silenced: list[Incident] = field(default_factory=list)
    """Snoozed or marked expected until a date: listed, never as needing you (NT-AC-8)."""

    @property
    def nothing_open(self) -> bool:
        """Nothing is open for a person: what is left was fixed or resolved. A weekly digest
        is not sent for such a week (prd-notices NT-SL-2; ADR-20261208-1913 D12)."""
        return not (self.open_quiet or self.open_told or self.silenced)

    @property
    def quiet(self) -> bool:
        return not (
            self.healed or self.resolved or self.open_quiet or self.open_told or self.silenced
        )


class IncidentStage:
    """Groups notifications that name a cause into incidents, and decides when, if ever, one goes out."""

    def __init__(
        self,
        store: IncidentStore,
        *,
        clock: Callable[[], datetime] | None = None,
        heal: HealFn | None = None,
        deliver: DeliverFn | None = None,
        hold: timedelta = DEFAULT_HOLD,
        urgent_hold: timedelta = DEFAULT_URGENT_HOLD,
        resolve_after: timedelta = DEFAULT_RESOLVE_AFTER,
        kinds: Mapping[str, NoticeKind] | None = None,
        cool_down: timedelta = DEFAULT_COOL_DOWN,
        thresholds: Callable[[str], Mapping[str, timedelta]] | None = None,
    ) -> None:
        self._store = store
        self._clock = clock or (lambda: datetime.now(UTC))
        self._heal = heal or _no_heal
        self._deliver = deliver or self._send
        self._hold = hold
        self._urgent_hold = urgent_hold
        self._resolve_after = resolve_after
        self._kinds = kinds  # None: the kinds declared in this process
        self._cool_down = cool_down
        #: A tenant's urgency thresholds per kind, from its site file (NT-CF-5).
        self._thresholds = thresholds

    @property
    def store(self) -> IncidentStore:
        return self._store

    def _hold_for(self, priority: str) -> timedelta:
        return self._urgent_hold if priority == "urgent" else self._hold

    def _declared(self, inc: Incident, tenant: str | None = None) -> NoticeKind | None:
        declared = lookup(self._kinds if self._kinds is not None else declared_kinds(), inc)
        if declared is None or self._thresholds is None:
            return declared
        if tenant is None:
            tenant = str(self._store.delivery(inc.id).get("tenant") or "")
        return self._site_threshold(declared, tenant)

    def _site_threshold(self, declared: NoticeKind, tenant: str) -> NoticeKind:
        """The kind with the tenant's threshold, within the kind's bounds (NT-CF-5)."""
        try:
            overrides = self._thresholds(tenant) if self._thresholds else {}
        except Exception:  # noqa: BLE001 - a broken site file keeps the kind's own threshold
            return declared
        after = overrides.get(declared.kind)
        if after is None:
            after = overrides.get(declared.kind.rsplit(".", 1)[-1])
        adjusted, refused = with_threshold(declared, after)
        if refused:
            _log.info("site threshold refused: %s", refused)
        return adjusted

    def declared_for(self, kind: str, *, tenant: str = "") -> NoticeKind | None:
        """*kind*'s declaration as this tenant's decisions use it: its site threshold applied."""
        declared = (self._kinds if self._kinds is not None else declared_kinds()).get(kind)
        return None if declared is None else self._site_threshold(declared, tenant)

    def _root_open(self, incident_id: str) -> bool:
        root = self._store.get(incident_id)
        return root is not None and root.state in OPEN_STATES

    # ── intake ───────────────────────────────────────────────────────────
    def record(
        self,
        cause: Cause,
        *,
        summary: str,
        priority: str = "normal",
        actor: str = "",
        recipient: str = "@operator",
        classification: str = "internal",
        intent: str = "",
    ) -> str:
        """Fold one notification about ``cause`` into its incident. Returns the
        incident id. Sends nothing."""
        now = self._clock()
        delivery = {
            "recipient": recipient,
            "classification": classification,
            "intent": intent or f"incident.{cause.area}.{cause.kind}",
        }
        existing = self._store.by_fingerprint(cause.fingerprint)
        if existing is None:
            incident = _new_incident(
                cause, summary, priority, actor, now, now + self._hold_for(priority)
            )
            try:
                self._store.insert(incident, delivery=delivery)
                return incident.id
            except IntegrityError:
                # Another process opened this cause between our read and write.
                existing = self._store.by_fingerprint(cause.fingerprint)
                if existing is None:  # pragma: no cover - the row we collided with vanished
                    raise
        self._fold(existing, cause, priority, delivery, now)
        return existing.id

    def _fold(
        self, inc: Incident, cause: Cause, priority: str, delivery: dict, now: datetime
    ) -> None:
        _rekey_legacy_subjects(inc)
        key = subject_key(cause.subject)
        restarted = _learn(inc, cause) and key in inc.subjects
        if key and (key not in inc.subjects or restarted):
            # A new subject, or a known one whose condition began again (it recovered,
            # then failed anew): something new broke, which is never suppressed.
            if key not in inc.subjects:
                inc.subjects.append(key)
            if inc.state in ("notified", "snoozed") or (
                inc.state == "holding" and grown_subjects(inc)
            ):
                # The condition got worse after a person was told: say so once more,
                # after one hold window so subjects that join together travel together
                # (the HERALD quality PRD §7.1). The same subjects again say nothing.
                # A snoozed item records it too, and stays quiet until its date.
                inc.notes.append(GREW + key)
                _clear_handled(inc)  # worse than when it was taken in hand
                if inc.state == "notified":
                    inc.state = "holding"
                    inc.hold_until = now + self._hold_for(inc.priority)
        if cause.evidence_ref and cause.evidence_ref not in inc.evidence_refs:
            inc.evidence_refs.append(cause.evidence_ref)
        if cause.remedy and not inc.remedy:
            inc.remedy = cause.remedy
        inc.occurrences += 1
        inc.last_seen = now
        # Priority only rises: a cause that became urgent stays urgent.
        if _RANK.get(priority, 1) > _RANK.get(inc.priority, 1):
            inc.priority = priority  # type: ignore[assignment]
            if inc.state == "holding" and inc.hold_until is not None:
                inc.hold_until = min(inc.hold_until, now + self._hold_for(inc.priority))
        if inc.state in CLOSED_STATES:
            # Reopen the same incident, once more through one hold window.
            inc.notes.append(f"@herald: recurred after it was {inc.state}")
            inc.reopened += 1
            inc.notified_at = None
            _clear_handled(inc)
            if inc.snoozed_until is not None and inc.snoozed_until > now:
                inc.state = "snoozed"  # quiet until its date, whatever happens meanwhile
                inc.hold_until = None
            else:
                inc.state = "holding"
                inc.hold_until = now + self._hold_for(inc.priority)
        # Classification only tightens: the held message goes out under the
        # strictest label any of its notifications carried.
        stored = self._store.delivery(inc.id)
        merged = None
        if _CLASS_RANK.get(delivery["classification"], 1) > _CLASS_RANK.get(
            stored.get("classification", "internal"), 1
        ):
            merged = {**stored, "classification": delivery["classification"]}
        self._store.save(inc, delivery=merged)

    # ── the clock ────────────────────────────────────────────────────────
    def tick(self, now: datetime | None = None) -> dict[str, int]:
        """Resolve quiet incidents, then act on every hold that has run out."""
        now = now or self._clock()
        report = {
            "resolved": 0,
            "healed": 0,
            "notified": 0,
            "kept_for_digest": 0,
            "suppressed": 0,
            "failed": 0,
        }
        self._lapse_marks(now)
        for inc in self._store.in_states(OPEN_STATES):
            if inc.last_seen + self._resolve_after <= now:
                inc.state = "resolved"
                inc.hold_until = None
                quiet_hours = int(self._resolve_after.total_seconds() // 3600)
                inc.notes.append(f"@herald: resolved, no occurrence in {quiet_hours} h")
                self._store.save(inc, closed_at=now)
                report["resolved"] += 1
        for inc in self._store.in_states(("holding",)):
            if inc.hold_until is None and self._now_urgent_by_age(inc, now):
                inc.hold_until = now
            if inc.hold_until is None or inc.hold_until > now:
                continue
            report[self._release(inc, now)] += 1
        return report

    def _lapse_marks(self, now: datetime) -> None:
        """A snooze or an expected-quiet mark past its date, and an explained-by mark whose
        root is no longer open, lapse: the item is decided again at once (NT-SL-3, D5)."""
        for inc in self._store.in_states(("snoozed",)):
            if inc.snoozed_until is None or inc.snoozed_until <= now:
                inc.snoozed_until = None
                inc.quiet_reason = ""
                inc.state = "holding"
                inc.hold_until = now
                self._store.save(inc)
        for inc in self._store.in_states(OPEN_STATES):
            if inc.explained_by and not self._root_open(inc.explained_by):
                inc.notes.append("@herald: the cause that explained this is closed")
                inc.explained_by = ""
                if inc.state == "holding" and inc.hold_until is None:
                    inc.hold_until = now
                self._store.save(inc)

    def _now_urgent_by_age(self, inc: Incident, now: datetime) -> bool:
        """An item held for the digest whose condition has now held past its kind's
        ``urgent_after`` is decided again (NT-OC-5)."""
        declared = self._declared(inc)
        if declared is None or declared.urgency.urgent_after is None:
            return False
        if inc.decision.get("rule") != "digest.harm_not_growing":
            return False
        began = held_since(inc)
        return began is not None and now - began >= declared.urgency.urgent_after

    def _decide(self, inc: Incident, delivery: dict[str, Any], now: datetime) -> Decision:
        """Suppression, then urgency, for the recipient the item is for (NT-SL-1, NT-SL-3).

        An item whose kind is owned by another role is not sent to the producer's
        recipient; the decision moves to the owning role."""
        tenant = str(delivery.get("tenant") or "")
        declared = self._declared(inc, tenant)
        asked = delivery.get("recipient") or "@operator"
        common = {
            "declared": declared,
            "now": now,
            "root_open": self._root_open,
            "tenant": tenant,
            "cool_down": self._cool_down,
        }
        verdict = decide(inc, asked, **common)
        target = owner_recipient(declared, asked)
        if verdict.rule == "suppress.other_role" and target != asked:
            _log.info("incident %s: not for %s, owned by %s", inc.id, asked, target)
            verdict = decide(inc, target, **common)
        return verdict

    def _release(self, inc: Incident, now: datetime) -> str:
        try:
            attempts = list(self._heal(inc) or [])
        except Exception as exc:  # noqa: BLE001 - a broken remedy is a failed attempt
            _log.warning("heal seam raised for %s: %s", inc.id, type(exc).__name__)
            attempts = [
                Attempt(
                    remedy=inc.remedy or "heal",
                    at=now,
                    ok=False,
                    outcome="The remedy could not run.",
                )
            ]
        inc.attempts.extend(attempts)
        if any(a.ok for a in attempts):
            inc.state = "healed"
            inc.hold_until = None
            self._store.save(inc, closed_at=now)
            return "healed"
        delivery = self._store.delivery(inc.id)
        verdict = self._decide(inc, delivery, now)
        inc.decision = verdict.as_record(now)
        if verdict.verdict == "suppress":
            self._suppress(inc, verdict)
            return "suppressed"
        if verdict.verdict == "hold":
            inc.hold_until = None  # held for the digest; no longer waiting on a window
            self._store.save(inc)
            return "kept_for_digest"
        routed = None
        if verdict.recipient != delivery.get("recipient"):
            routed = {**delivery, "recipient": verdict.recipient}
            self._store.save(inc, delivery=routed)
        try:
            self._deliver(inc, render(inc))
        except Exception as exc:  # noqa: BLE001 - stay holding; the next tick retries
            _log.warning("delivery failed for %s: %s", inc.id, type(exc).__name__)
            self._store.save(inc)
            return "failed"
        if inc.notified_at is not None or grown_subjects(inc):
            inc.notes.append(TOLD)
        inc.state = "notified"
        inc.notified_at = now
        inc.last_sent_at = now
        inc.sent_priority = inc.priority
        inc.hold_until = None
        self._store.save(inc)
        return "notified"

    def _suppress(self, inc: Incident, verdict: Decision) -> None:
        """Nothing is written to anyone; the item stays open and waits where its rule says."""
        _log.info("incident %s suppressed for %s: %s", inc.id, verdict.recipient, verdict.rule)
        inc.hold_until = None
        if inc.state == "holding" and inc.last_sent_at is not None and not inc.explained_by:
            # Already told, and nothing worse since: it stays told (cool-down, handled).
            inc.state = "notified"
            inc.notified_at = inc.notified_at or inc.last_sent_at
        self._store.save(inc)

    def _send(self, incident: Incident, rendered: Rendered) -> object:
        return send_incident(incident, rendered, self._store.delivery(incident.id))

    # ── person actions ───────────────────────────────────────────────────
    def resolve(self, incident_id: str, by: str, note: str = "") -> Incident:
        inc = self._store.get(incident_id)
        if inc is None:
            raise KeyError(incident_id)
        now = self._clock()
        inc.state = "resolved"
        inc.hold_until = None
        inc.notes.append(f"{by}: {note}" if note else f"{by}: resolved")
        self._store.save(inc, closed_at=now)
        return inc

    def handle(self, incident_id: str, by: str, how: str = "") -> Incident:
        """``by`` has the item in hand (an action taken on any surface, NT-SL-9). It is not
        sent again, nor listed as open in the digest, until it is worse or reopens."""
        inc = self._get(incident_id)
        inc.handled_by, inc.handled_how, inc.handled_at = by, how, self._clock()
        inc.notes.append(f"{by}: {how}" if how else f"{by}: handling it")
        self._store.save(inc)
        return inc

    def snooze(
        self, incident_id: str, by: str, until: datetime, *, expected: bool = False
    ) -> Incident:
        """Silent until ``until`` (a dated snooze, or marked expected until then), at most
        30 days (NT-AC-8). Past the date the item is decided again."""
        now = self._clock()
        if until <= now:
            raise ValueError("a snooze needs a date in the future")
        if until - now > MAX_QUIET:
            raise ValueError(f"a snooze may last at most {MAX_QUIET.days} days")
        inc = self._get(incident_id)
        if inc.state in CLOSED_STATES:
            raise ValueError("a closed incident cannot be snoozed")
        inc.snoozed_until = until
        inc.quiet_reason = "expected" if expected else "snoozed"
        inc.state = "snoozed"
        inc.hold_until = None
        word = "marked expected" if expected else "snoozed"
        inc.notes.append(f"{by}: {word} until {until.isoformat()}")
        self._store.save(inc)
        return inc

    def explain(self, incident_id: str, *, by: str) -> Incident:
        """Mark ``incident_id`` a symptom of the open incident ``by``: it is not sent while
        that cause stays open, and becomes its own notice if it outlasts it (D5)."""
        if by == incident_id:
            raise ValueError("an incident cannot explain itself")
        if self._store.get(by) is None:
            raise KeyError(by)
        inc = self._get(incident_id)
        inc.explained_by = by
        inc.notes.append("@herald: explained by another open cause")
        self._store.save(inc)
        return inc

    def _get(self, incident_id: str) -> Incident:
        inc = self._store.get(incident_id)
        if inc is None:
            raise KeyError(incident_id)
        return inc

    # ── digest ───────────────────────────────────────────────────────────
    def recipient_of(self, inc: Incident) -> str:
        """Who an item is for: the recipient its last decision named (the owning role, when
        another role owns it), else the one its producer named."""
        return (
            str(inc.decision.get("recipient") or "")
            or self._store.delivery(inc.id).get("recipient")
            or "@operator"
        )

    def digest(
        self,
        *,
        window: timedelta = DEFAULT_DIGEST_WINDOW,
        recipient: str | Collection[str] | None = None,
        now: datetime | None = None,
    ) -> Digest:
        """What the digest covers over ``window``: for ``recipient`` only, when given.

        ``recipient`` may be several handles: a person and each role they hold (``@role``,
        matched whatever the item's context), as a site file's recipients declare them."""
        now = now or self._clock()
        since = now - window
        d = Digest(since=since, until=now)
        wanted = {recipient} if isinstance(recipient, str) else set(recipient or ())

        def theirs(inc: Incident) -> bool:
            if recipient is None:
                return True
            to = self.recipient_of(inc)
            if isinstance(recipient, str):
                return to == recipient
            return to in wanted or f"@{role_name(to)}" in wanted

        for inc in self._store.closed_since(since):
            if theirs(inc):
                (d.healed if inc.state == "healed" else d.resolved).append(inc)
        for inc in self._store.in_states(OPEN_STATES):
            if not theirs(inc):
                continue
            if inc.handled_by or (inc.explained_by and self._root_open(inc.explained_by)):
                continue  # in hand, or folded under its root: not emailed again (NT-SL-3)
            if inc.state == "snoozed":
                d.silenced.append(inc)
            elif inc.state == "holding" and inc.hold_until is None:
                d.open_quiet.append(inc)
            elif inc.state in ("notified", "muted"):
                d.open_told.append(inc)
        return d

    @staticmethod
    def digest_text(d: Digest) -> str:
        """The digest in words: one sentence of counts, then each cause once, by name.

        Every line names subjects the way their owners do and never carries an
        incident id or a row key (prd-notices NT-NM-1); a cause reported every day
        is one entry with how long it has held and how often it was reported
        (NT-NM-2), and says what happens if nothing is done (NT-NM-3)."""
        lines = [digest_lead(d)]
        if d.quiet:
            lines += ["", "A quiet week: nothing was opened, fixed or left open."]
            return "\n".join(lines)

        def section(title: str, items: list[Incident]) -> None:
            if not items:
                return
            lines.append("")
            lines.append(f"{title} ({len(items)}):")
            for inc in items:
                lines.extend(_entry(inc, d.until))

        section("Still open, already sent to you", d.open_told)
        section("Held for this digest, not sent on their own", d.open_quiet)
        section("Snoozed or marked expected, quiet until their date", d.silenced)
        section("Fixed by agents, no action needed", d.healed)
        section("Resolved", d.resolved)
        return "\n".join(lines)


def _needs_you(d: Digest) -> list[Incident]:
    """Open causes a person should act on: everything told, and held ones above low, most urgent first."""
    held = [i for i in d.open_quiet if _RANK.get(i.priority, 1) >= _RANK["normal"]]
    return sorted(d.open_told + held, key=lambda i: (-_RANK.get(i.priority, 1), i.first_seen))


def _worth_a_look(d: Digest) -> list[Incident]:
    return [i for i in d.open_quiet if _RANK.get(i.priority, 1) < _RANK["normal"]]


def digest_lead(d: Digest) -> str:
    """One sentence of counts: what needs you, what is worth a look, what the agents fixed (NT-AN-3)."""
    need, look = len(_needs_you(d)), len(_worth_a_look(d))
    return (
        f"{need} {'needs' if need == 1 else 'need'} you, "
        f"{look} {'is' if look == 1 else 'are'} worth a look, "
        f"and the agents fixed {len(d.healed)}."
    )


def digest_subject(d: Digest) -> str:
    """The digest's subject: how many need you, and the most urgent one by name (NT-AN-2)."""
    day = d.until.strftime("%b %d").replace(" 0", " ")
    need = _needs_you(d)
    if need:
        head = f"{len(need)} {'needs' if len(need) == 1 else 'need'} you: {_title(need[0])}"
        return head if len(head) <= 90 else head[:89] + "…"
    look = len(_worth_a_look(d))
    if look:
        return f"Nothing needs you: {look} worth a look"
    if d.healed or d.resolved:
        return f"Nothing needs you: the agents fixed {len(d.healed)}"
    return f"Digest {day}: a quiet week"


def _entry(inc: Incident, now: datetime) -> list[str]:
    """One cause: what happened, which subjects by name, for how long, and why it matters."""
    names = subject_names(inc)
    shown = names[:5]
    more = len(names) - len(shown)
    who = ", ".join(shown) + (f" and {more} more" if more > 0 else "")
    began = held_since(inc)
    span = f", for {plain_duration(now - began)}" if began else ""
    times = f"reported {inc.occurrences} {'time' if inc.occurrences == 1 else 'times'}"
    lines = [f"- {_plain(inc.summary, _title(inc))}"]
    lines.append(f"  Affects {who}{span}; {times}." if who else f"  {_cap(times)}{span}.")
    matters = _why_it_matters(inc)
    if matters:
        lines.append(f"  {matters}")
    return lines


def _why_it_matters(inc: Incident) -> str:
    """The consequence of doing nothing and, where declared, whether it may be expected (NT-NM-3)."""
    whys = [u.why.strip().rstrip(".") for u in inc.unmet if u.why.strip()]
    expected = [u.expected.strip().rstrip(".") for u in inc.unmet if u.expected.strip()]
    parts = []
    if whys:
        parts.append(f"Why it matters: if nothing is done, {'; '.join(dict.fromkeys(whys))}.")
    parts += [f"{_cap(e)}." for e in dict.fromkeys(expected)]
    return " ".join(parts)


def plain_duration(span: timedelta) -> str:
    """A span in words: ``12 minutes``, ``5 hours``, ``9 days``."""
    minutes = max(1, int(span.total_seconds() // 60))
    for size, word in ((60 * 24, "day"), (60, "hour")):
        if minutes >= size:
            n = minutes // size
            return f"{n} {word}" + ("" if n == 1 else "s")
    return f"{minutes} minute" + ("" if minutes == 1 else "s")


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:] if text else text


def _title(inc: Incident) -> str:
    """A cause in a few words, by name: ``Backup failed for the nightly backup``."""
    names = subject_names(inc)
    what = _cap(_kind_words(inc))
    if not names:
        return what
    return f"{what} for {names[0]}" + (f" and {len(names) - 1} more" if len(names) > 1 else "")


def _learn(inc: Incident, cause: Cause) -> bool:
    """Keep the name and start time the owner gave a subject, and when its condition may be expected.

    Returns whether the subject's condition began again: its owner now reports a later
    start than before, so it recovered in between and this is a new failure."""
    restarted = False
    key = subject_key(cause.subject)
    if key and (cause.subject_name or cause.since):
        info = inc.subject_info.setdefault(key, {})
        if cause.subject_name:
            info["name"] = cause.subject_name
        if cause.since is not None:
            # The owner's latest word: a feed that resumed and stopped again began anew.
            prior = info.get("since")
            restarted = bool(prior) and datetime.fromisoformat(prior) < cause.since
            info["since"] = cause.since.isoformat()
    expected = {u.id: u.expected for u in cause.unmet if u.expected}
    if expected:
        inc.unmet = tuple(
            replace(u, expected=expected[u.id]) if u.id in expected else u for u in inc.unmet
        )
    return restarted


def _rekey_legacy_subjects(inc: Incident) -> None:
    """Fold subjects recorded with a date in them into their stable key (NT-NM-2)."""
    keyed = list(dict.fromkeys(subject_key(s) for s in inc.subjects))
    if keyed == inc.subjects:
        return
    for old in inc.subjects:
        new = subject_key(old)
        if new != old and old in inc.subject_info:
            inc.subject_info.setdefault(new, inc.subject_info.pop(old))
    inc.subjects = keyed
    inc.notes = [GREW + subject_key(n[len(GREW) :]) if n.startswith(GREW) else n for n in inc.notes]


def _clear_handled(inc: Incident) -> None:
    inc.handled_by, inc.handled_how, inc.handled_at = "", "", None


# ── construction ────────────────────────────────────────────────────────


def _new_incident(
    cause: Cause, summary: str, priority: str, actor: str, now: datetime, hold_until: datetime
) -> Incident:
    key = subject_key(cause.subject)
    inc = Incident(
        id=f"inc-{uuid.uuid4().hex[:12]}",
        fingerprint=cause.fingerprint,
        area=cause.area,
        kind=cause.kind,
        action=cause.action,
        error_class=cause.error_class,
        priority=priority,  # type: ignore[arg-type]
        owner_agent=actor,
        summary=summary,
        unmet=tuple(cause.unmet),
        subjects=[key] if key else [],
        first_seen=now,
        last_seen=now,
        occurrences=1,
        remedy=cause.remedy,
        state="holding",
        hold_until=hold_until,
        evidence_refs=[cause.evidence_ref] if cause.evidence_ref else [],
    )
    _learn(inc, cause)
    return inc


# ── rendering ───────────────────────────────────────────────────────────

_RAW = re.compile(r"Traceback|File \"|\bline \d+\b|(?:/[\w.-]+){2,}")


def _plain(text: str, fallback: str) -> str:
    """The first line of ``text`` when it reads as a sentence, else ``fallback``.

    A summary is meant to be one plain sentence; this is the guard for when a
    sender passed exception text instead."""
    first = (text or "").strip().splitlines()[0] if (text or "").strip() else ""
    if not first or _RAW.search(first):
        return fallback
    return first


def _kind_words(inc: Incident) -> str:
    return inc.kind.replace("_", " ").replace(".", " ")


def _headline(inc: Incident) -> str:
    n = len(inc.subjects) or 1
    return f"{n} {_kind_words(inc)} failing: {inc.action}"


def _fallback_render(incident: Incident) -> Rendered:
    """The deterministic shape, used when no richer renderer is installed."""
    subject = _headline(incident)
    if len(subject) > 90:
        subject = subject[:89] + "…"
    what = _plain(incident.summary, f"The {incident.action} job failed.")
    names = subject_names(incident)
    affects = ", ".join(names) if names else "(no named subject)"
    if incident.attempts:
        tried = "; ".join(a.outcome for a in incident.attempts)
    else:
        tried = "Nothing was tried automatically: no remedy is declared for this kind yet."
    fixes = [u.fix or u.why for u in incident.unmet if (u.fix or u.why)]
    lines = [what, "", f"Affects: {affects}.", "", f"Tried: {tried}"]
    matters = _why_it_matters(incident)
    if matters:
        lines += ["", matters]
    if fixes:
        lines += ["", "What you can do:"] + [f"- {f}" for f in fixes]
    n = incident.occurrences
    lines += ["", f"Reported {n} {'time' if n == 1 else 'times'}."]
    text = "\n".join(lines)
    body_html = "".join(
        f"<p>{html.escape(line)}</p>"
        if not line.startswith("- ")
        else f"<li>{html.escape(line[2:])}</li>"
        for line in lines
        if line
    )
    return Rendered(
        subject=subject,
        body_text=text,
        body_html=body_html,
        incident_url="",
        written_by="template",
    )


def render(incident: Incident) -> Rendered:
    """The installed renderer's output, else the deterministic fallback."""
    try:
        from .render import render_incident  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 - no renderer installed: the template stands
        return _with_growth(incident, _fallback_render(incident))
    try:
        return _with_growth(incident, render_incident(incident))
    except Exception as exc:  # noqa: BLE001 - a renderer failure never loses the notification
        _log.warning("render_incident failed for %s: %s", incident.id, type(exc).__name__)
        return _with_growth(incident, _fallback_render(incident))


def _with_growth(incident: Incident, rendered: Rendered) -> Rendered:
    """Lead with what changed when this is the second message about a worsened condition."""
    grown = grown_subjects(incident)
    if not grown:
        return rendered
    named = list(dict.fromkeys(subject_name(incident, s) for s in grown))
    lead = "It now also affects " + ", ".join(named) + "."
    body_html = rendered.body_html
    para = f'<p style="margin:0 0 16px"><strong>{html.escape(lead)}</strong></p>'
    marker = '<p style="margin:0 0 16px">'
    body_html = (
        body_html.replace(marker, para + marker, 1) if marker in body_html else para + body_html
    )
    return Rendered(
        subject=rendered.subject,
        body_text=f"{lead}\n\n{rendered.body_text}",
        body_html=body_html,
        incident_url=rendered.incident_url,
        written_by=rendered.written_by,
    )


# ── delivery ────────────────────────────────────────────────────────────


def _accepts(fn: Callable, name: str) -> bool:
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def send_dedup_key(incident: Incident) -> str:
    """The send-level dedup key for this delivery of ``incident``.

    The incident id, with the reopen count when it has recurred and the number of
    subjects that joined when it has grown, so the send's own window cannot swallow a
    reopened or a worsened incident."""
    key = incident.id if not incident.reopened else f"{incident.id}#r{incident.reopened}"
    grew = sum(1 for n in incident.notes if n.startswith(GREW))
    return f"{key}+w{grew}" if grew else key


def send_incident(
    incident: Incident, rendered: Rendered, delivery: dict[str, Any] | None = None
) -> object:
    """Deliver an incident through ``send``, with no cause, once per opening.

    ``dedup_key`` is the incident id, with the reopen count when it has
    recurred, so the send's own window cannot swallow a reopened incident."""
    from dataclasses import fields as _fields

    from axiom.extensions.builtins.notifications.send import (
        NotificationPayload,
        Priority,
        send,
    )
    from axiom.extensions.builtins.notifications.skills.send import _ctx
    from axiom.governance import Classification

    delivery = delivery or {}
    payload_kw: dict[str, object] = {"summary": rendered.subject, "body": rendered.body_text}
    send_kw: dict[str, object] = {}
    if rendered.body_html:
        if _accepts(send, "body_html"):
            send_kw["body_html"] = rendered.body_html
        elif "body_html" in {f.name for f in _fields(NotificationPayload)}:
            payload_kw["body_html"] = rendered.body_html
    dedup = send_dedup_key(incident)
    return send(
        _ctx(),
        actor=incident.owner_agent or "@herald",
        recipient=delivery.get("recipient") or "@operator",
        payload=NotificationPayload(**payload_kw),  # type: ignore[arg-type]
        classification=Classification.from_str(delivery.get("classification") or "internal"),
        priority=Priority(incident.priority),
        intent=delivery.get("intent") or f"incident.{incident.area}.{incident.kind}",
        dedup_key=dedup,
        **send_kw,
    )


__all__ = [
    "Digest",
    "IncidentStage",
    "OPEN_STATES",
    "digest_lead",
    "digest_subject",
    "plain_duration",
    "render",
    "send_dedup_key",
    "send_incident",
]
