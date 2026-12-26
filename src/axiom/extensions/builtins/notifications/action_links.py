# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Signed action links: a notice's buttons, safe to put in an email (prd-notices §6 AC).

A link in a notice is an approval token (ADR-20261208-1913 D9). It is bound to one
incident, one action, one recipient and one tenant, carries the epoch of the home that
issued it, works once and expires (72 hours by default) (NT-AC-1).

Opening a link never acts (NT-AC-2). Mail scanners and link previews fetch every URL in a
message, so a GET that acted would act for nobody. :meth:`NoticeActions.look` only reads;
:meth:`NoticeActions.confirm`, called by the confirm page's POST, is the one path that acts.

A used or expired link explains itself (NT-AC-6); who used it is shown only to a viewer
who is signed in (the confirm route decides that).

Security, in the order a link is checked:

- A link is ``<id>.<secret>``. The id is looked up; the secret is compared, in constant
  time, against the SHA-256 kept for it. The secret itself is never stored or logged.
- A link acts only for the person it was sent to: a forwarded link cannot act as someone
  else, and trying does not spend it.
- Single use is one conditional update (``used_at IS NULL``), so two presses cannot both
  act. If the action itself is refused (a closed incident cannot be snoozed), the claim is
  released and the link still works.

Every instant is UTC; times a person reads go through :mod:`..times`.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from sqlalchemy import update
from sqlalchemy.orm import Session as _SASession

from .db_models import ActionLinkRow
from .times import as_utc

#: Where a link lands: the web gate's public mount (the link is the credential).
CONFIRM_PATH = "/gate/notices/act"

#: NT-AC-1: a link expires 72 hours after it is issued, unless the caller says otherwise.
DEFAULT_TTL = timedelta(hours=72)

#: What a link may do, each an action the incident stage already has.
ACTIONS = ("handle", "resolve", "snooze", "explain")

LinkState = Literal["ready", "used", "expired", "superseded", "unknown"]
Result = Literal[
    "done", "used", "expired", "superseded", "unknown", "sign_in", "not_yours", "failed"
]


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _aware(value: datetime | None) -> datetime | None:
    """SQLite returns naive datetimes; every stored instant is UTC."""
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _split(token: str) -> tuple[str, str] | None:
    link_id, sep, secret = (token or "").partition(".")
    if not sep or not link_id or not secret:
        return None
    return link_id, secret


@dataclass(frozen=True)
class ActionLink:
    """What is kept for a link. The secret is not here."""

    id: str
    incident_id: str
    action: str
    params: dict[str, Any]
    recipient: str
    tenant: str
    epoch: int
    zone: str
    issued_at: datetime
    expires_at: datetime
    used_at: datetime | None = None
    used_by: str = ""
    used_via: str = ""


def _to_link(row: ActionLinkRow) -> ActionLink:
    return ActionLink(
        id=row.id,
        incident_id=row.incident_id,
        action=row.action,
        params=dict(row.params or {}),
        recipient=row.recipient,
        tenant=row.tenant or "",
        epoch=int(row.epoch or 0),
        zone=row.zone or "UTC",
        issued_at=_aware(row.issued_at),  # type: ignore[arg-type]
        expires_at=_aware(row.expires_at),  # type: ignore[arg-type]
        used_at=_aware(row.used_at),
        used_by=row.used_by or "",
        used_via=row.used_via or "",
    )


class ActionLinkStore:
    """Action links in HERALD's own schema (ADR-052: through ``session_for``)."""

    def __init__(self, engine=None, *, clock: Callable[[], datetime] | None = None) -> None:
        #: Injected only by tests; production goes through ``session_for``.
        self._engine = engine
        self._clock = clock or (lambda: datetime.now(UTC))

    @contextmanager
    def _session(self):
        if self._engine is not None:
            with _SASession(self._engine) as session:
                yield session
            return
        from axiom.infra.db import session_for

        with session_for("notifications") as session:
            yield session

    def add(self, link: ActionLink, *, secret: str) -> None:
        with self._session() as s:
            s.add(
                ActionLinkRow(
                    id=link.id,
                    digest=_digest(secret),
                    incident_id=link.incident_id,
                    action=link.action,
                    params=dict(link.params),
                    recipient=link.recipient,
                    tenant=link.tenant,
                    epoch=link.epoch,
                    zone=link.zone,
                    issued_at=link.issued_at,
                    expires_at=link.expires_at,
                    used_at=None,
                    used_by="",
                    used_via="",
                )
            )
            s.commit()

    def find(self, token: str) -> ActionLink | None:
        """The link ``token`` names, or ``None`` when it names none. One answer for an
        unknown id and a wrong secret, so a guess learns nothing."""
        parts = _split(token)
        if parts is None:
            return None
        link_id, secret = parts
        with self._session() as s:
            row = s.get(ActionLinkRow, link_id)
            if row is None:
                # Still hash, so an unknown id costs what a known one does.
                hmac.compare_digest(_digest(secret), "0" * 64)
                return None
            if not hmac.compare_digest(str(row.digest), _digest(secret)):
                return None
            return _to_link(row)

    def claim(self, link_id: str, *, by: str, via: str) -> bool:
        """Spend the link, once. True only for the one call that spent it."""
        now = self._clock()
        with self._session() as s:
            result = s.execute(
                update(ActionLinkRow)
                .where(ActionLinkRow.id == link_id)
                .where(ActionLinkRow.used_at.is_(None))
                .where(ActionLinkRow.expires_at > now)
                .values(used_at=now, used_by=by, used_via=via)
            )
            s.commit()
            return result.rowcount == 1

    def release(self, link_id: str, *, by: str) -> None:
        """Undo a claim whose action was refused, so the link still works."""
        with self._session() as s:
            s.execute(
                update(ActionLinkRow)
                .where(ActionLinkRow.id == link_id)
                .where(ActionLinkRow.used_by == by)
                .values(used_at=None, used_by="", used_via="")
            )
            s.commit()


@dataclass(frozen=True)
class LinkView:
    """What a link is now, for the confirm page. Reading it changes nothing."""

    state: LinkState
    link: ActionLink | None = None
    item_url: str = ""


@dataclass(frozen=True)
class Outcome:
    result: Result
    view: LinkView = field(default_factory=lambda: LinkView("unknown"))
    detail: str = ""


class NoticeActions:
    """Mint links for a notice, show what one would do, and act on confirm."""

    def __init__(
        self,
        links: ActionLinkStore,
        stage,
        *,
        clock: Callable[[], datetime] | None = None,
        base_url: str | None = None,
        current_epoch: Callable[[str], int] | None = None,
        ttl: timedelta = DEFAULT_TTL,
    ) -> None:
        self._links = links
        self._stage = stage
        self._clock = clock or (lambda: datetime.now(UTC))
        self._base_url = base_url
        #: The tenant home's current epoch. Until the fenced lease lands (prd-notices
        #: P0.1, P6.8) every home is at epoch 0.
        self.current_epoch: Callable[[str], int] = current_epoch or (lambda tenant: 0)
        self._ttl = ttl

    # ── mint ─────────────────────────────────────────────────────────────
    def mint(
        self,
        incident_id: str,
        action: str,
        *,
        recipient: str,
        tenant: str = "",
        epoch: int | None = None,
        params: dict[str, Any] | None = None,
        zone: str = "UTC",
        ttl: timedelta | None = None,
    ) -> str:
        """A new link, returned once. Only its hash is kept."""
        if action not in ACTIONS:
            raise ValueError(f"no action {action!r}; a link may {', '.join(ACTIONS)}")
        if not recipient.startswith("@"):
            raise ValueError("a link is for one person, named by their handle")
        if self._stage.store.get(incident_id) is None:
            raise KeyError(incident_id)
        params = dict(params or {})
        if action == "snooze":
            as_utc(datetime.fromisoformat(str(params.get("until", ""))), "snooze until")
        if action == "explain" and not params.get("by"):
            raise ValueError("an explain link names the cause that explains the incident")
        now = as_utc(self._clock(), "now")
        link = ActionLink(
            id=secrets.token_urlsafe(12),
            incident_id=incident_id,
            action=action,
            params=params,
            recipient=recipient,
            tenant=tenant,
            epoch=self.current_epoch(tenant) if epoch is None else int(epoch),
            zone=zone or "UTC",
            issued_at=now,
            expires_at=now + (ttl or self._ttl),
        )
        secret = secrets.token_urlsafe(32)
        self._links.add(link, secret=secret)
        return f"{link.id}.{secret}"

    def url(self, token: str) -> str:
        return f"{self._base().rstrip('/')}{CONFIRM_PATH}/{token}"

    # ── look (never acts) ────────────────────────────────────────────────
    def look(self, token: str) -> LinkView:
        link = self._links.find(token)
        if link is None:
            return LinkView("unknown")
        return LinkView(self._state(link), link, self._item_url(link.incident_id))

    def _state(self, link: ActionLink) -> LinkState:
        if link.used_at is not None:
            return "used"
        if self._clock() >= link.expires_at:
            return "expired"
        if link.epoch < self.current_epoch(link.tenant):
            return "superseded"
        return "ready"

    # ── confirm (the POST) ───────────────────────────────────────────────
    def confirm(self, token: str, *, person: str, via: str = "email") -> Outcome:
        view = self.look(token)
        if view.state != "ready" or view.link is None:
            return Outcome(view.state, view)  # type: ignore[arg-type]
        link = view.link
        if not person:
            return Outcome("sign_in", view)
        if person != link.recipient:
            return Outcome("not_yours", view)
        if not self._links.claim(link.id, by=person, via=via):
            return Outcome(self.look(token).state, self.look(token))  # type: ignore[arg-type]
        try:
            self._run(link, person)
        except (ValueError, KeyError) as exc:
            self._links.release(link.id, by=person)
            return Outcome("failed", self.look(token), detail=str(exc))
        return Outcome("done", self.look(token))

    def _run(self, link: ActionLink, person: str) -> None:
        stage, p = self._stage, link.params
        if link.action == "handle":
            stage.handle(link.incident_id, by=person, how=str(p.get("how") or ""))
        elif link.action == "resolve":
            stage.resolve(link.incident_id, by=person, note=str(p.get("note") or ""))
        elif link.action == "snooze":
            until = as_utc(datetime.fromisoformat(str(p["until"])), "snooze until")
            stage.snooze(link.incident_id, person, until, expected=bool(p.get("expected")))
        elif link.action == "explain":
            stage.explain(link.incident_id, by=str(p["by"]))
        else:  # pragma: no cover - mint refuses anything else
            raise ValueError(f"no action {link.action!r}")

    # ── helpers ──────────────────────────────────────────────────────────
    def _base(self) -> str:
        if self._base_url is not None:
            return self._base_url
        from .channel_config import public_base_url

        return public_base_url() or ""

    def _item_url(self, incident_id: str) -> str:
        inc = self._stage.store.get(incident_id)
        if inc is None:
            return ""
        from .alerts.render import incident_url

        return incident_url(inc, self._base())


def notice_actions() -> NoticeActions:
    """The node's notice actions, over its own store. Tests replace this."""
    from .incidents.stage import IncidentStage
    from .incidents.store import IncidentStore

    return NoticeActions(ActionLinkStore(), IncidentStage(IncidentStore()))


__all__ = [
    "ACTIONS",
    "CONFIRM_PATH",
    "DEFAULT_TTL",
    "ActionLink",
    "ActionLinkStore",
    "LinkView",
    "NoticeActions",
    "Outcome",
    "notice_actions",
]
