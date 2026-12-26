# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The decision ledger in the release extension's own schema (#2390, ADR-052).

The same two methods as the file store (``append``, ``records``), plus where the artifact
ingest stopped. Production binds ``axiom.infra.db.session_for("release")``; tests bind SQLite
through :func:`set_provider`. Rows are only ever inserted: appending a record that is already
there adds nothing, so an ingest can be repeated.
"""

from __future__ import annotations

import contextlib
import hashlib
from collections.abc import Callable, Iterator, Sequence
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any

from axiom.extensions.builtins.release.db_models import DecisionRow, IngestCursor
from axiom.extensions.builtins.release.lander.decisions import DecisionRecord


def _default_provider() -> AbstractContextManager[Any]:
    from axiom.infra.db import session_for

    return session_for("release")


_provider: Callable[[], AbstractContextManager[Any]] = _default_provider


def set_provider(provider: Callable[[], AbstractContextManager[Any]]) -> None:
    """Bind the session provider (tests inject SQLite here)."""
    global _provider
    _provider = provider


def reset_provider() -> None:
    global _provider
    _provider = _default_provider


@contextlib.contextmanager
def session_scope() -> Iterator[Any]:
    """A session from the bound provider. Caller commits."""
    with _provider() as session:
        yield session


def record_key(record: DecisionRecord) -> str:
    """What makes a record itself: its id, or for a record without one, what it says."""
    if record.id:
        return record.id[:40]
    said = "|".join(
        (record.repo, str(record.pr), record.head_sha, record.decision, record.reason_code, record.decided_at)
    )
    return hashlib.sha1(said.encode("utf-8"), usedforsecurity=False).hexdigest()


def _moment(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(UTC)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


class DbDecisionLedger:
    """Decision records in ``lander_decisions``."""

    def append(self, records: Sequence[DecisionRecord]) -> int:
        """Insert the records that are not there yet. Returns how many were added."""
        wanted: dict[str, DecisionRecord] = {}
        for record in records:
            wanted.setdefault(record_key(record), record)
        if not wanted:
            return 0
        with session_scope() as session:
            present = {
                row[0] for row in session.query(DecisionRow.id).filter(DecisionRow.id.in_(list(wanted))).all()
            }
            added = 0
            for key, record in wanted.items():
                if key in present:
                    continue
                session.add(
                    DecisionRow(
                        id=key,
                        repo=record.repo,
                        pr=record.pr,
                        head_sha=record.head_sha[:64],
                        decision=record.decision[:16],
                        reason_code=record.reason_code[:64],
                        decided_at=_moment(record.decided_at),
                        body=record.to_dict(),
                    )
                )
                added += 1
            session.commit()
            return added

    def records(self, repo: str | None = None) -> list[DecisionRecord]:
        with session_scope() as session:
            query = session.query(DecisionRow.body)
            if repo is not None:
                query = query.filter(DecisionRow.repo == repo)
            rows = query.order_by(DecisionRow.decided_at, DecisionRow.repo, DecisionRow.pr, DecisionRow.id).all()
            return [DecisionRecord.from_dict(row[0]) for row in rows]

    def cursor(self, repo: str) -> tuple[int, int]:
        """``(last artifact id, last run id)`` ingested for ``repo``; zeros when none was."""
        with session_scope() as session:
            row = session.get(IngestCursor, repo)
            return (int(row.last_artifact_id), int(row.last_run_id)) if row is not None else (0, 0)

    def advance_cursor(self, repo: str, artifact_id: int, run_id: int) -> None:
        """Remember the newest artifact ingested. It only moves forward."""
        with session_scope() as session:
            row = session.get(IngestCursor, repo)
            if row is None:
                session.add(IngestCursor(repo=repo, last_artifact_id=artifact_id, last_run_id=run_id))
            elif artifact_id > int(row.last_artifact_id):
                row.last_artifact_id = artifact_id
                row.last_run_id = run_id
                row.updated_at = datetime.now(UTC)
            session.commit()


__all__ = ["DbDecisionLedger", "record_key", "reset_provider", "session_scope", "set_provider"]
