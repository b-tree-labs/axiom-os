# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The weekly digest's cadence: one digest per person, at their own time (prd-notices NT-SL-2).

Everything that is not urgent waits for one weekly digest per person, sent at that person's
slot: the cold start is Tuesday 9:30 in their own time zone (NT-SL-4; learning a better time
from when they act comes later). A week with nothing open sends nothing, and the first slot of
each month carries a line that says the agent is running, so silence never hides a stopped
notifier (NT-LV-2). Every digest's footer states when the next one comes (NT-SL-5).

The scheduler (PULSE) owns the clock: a hosted schedule runs :func:`run_weekly` every few
minutes, and this module only answers "whose slot has come and not been used yet". A slot is
used once, whether it sent a digest or found an empty week, and the record of that is the send
path's own durable dedup log, keyed by person and slot, so a restart or a second process does
not send twice. A slot is due for :data:`DUE_FOR` after it starts, so a node that was down at
9:30 still sends that week's digest when it comes back, and a node whose schedule row still has
the old once-a-day cadence (a registered row keeps its cadence) still sends each slot once.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..times import as_utc, say_instant
from .model import Incident
from .stage import Digest, IncidentStage, digest_subject

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

#: How long after its start a slot may still be sent: just under the send path's dedup lifetime
#: (one day), so the dedup entry that marks a slot used always outlives the slot's due window,
#: and a check that runs once a day still lands inside every slot's window.
DUE_FOR = timedelta(days=1) - timedelta(minutes=1)

#: How far back the monthly line looks.
MONTH = timedelta(days=30)

ACTOR = "@herald"

DeliverFn = Callable[[str, str, str, str], object]
"""``deliver(recipient, subject, body, dedup_key)``."""


@dataclass(frozen=True)
class Cadence:
    """When one person's digest comes: a weekday and a time in their own time zone.

    The default is the cold start (NT-SL-4, prd-notices section 10): Tuesday 9:30. ``off``
    turns the digest off for this person; ``digest = "off"`` in a site's schedule maps here."""

    timezone: str = "UTC"
    weekday: int = 1  # Monday is 0
    at: time = field(default_factory=lambda: time(9, 30))
    off: bool = False

    @classmethod
    def parse(cls, cold_start: str, *, timezone: str = "UTC") -> Cadence:
        """``"Tue 09:30"``, the site schedule's ``cold_start`` form (prd-notices section 9)."""
        try:
            day, hhmm = cold_start.split()
            hour, minute = (int(p) for p in hhmm.split(":"))
            return cls(
                timezone=timezone, weekday=WEEKDAYS.index(day[:3].title()), at=time(hour, minute)
            )
        except (ValueError, TypeError) as exc:
            raise ValueError(f"cold_start must look like 'Tue 09:30', got {cold_start!r}") from exc

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def latest_slot(self, now: datetime) -> datetime:
        """The most recent slot at or before the UTC instant ``now``, as a UTC instant. The
        wall-clock slot is in the person's zone; only the instant is kept and keyed."""
        local = as_utc(now, "now").astimezone(self.zone)
        day = local.date() - timedelta(days=(local.weekday() - self.weekday) % 7)
        slot = datetime.combine(day, self.at, tzinfo=self.zone)
        if slot > local:
            slot = datetime.combine(day - timedelta(days=7), self.at, tzinfo=self.zone)
        return slot.astimezone(UTC)

    def next_slot(self, after: datetime) -> datetime:
        """The first slot strictly after ``after``, as a UTC instant: the same wall-clock time
        a week on, so across a daylight-saving change the UTC instant moves an hour."""
        last = self.latest_slot(as_utc(after, "after")).astimezone(self.zone)
        nxt = datetime.combine(last.date() + timedelta(days=7), self.at, tzinfo=self.zone)
        return nxt.astimezone(UTC)

    def first_of_month(self, slot: datetime) -> bool:
        """Whether ``slot`` is this person's first slot of its month, where the monthly line goes."""
        return as_utc(slot, "slot").astimezone(self.zone).day <= 7

    def say(self, at: datetime) -> str:
        """``Tue Dec 15, 9:30 AM CST (15:30 UTC)``: this person's local time, then UTC."""
        return say_instant(at, self.zone)


def slot_key(recipient: str, slot: datetime) -> str:
    """The dedup key that marks one person's slot used."""
    return f"notifications.digest:{recipient}:{slot.strftime('%Y-%m-%dT%H:%MZ')}"


def footer(cadence: Cadence, slot: datetime) -> str:
    """The footer line (NT-SL-5)."""
    return f"Next digest: {cadence.say(cadence.next_slot(slot))}."


def alive_line(
    stage: IncidentStage,
    recipient: str | Collection[str],
    cadence: Cadence,
    now: datetime,
) -> str:
    """The monthly line (NT-LV-2): what was watched, what agents fixed, the last check, and
    where to look."""
    watched = stage.digest(window=MONTH, recipient=recipient, now=now)
    seen = _count(
        watched.healed
        + watched.resolved
        + watched.open_told
        + watched.open_quiet
        + watched.silenced
    )
    line = (
        f"HERALD is running. In the last 30 days it watched {seen} "
        f"{'cause' if seen == 1 else 'causes'} for you, and the agents fixed "
        f"{_count(watched.healed)}. Last check: {cadence.say(now)}."
    )
    where = _status_page()
    return f"{line} Status: {where}" if where else line


def _count(items: list[Incident]) -> int:
    return len({i.id for i in items})


def _status_page() -> str:
    try:
        from axiom.extensions.builtins.notifications.channel_config import public_base_url

        base = (public_base_url() or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001 - no public address: the line stands without a link
        return ""
    return f"{base}/app#/incidents" if base else ""


@dataclass
class Outcome:
    """What one person's due slot came to."""

    recipient: str
    slot: datetime
    sent: bool
    digest: Digest | None = None
    alive: bool = False
    receipt: Any = None

    def as_dict(self) -> dict[str, Any]:
        d = self.digest
        return {
            "recipient": self.recipient,
            "slot": self.slot.isoformat(),
            "sent": self.sent,
            "alive": self.alive,
            "quiet": True if d is None else d.quiet,
        }


def compose(
    stage: IncidentStage,
    recipient: str,
    cadence: Cadence,
    slot: datetime,
    now: datetime,
    *,
    reads: Collection[str] | None = None,
) -> tuple[str, str, Digest, bool] | None:
    """The subject and body of one person's digest for ``slot``, or ``None`` for a week with
    nothing open that is not the month's first (nothing is sent). What agents fixed in such a
    week is counted in the monthly line, not sent on its own. ``reads``: the handles whose
    items are this person's (themselves and each role they hold); just them by default."""
    whose: str | Collection[str] = reads if reads else recipient
    d = stage.digest(window=now - (slot - timedelta(days=7)), recipient=whose, now=now)
    alive = cadence.first_of_month(slot)
    if d.nothing_open and not alive:
        return None
    lines: list[str] = []
    if d.nothing_open:
        subject = "HERALD is running: nothing needs you"
    else:
        subject = digest_subject(d)
        lines.append(stage.digest_text(d))
    if alive:
        lines += (
            ["", alive_line(stage, whose, cadence, now)]
            if lines
            else [alive_line(stage, whose, cadence, now)]
        )
    lines += ["", footer(cadence, slot)]
    return subject, "\n".join(lines), d, alive


def run_weekly(
    stage: IncidentStage,
    people: Mapping[str, Cadence],
    *,
    now: datetime,
    consumed: MutableMapping,
    deliver: DeliverFn,
    covers: Mapping[str, Collection[str]] | None = None,
) -> list[Outcome]:
    """Send each person's digest whose slot has come and is unused; mark empty slots used.

    ``people`` maps each person to their cadence, resolved from the tenant's site file at
    send time; ``covers`` says what each person reads (themselves and their roles)."""
    outcomes: list[Outcome] = []
    for recipient, cadence in people.items():
        if cadence.off:
            continue
        slot = cadence.latest_slot(now)
        if now - slot >= DUE_FOR:
            continue
        key = slot_key(recipient, slot)
        if (ACTOR, key) in consumed:
            continue
        made = compose(stage, recipient, cadence, slot, now, reads=(covers or {}).get(recipient))
        if made is None:
            consumed[(ACTOR, key)] = "empty-week"  # an empty week sends nothing, once
            outcomes.append(Outcome(recipient, slot, sent=False))
            continue
        subject, body, d, alive = made
        receipt = deliver(recipient, subject, body, key)
        if (ACTOR, key) not in consumed:
            consumed[(ACTOR, key)] = getattr(receipt, "id", None) or "sent"
        outcomes.append(Outcome(recipient, slot, sent=True, digest=d, alive=alive, receipt=receipt))
    return outcomes


def recipients_of(stage: IncidentStage, *, now: datetime, default: str = "@operator") -> list[str]:
    """Everyone an item in the last month was for, and the node's default recipient (who gets
    the monthly line even when nothing was for anyone). With no recipients declared in the
    site file (prd-notices NT-CF-3) this is who the digest serves; with them, it finds the
    items no declared person reads, so nothing addressed is dropped."""
    d = stage.digest(window=MONTH, now=now)
    found = {
        stage.recipient_of(i)
        for i in d.healed + d.resolved + d.open_told + d.open_quiet + d.silenced
    }
    return [default] + sorted(found - {default})


__all__ = [
    "ACTOR",
    "Cadence",
    "DUE_FOR",
    "Outcome",
    "alive_line",
    "compose",
    "footer",
    "recipients_of",
    "run_weekly",
    "slot_key",
]
