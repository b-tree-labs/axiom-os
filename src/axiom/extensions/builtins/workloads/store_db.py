# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The workload store in the extension's own schema (ADR-052).

The same interface as the in-memory store. Production binds
``axiom.infra.db.session_for("workloads")``; tests bind a throwaway database
through :func:`set_provider`. A workload and the receipt for its change are
written in one transaction. Receipt rows are only ever inserted.

Execution targets are not stored here. They belong to the registry (ADR-294),
so this store keeps them in memory, as the in-memory store does.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager
from datetime import UTC, datetime
from typing import Any

from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState
from axiom.extensions.builtins.workloads.db_models import ReceiptRow, WorkloadRow
from axiom.extensions.builtins.workloads.receipts import StateReceipt
from axiom.extensions.builtins.workloads.store import (
    StoreViews,
    WorkloadEntry,
    check_annotation,
    check_append,
    entry_from_document,
    entry_to_document,
)

EXTENSION = "workloads"


def _default_provider() -> AbstractContextManager[Any]:
    from axiom.infra.db import session_for

    return session_for(EXTENSION)


_provider: Callable[[], AbstractContextManager[Any]] = _default_provider


def set_provider(provider: Callable[[], AbstractContextManager[Any]]) -> None:
    """Bind the session provider (tests bind a throwaway database here)."""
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


def _fill(row: WorkloadRow, entry: WorkloadEntry) -> None:
    w = entry.workload
    row.origin = w.origin
    row.idempotency_key = w.idempotency_key
    row.kind = w.kind
    row.state = w.state.value
    row.target_id = entry.target_id
    row.run_id = w.run_id
    row.parent = w.parent
    row.recorded_at = entry.recorded_at
    row.updated_at = datetime.now(UTC)
    row.body = entry_to_document(entry)


class DbWorkloadStore(StoreViews):
    """Workloads and receipt chains in ``workloads`` and ``workload_receipts``."""

    def record(self, entry: WorkloadEntry, receipt: StateReceipt) -> None:
        w = entry.workload
        with session_scope() as session:
            chain = self._chain(session, w.id)
            holder = (
                session.query(WorkloadRow.id)
                .filter(WorkloadRow.origin == w.origin, WorkloadRow.idempotency_key == w.idempotency_key)
                .scalar()
            )
            check_append(entry, receipt, chain, holder)
            row = session.get(WorkloadRow, w.id)
            if row is None:
                row = WorkloadRow(id=w.id)
                session.add(row)
            _fill(row, entry)
            session.add(
                ReceiptRow(
                    workload_id=w.id,
                    seq=receipt.seq,
                    digest=receipt.digest,
                    previous=receipt.previous,
                    state=receipt.state,
                    at=receipt.at,
                    body=receipt.to_dict(),
                )
            )
            session.commit()

    def annotate(self, entry: WorkloadEntry) -> None:
        with session_scope() as session:
            row = session.get(WorkloadRow, entry.workload.id)
            check_annotation(entry, entry_from_document(row.body) if row is not None else None)
            _fill(row, entry)
            session.commit()

    def get(self, workload_id: str) -> WorkloadEntry | None:
        with session_scope() as session:
            row = session.get(WorkloadRow, workload_id)
            return entry_from_document(row.body) if row is not None else None

    def by_offer(self, origin: str, idempotency_key: str) -> WorkloadEntry | None:
        with session_scope() as session:
            row = (
                session.query(WorkloadRow)
                .filter(WorkloadRow.origin == origin, WorkloadRow.idempotency_key == idempotency_key)
                .one_or_none()
            )
            return entry_from_document(row.body) if row is not None else None

    def by_run(self, run_id: str) -> WorkloadEntry | None:
        with session_scope() as session:
            row = session.query(WorkloadRow).filter(WorkloadRow.run_id == run_id).one_or_none()
            return entry_from_document(row.body) if row is not None else None

    def list(
        self,
        *,
        state: TaskState | None = None,
        target_id: str | None = None,
        parent: str | None = None,
    ) -> list[WorkloadEntry]:
        with session_scope() as session:
            query = session.query(WorkloadRow.body)
            if state is not None:
                query = query.filter(WorkloadRow.state == state.value)
            if target_id is not None:
                query = query.filter(WorkloadRow.target_id == target_id)
            if parent is not None:
                query = query.filter(WorkloadRow.parent == parent)
            rows = query.order_by(WorkloadRow.recorded_at, WorkloadRow.id).all()
            return [entry_from_document(row[0]) for row in rows]

    def receipts(self, workload_id: str) -> list[StateReceipt]:
        with session_scope() as session:
            return self._chain(session, workload_id)

    @staticmethod
    def _chain(session: Any, workload_id: str) -> list[StateReceipt]:
        rows = (
            session.query(ReceiptRow.body)
            .filter(ReceiptRow.workload_id == workload_id)
            .order_by(ReceiptRow.seq)
            .all()
        )
        return [StateReceipt.from_dict(row[0]) for row in rows]


__all__ = ["DbWorkloadStore", "reset_provider", "session_scope", "set_provider"]
