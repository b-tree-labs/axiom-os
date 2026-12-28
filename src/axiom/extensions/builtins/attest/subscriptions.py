# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Log subscriptions: the platform calls an extension's skill for each new entry (ADR-292 D6).

An extension declares one in its manifest::

    [[extension.provides]]
    kind = "log_subscription"
    id = "pump_alerts"             # unique within the extension
    logs = ["field_notes", "ops_*"]  # log ids or patterns
    skill = "my_ext.on_entry"      # called once per entry, with the entry
    start = "now"                  # "now" (entries from here on, the default) or "start"
    identity = "@my-ext"           # who it reads as; defaults to @<extension>

The platform keeps the cursor (one row per subscription, site and log, in the log's own database),
so delivery resumes after a restart exactly where it was acknowledged:

- **In order.** Entries of one log at one site are delivered by sequence number, one at a time;
  nothing later is delivered while an earlier one has not been acknowledged.
- **At least once.** The cursor moves only after the skill returns ok. A crash between the call
  and the move delivers that entry again, so the skill must tolerate a repeat (the payload carries
  ``attestation_id``).
- **Through the log's door.** Each entry is read by its reference through the same door a memory
  pointer is, for the subscription's identity at that moment: the one access check, one read
  record per entry. A log the identity may not read delivers nothing and holds its cursor, and the
  status says so; entries the identity could not read are delivered once it can.
- **A failing subscriber loses and reorders nothing, and does not loop hot.** A failure holds the
  cursor and the next try waits twice as long as the last (from ``base_delay`` to ``max_delay``).
- **Single flight.** Only the holder of the schedule lease delivers.

The schedule runs a tick every 30 seconds (:data:`TICK_ACTION`, the skill
``attest.subscriptions_tick``); a tick reads cursors and sequence numbers, so an idle one is cheap.
New entries are also published on the bus (``attest.<log>.signed``), and
:meth:`SubscriptionService.attach` marks the service ``woken`` for a host that wants to tick sooner.
"""

from __future__ import annotations

import fnmatch
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import func, select

from . import registry
from .logbooks import LogbookError

log = logging.getLogger("axiom.attest.subscriptions")

#: The schedule's action, which its executor runs as the skill of the same name.
TICK_ACTION = "attest.subscriptions_tick"
START_MODES = ("now", "start")
_ID = re.compile(r"^[a-z][a-z0-9_]*$")
_LOG_PATTERN = re.compile(r"^[a-z0-9_*?\[\]-]+$")


class SubscriptionError(LogbookError):
    """A subscription declaration that cannot load."""


@dataclass(frozen=True)
class Subscription:
    id: str  # ``<extension>.<name>``
    extension: str
    name: str
    logs: tuple[str, ...]
    skill: str
    identity: str
    start: str = "now"

    def matches(self, logbook: str) -> bool:
        return any(fnmatch.fnmatchcase(logbook, p) for p in self.logs)


_subscriptions: dict[str, Subscription] = {}


def parse(extension: str, block: dict[str, Any]) -> Subscription:
    """A ``kind = "log_subscription"`` block as a :class:`Subscription`, or a refusal naming
    what is wrong."""
    where = f"extension {extension!r}: log_subscription"
    name = block.get("id")
    if not isinstance(name, str) or not _ID.match(name):
        raise SubscriptionError(f"{where} needs an id ([a-z][a-z0-9_]*), got {name!r}")
    logs = block.get("logs")
    if (
        not isinstance(logs, list)
        or not logs
        or not all(isinstance(p, str) and _LOG_PATTERN.match(p) for p in logs)
    ):
        raise SubscriptionError(f"{where} {name!r} needs logs: a list of log ids or patterns")
    skill = block.get("skill")
    if not isinstance(skill, str) or "." not in skill:
        raise SubscriptionError(f'{where} {name!r} needs skill = "<extension>.<skill>"')
    start = block.get("start", "now")
    if start not in START_MODES:
        raise SubscriptionError(f"{where} {name!r}: start is one of {list(START_MODES)}, not {start!r}")
    identity = block.get("identity") or f"@{extension}"
    if not isinstance(identity, str) or not identity.startswith("@"):
        raise SubscriptionError(f"{where} {name!r}: identity is a handle such as @{extension}")
    return Subscription(f"{extension}.{name}", extension, name, tuple(logs), skill, identity, start)


def register(sub: Subscription) -> None:
    held = _subscriptions.get(sub.id)
    if held is not None and held != sub:
        raise SubscriptionError(f"subscription {sub.id!r} is declared twice with different content")
    _subscriptions[sub.id] = sub


def all_subscriptions() -> list[Subscription]:
    registry.ensure()
    return sorted(_subscriptions.values(), key=lambda s: s.id)


def reset() -> None:
    """Forget every subscription (tests)."""
    _subscriptions.clear()


def manifest_subscriptions(manifest: Path) -> list[Subscription]:
    """The subscriptions a manifest declares."""
    import tomllib

    with open(manifest, "rb") as fh:
        data = tomllib.load(fh)
    provides = (data.get("extension") or {}).get("provides") or []
    name = (data.get("extension") or {}).get("name") or manifest.parent.name
    return [parse(str(name), p) for p in provides if isinstance(p, dict) and p.get("kind") == "log_subscription"]


# -- the cursor ------------------------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(UTC)


def _cursor_model():
    from .db_models import AttestSubscriptionCursor

    return AttestSubscriptionCursor


def _sites_of(logbook: str) -> list[str]:
    """The sites where ``logbook`` has entries, narrowed to what this node serves."""
    from axiom.infra.site_scope import deployment_sites

    from . import store
    from .db_models import AttestChainHead

    with store.session_scope() as s:
        found = sorted(s.execute(select(AttestChainHead.site_id).where(
            AttestChainHead.logbook == logbook, AttestChainHead.seq > 0)).scalars())  # fmt: skip
    served = deployment_sites()
    return [x for x in found if served is None or x in served]


def _head_seq(site: str, logbook: str) -> int:
    from . import gold, store

    with store.session_scope() as s:
        gold.ensure(s)
        v = gold.view()
        return int(s.execute(select(func.max(v.c.seq)).where(
            v.c.site_id == site, v.c.logbook == logbook)).scalar() or 0)  # fmt: skip


def _entries_after(site: str, logbook: str, after: int, limit: int) -> list[dict[str, Any]]:
    """The next entries in sequence order: their reference only (id, digest, seq). What an entry
    says is read through the door, per entry, for the subscriber's identity."""
    from . import gold, store

    with store.session_scope() as s:
        gold.ensure(s)
        v = gold.view()
        rows = s.execute(
            select(v.c.attestation_id, v.c.seq, v.c.digest)
            .where(v.c.site_id == site, v.c.logbook == logbook, v.c.seq > after)
            .order_by(v.c.seq).limit(limit)
        ).all()  # fmt: skip
    return [{"attestation_id": r[0], "seq": int(r[1]), "digest": r[2]} for r in rows]


def _load(sub_id: str, site: str, logbook: str) -> Any | None:
    from . import store

    model = _cursor_model()
    with store.session_scope() as s:
        row = s.get(model, (sub_id, site, logbook))
        if row is None:
            return None
        s.expunge(row)
        return row


def _save(sub_id: str, site: str, logbook: str, **values: Any) -> None:
    from . import store

    model = _cursor_model()
    with store.session_scope() as s:
        row = s.get(model, (sub_id, site, logbook))
        if row is None:
            row = model(subscription_id=sub_id, site_id=site, logbook=logbook, seq=0, attempts=0)
            s.add(row)
        for k, v in values.items():
            setattr(row, k, v)
        s.commit()


# -- the service -----------------------------------------------------------------------------


@dataclass
class TickReport:
    delivered: int = 0
    failed: int = 0
    held: int = 0
    backing_off: int = 0
    skipped: str | None = None
    errors: list[str] = field(default_factory=list)


Invoker = Callable[[Subscription, dict[str, Any]], Any]


def _invoke(sub: Subscription, payload: dict[str, Any]) -> Any:
    """Call the subscription's skill through the chokepoint as its identity (ADR-056)."""
    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skill_dispatch import invoke_capability
    from axiom.infra.skills import SkillContext, default_registry

    reg = default_registry()
    ctx = SkillContext(
        registry=reg, state_dir=get_user_state_dir(), logger=log,
        principal=PrincipalContext(handle=sub.identity, posture="attested", assured=True),
        actor=sub.identity, surface="schedule",
    )  # fmt: skip
    return invoke_capability(reg, sub.skill, payload, ctx, surface="schedule")


def _caller(sub: Subscription, site: str) -> Any:
    from axiom.infra.paths import get_user_state_dir

    from . import doors

    return doors.LogCaller(handle=sub.identity, sites=frozenset({site}), state_dir=Path(get_user_state_dir()))


@dataclass
class SubscriptionService:
    """Delivers new entries to subscribers. ``lease`` makes it single-flight; ``now_fn`` is the
    only clock, so a test drives time."""

    lease: Any
    now_fn: Callable[[], datetime] = _now
    deliver: Invoker = _invoke
    batch: int = 50
    base_delay: float = 5.0
    max_delay: float = 900.0
    woken: bool = True  # the first tick looks, whatever the bus said

    def attach(self, bus: Any) -> Any:
        """Wake on every new entry (``attest.<log>.signed``). Returns the bus subscription."""
        return bus.subscribe("attest.*.signed", lambda *_a, **_k: setattr(self, "woken", True),
                             source="attest.subscriptions")  # fmt: skip

    # -- delivery ----------------------------------------------------------------------------

    def tick(self, now: datetime | None = None) -> TickReport:
        now = now or self.now_fn()
        report = TickReport()
        if self.lease.try_acquire(now) is None:
            report.skipped = "not-leader"
            return report
        self.woken = False
        for sub in all_subscriptions():
            for logbook in self._logs_for(sub):
                # The first time the platform looks at a subscription's log it leaves a marker (no
                # site), so "from now on" means from here, even for a log with no entries yet or a
                # site that gains its first entry later: those entries are new.
                first = _load(sub.id, "", logbook) is None
                if first:
                    _save(sub.id, "", logbook, seq=0, attempts=0, updated_at=now)
                for site in _sites_of(logbook):
                    self._stream(sub, site, logbook, now, report, first=first)
        self.lease.maybe_renew(now)
        return report

    def _logs_for(self, sub: Subscription) -> list[str]:
        out = []
        for lb in registry.all_ids():
            if sub.matches(lb):
                try:
                    registry.get(lb)  # a log a site switch turned off is not there
                except LogbookError:
                    continue
                out.append(lb)
        return out

    def _stream(self, sub: Subscription, site: str, logbook: str, now: datetime, report: TickReport,
                *, first: bool) -> None:
        from .references import LogResolver

        cur = _load(sub.id, site, logbook)
        if cur is None:
            start = _head_seq(site, logbook) if first and sub.start == "now" else 0
            _save(sub.id, site, logbook, seq=start, attempts=0, updated_at=now)
            cur = _load(sub.id, site, logbook)
        if cur.next_attempt_at is not None and now < cur.next_attempt_at:
            report.backing_off += 1
            return
        caller = _caller(sub, site)
        for row in _entries_after(site, logbook, int(cur.seq), self.batch):
            res = LogResolver().resolve(
                {"id": row["attestation_id"], "digest": row["digest"], "site": site, "scope": logbook},
                caller=caller, transport="agent_tool",
            )  # fmt: skip
            if not res.allowed:
                # Not a failure of the subscriber: the cursor holds until the identity may read.
                _save(sub.id, site, logbook, last_error=f"not permitted ({res.code})", updated_at=now)
                report.held += 1
                return
            payload = {"subscription": sub.id, "site": site, "logbook": logbook, "seq": row["seq"],
                       "attestation_id": row["attestation_id"], "record": res.record,
                       "tombstone": res.tombstone, "as_of": res.as_of, "link": res.link}  # fmt: skip
            try:
                result = self.deliver(sub, payload)
                ok, why = bool(getattr(result, "ok", False)), "; ".join(getattr(result, "errors", None) or ["refused"])
            except Exception as exc:  # noqa: BLE001 - a subscriber's failure is delivery state, not a crash
                ok, why = False, f"{type(exc).__name__}: {exc}"
            if ok:
                _save(sub.id, site, logbook, seq=row["seq"], attempts=0, next_attempt_at=None,
                      last_error=None, delivered_at=now, updated_at=now)  # fmt: skip
                report.delivered += 1
                continue
            attempts = int(cur.attempts or 0) + 1
            wait = min(self.max_delay, self.base_delay * (2 ** (attempts - 1)))
            _save(sub.id, site, logbook, attempts=attempts, next_attempt_at=now + timedelta(seconds=wait),
                  last_error=why[:500], updated_at=now)  # fmt: skip
            report.failed += 1
            report.errors.append(f"{sub.id} {logbook}#{row['seq']}: {why}")
            return  # nothing later is delivered while an earlier entry is unacknowledged
        if cur.last_error and not cur.attempts:
            _save(sub.id, site, logbook, last_error=None, updated_at=now)  # a hold that has cleared

    # -- status ------------------------------------------------------------------------------

    def status(self, now: datetime | None = None) -> list[dict[str, Any]]:
        return status(now or self.now_fn())


def status(now: datetime | None = None) -> list[dict[str, Any]]:
    """Each subscription's cursor and lag, per site and log: the last sequence delivered, the
    newest there is, how many entries behind, and why it is not moving when it is not."""
    now = now or _now()
    rows: list[dict[str, Any]] = []
    for sub in all_subscriptions():
        seen = False
        for logbook in [lb for lb in registry.all_ids() if sub.matches(lb)]:
            for site in _sites_of(logbook):
                seen = True
                cur = _load(sub.id, site, logbook)
                head = _head_seq(site, logbook)
                if cur is not None:
                    at = int(cur.seq)
                else:
                    at = head if sub.start == "now" and _load(sub.id, "", logbook) is None else 0
                state = "ok"
                if cur is not None and cur.next_attempt_at is not None and cur.next_attempt_at > now:
                    state = "backing off"
                elif cur is not None and cur.last_error and cur.last_error.startswith("not permitted"):
                    state = "not permitted"
                elif head > at:
                    state = "behind"
                rows.append({
                    "subscription": sub.id, "skill": sub.skill, "identity": sub.identity, "site": site,
                    "logbook": logbook, "cursor": at, "head": head, "lag": max(0, head - at),
                    "state": state, "attempts": int(cur.attempts) if cur is not None else 0,
                    "next_attempt_at": cur.next_attempt_at.isoformat() if cur is not None and cur.next_attempt_at else None,
                    "last_error": cur.last_error if cur is not None else None,
                    "delivered_at": cur.delivered_at.isoformat() if cur is not None and cur.delivered_at else None,
                })  # fmt: skip
        if not seen:
            rows.append({"subscription": sub.id, "skill": sub.skill, "identity": sub.identity, "site": None,
                         "logbook": None, "cursor": 0, "head": 0, "lag": 0, "state": "no entries yet",
                         "attempts": 0, "next_attempt_at": None, "last_error": None,
                         "delivered_at": None})  # fmt: skip
    return rows


@dataclass
class SubscriptionExecutor:
    """Adapts the service to the schedule engine's ``Executor`` seam: a schedule whose action is
    :data:`TICK_ACTION` runs one tick."""

    service: SubscriptionService

    def run(self, action: str, envelope: Any) -> str:
        if action != TICK_ACTION:
            raise ValueError(f"SubscriptionExecutor cannot run action {action!r}")
        report = self.service.tick()
        return f"log-subscriptions:delivered={report.delivered}:failed={report.failed}:held={report.held}"


__all__ = [
    "START_MODES", "TICK_ACTION", "Subscription", "SubscriptionError", "SubscriptionExecutor",
    "SubscriptionService", "TickReport", "all_subscriptions", "manifest_subscriptions", "parse",
    "register", "reset", "status",
]
