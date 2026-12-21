# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The conversation's subject log: what earlier answers showed, and which of it is current.

A *subject* (:class:`~.referents.Subject`) is a structured referent: a chart's channels, site and
window, a table's query, a statistics result's parameters, a definition the person typed. The log
keeps, per conversation, an ordered and bounded list of them (:data:`MAX_SUBJECTS`) and which one
is current, so "that window" next week still means what it meant.

**Content-free.** A subject holds the parameters of what was shown and a short label, never a
reading: no value, no row, no point (``Subject.to_dict`` writes only :data:`~.referents.SUBJECT_FIELDS`).

**Stored with the conversation** in the chat extension's own schema (ADR-052, ``session_for("chat")``),
table ``chat_subjects``, one row per subject; the store replaces a conversation's rows in one
transaction. Deleting (archiving) a conversation deletes its subjects. A terminal session keeps its
log on its scope for the life of the process.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass, field
from typing import Any

#: The most subjects one conversation keeps. The oldest goes first; the current one is kept.
MAX_SUBJECTS = 24

#: The log the web route loaded for the turn it serves (the runner puts it on the turn's scope).
REQUEST_LOG: contextvars.ContextVar[Any] = contextvars.ContextVar("chat_request_subjects", default=None)


@dataclass
class SubjectLog:
    """An ordered, bounded list of subjects, the current one, and the choices a question offered."""

    entries: list[Any] = field(default_factory=list)
    current_id: str = ""
    #: the current subject was set by the person (a chip, a choice), not by the last answer
    pinned: bool = False
    #: the ids a clarifying question offered, in order, until the person picks one
    pending_ids: list[str] = field(default_factory=list)

    # -- reading ----------------------------------------------------------------------------------

    def find(self, subject_id: str) -> Any | None:
        return next((s for s in self.entries if s.id == subject_id), None)

    def current(self) -> Any | None:
        return self.find(self.current_id) if self.current_id else None

    def data_subjects(self) -> list[Any]:
        """The subjects that have channels or a window (everything but definitions), oldest first."""
        return [s for s in self.entries if s.kind != "definition"]

    def definitions(self) -> list[Any]:
        return [s for s in self.entries if s.kind == "definition"]

    def pending(self) -> list[Any]:
        return [s for s in (self.find(i) for i in self.pending_ids) if s is not None]

    # -- writing ----------------------------------------------------------------------------------

    def append(self, subject: Any, *, current: bool = True) -> Any:
        """Add ``subject`` (an equal one already here moves to the end) and trim to the bound."""
        same = next((s for s in self.entries if s.kind == subject.kind and s.same_as(subject)), None)
        if same is not None:
            self.entries.remove(same)
            subject.id = same.id
        self.entries.append(subject)
        if current:
            self.current_id = subject.id
            self.pinned = False
        while len(self.entries) > MAX_SUBJECTS:
            oldest = next((s for s in self.entries if s.id != self.current_id), self.entries[0])
            self.entries.remove(oldest)
        self.pending_ids = [i for i in self.pending_ids if self.find(i)]
        return subject

    def set_current(self, subject_id: str, *, pinned: bool = True) -> Any | None:
        """Make ``subject_id`` current (the person chose it); ``None`` when there is no such subject."""
        found = self.find(subject_id)
        if found is None:
            return None
        self.current_id = found.id
        self.pinned = pinned
        self.pending_ids = []
        return found

    def clear_current(self) -> None:
        self.current_id = ""
        self.pinned = False

    def offer(self, subjects: list[Any]) -> None:
        """Keep the choices a clarifying question offered (each in the log, so a pick finds it)."""
        ids = []
        for s in subjects:
            if self.find(s.id) is None:
                self.entries.append(s)
            ids.append(s.id)
        while len(self.entries) > MAX_SUBJECTS:
            self.entries.pop(0)
        self.pending_ids = [i for i in ids if self.find(i)]

    # -- rows -------------------------------------------------------------------------------------

    def to_rows(self) -> list[dict[str, Any]]:
        return [
            {**s.to_dict(), "seq": i, "is_current": s.id == self.current_id,
             "pinned": s.id == self.current_id and self.pinned, "pending": s.id in self.pending_ids}
            for i, s in enumerate(self.entries)
        ]

    @classmethod
    def from_rows(cls, rows: list[dict[str, Any]]) -> SubjectLog:
        from .referents import Subject

        log = cls()
        for row in sorted(rows, key=lambda r: r.get("seq", 0)):
            s = Subject.from_dict(row)
            log.entries.append(s)
            if row.get("is_current"):
                log.current_id = s.id
                log.pinned = bool(row.get("pinned"))
            if row.get("pending"):
                log.pending_ids.append(s.id)
        return log


class SubjectStore:
    """The subject log in the chat schema (``chat_subjects``), per ADR-052.

    ``engine`` is the test seam, as :class:`~axiom.infra.orchestrator.session_db.DatabaseSessionStore`
    has; production writes through ``session_for("chat")``.
    """

    def __init__(self, engine: Any | None = None) -> None:
        self._engine = engine

    def _session(self):
        from contextlib import contextmanager

        if self._engine is None:
            from axiom.infra.db import session_for

            return session_for("chat")

        @contextmanager
        def _local():
            from sqlalchemy.orm import Session as SASession

            with SASession(self._engine) as s:
                yield s

        return _local()

    def load(self, session_id: str) -> SubjectLog:
        from sqlalchemy import select

        from .db_models import ChatSubject

        with self._session() as s:
            rows = s.execute(
                select(ChatSubject).where(ChatSubject.session_id == session_id).order_by(ChatSubject.seq)
            ).scalars().all()
            return SubjectLog.from_rows([
                {**(r.spec or {}), "id": r.subject_id, "kind": r.kind, "source": r.source, "label": r.label,
                 "seq": r.seq, "is_current": r.is_current, "pinned": r.pinned, "pending": r.pending}
                for r in rows
            ])

    def save(self, session_id: str, log: SubjectLog) -> None:
        """Replace the conversation's subjects with ``log``'s, in one transaction."""
        from sqlalchemy import delete

        from .db_models import ChatSubject

        with self._session() as s:
            s.execute(delete(ChatSubject).where(ChatSubject.session_id == session_id))
            for row in log.to_rows():
                spec = {k: v for k, v in row.items()
                        if k not in ("id", "kind", "source", "label", "seq", "is_current", "pinned", "pending")}
                s.add(ChatSubject(
                    session_id=session_id, subject_id=row["id"], seq=row["seq"], kind=row["kind"],
                    source=row["source"][:48], label=(row.get("label") or "")[:240], spec=spec,
                    is_current=row["is_current"], pinned=row["pinned"], pending=row["pending"],
                ))
            s.commit()

    def delete(self, session_id: str) -> None:
        from sqlalchemy import delete

        from .db_models import ChatSubject

        with self._session() as s:
            s.execute(delete(ChatSubject).where(ChatSubject.session_id == session_id))
            s.commit()


__all__ = ["MAX_SUBJECTS", "REQUEST_LOG", "SubjectLog", "SubjectStore"]
