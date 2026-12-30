# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The site registry's store, behind one session seam (ADR-052).

Production binds ``axiom.infra.db.session_for("corral")``; tests bind SQLite through
:func:`set_provider`. Nothing else opens a session on these tables. Every row is append-only:
a flush that would update or delete a revision, a transition, an edge or a validation is refused
with ``read_only``. A revision's state is the last transition in its scope.

Registration lands at ``candidate``. Transitions go through :mod:`.lifecycle` (a person and a
matching plan hash to reach ``staged``), and staging a revision supersedes the earlier staged
revision of the same name in the same scope, in the same commit.
"""

from __future__ import annotations

import contextlib
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from . import lifecycle, refs
from .db_models import APPEND_ONLY, RevisionRow, TransitionRow
from .errors import Refused
from .records import Revision, check_not_conflicting
from .sources import Entry, register_source


def _default_provider() -> AbstractContextManager[Any]:
    from axiom.infra.db import session_for

    return session_for("corral")


_provider: Callable[[], AbstractContextManager[Any]] = _default_provider


def set_provider(provider: Callable[[], AbstractContextManager[Any]] | None) -> None:
    """Bind the session provider (tests inject SQLite here); ``None`` restores the default."""
    global _provider
    _provider = provider or _default_provider


@contextlib.contextmanager
def session_scope() -> Iterator[Any]:
    with _provider() as session:
        yield session


@event.listens_for(Session, "before_flush")
def _append_only(session: Session, flush_context: Any, instances: Any) -> None:
    for obj in list(session.dirty) + list(session.deleted):
        if isinstance(obj, APPEND_ONLY) and (obj in session.deleted or session.is_modified(obj)):
            raise Refused("read_only", f"corral rows are append-only; a {type(obj).__name__} is never edited or "
                                       "deleted (record a new transition or revision instead)")


def _row(rev: Revision) -> RevisionRow:
    d = rev.to_dict()
    return RevisionRow(**{k: d[k] for k in (
        "ref", "record_type", "kind", "kind_schema_version", "name", "revision", "title", "description", "owner",
        "labels", "parents", "artifacts", "kind_fields", "derived", "content_sha256", "created_by", "source")},
        created_at=rev.created_at)


def _aware(at: datetime) -> datetime:
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at


def _revision(row: RevisionRow) -> Revision:
    return Revision.from_dict({c: getattr(row, c) for c in RevisionRow.__table__.columns.keys()}  # noqa: SIM118
                              | {"created_at": _aware(row.created_at)})


def _transition(row: TransitionRow) -> lifecycle.Transition:
    return lifecycle.Transition(ref=row.ref, from_state=row.from_state, to_state=row.to_state, by=row.by,
                                at=_aware(row.at), evidence=tuple(row.evidence or ()), approval=row.approval,
                                reason=row.reason, scope=row.scope)


def _t_row(t: lifecycle.Transition) -> TransitionRow:
    return TransitionRow(ref=t.ref, from_state=t.from_state, to_state=t.to_state, by=t.by, at=t.at,
                         evidence=list(t.evidence), approval=t.approval, reason=t.reason, scope=t.scope)


def _state(s: Any, ref: str, scope: str) -> str | None:
    last = (s.query(TransitionRow).filter_by(ref=ref, scope=scope).order_by(TransitionRow.id.desc()).first())
    return last.to_state if last else None


def register(rev: Revision, *, now: datetime | None = None, evidence: Iterable[str] = ()) -> bool:
    """Store a revision at ``candidate``. ``False`` when the same content is already there; refuses other content."""
    with session_scope() as s:
        existing = s.get(RevisionRow, rev.ref)
        if existing is not None:
            check_not_conflicting(rev, existing=_revision(existing))
            return False
        s.add(_row(rev))
        s.add(_t_row(lifecycle.registered(rev.ref, by=rev.created_by, now=now, evidence=evidence)))
        s.commit()
        return True


def transition(plan: lifecycle.Plan, *, approval: Mapping[str, Any] | None = None,
               now: datetime | None = None) -> lifecycle.Transition:
    """Apply one planned transition, and the supersessions staging implies, in one commit."""
    t = lifecycle.apply(plan, approval=approval, now=now)
    with session_scope() as s:
        if s.get(RevisionRow, t.ref) is None:
            raise Refused("illegal_transition", f"{t.ref} is not registered here", "ref")
        current = _state(s, t.ref, t.scope)
        if current != t.from_state:
            raise Refused("illegal_transition", f"{t.ref} is {current or 'unregistered'}, not {t.from_state}", "from")
        s.add(_t_row(t))
        if t.to_state == "staged":
            name = refs.parse(t.ref).name
            siblings = [r.ref for r in s.query(RevisionRow).filter_by(name=name)]
            states = {r: _state(s, r, t.scope) for r in siblings}
            for sup in lifecycle.supersede(t.ref, states=states, by=t.by, now=t.at, scope=t.scope):
                s.add(_t_row(sup))
        s.commit()
    return t


def state(ref: str, scope: str = lifecycle.REGISTRY_SCOPE) -> str | None:
    with session_scope() as s:
        return _state(s, ref, scope)


class StoreSource:
    """The site registry as a lookup source. It is the writable registry, so it is verified by construction."""

    name = "store"
    verified = True
    confirmation = None
    copy_id = None
    segment = None

    def entries(self) -> list[Entry]:
        with session_scope() as s:
            history: dict[str, list[lifecycle.Transition]] = defaultdict(list)
            for row in s.query(TransitionRow).order_by(TransitionRow.id):
                history[row.ref].append(_transition(row))
            return [Entry(_revision(r), tuple(history[r.ref]))
                    for r in s.query(RevisionRow).order_by(RevisionRow.ref)]


register_source("store", lambda options: StoreSource())

__all__ = ["StoreSource", "register", "session_scope", "set_provider", "state", "transition"]
