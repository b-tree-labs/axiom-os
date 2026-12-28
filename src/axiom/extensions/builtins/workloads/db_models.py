# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The workloads schema: workloads and their receipt chains (ADR-052).

No ``schema=`` on the tables: ``session_for("workloads")`` sets the search path,
and the migration names the schema on every op. Execution targets are not here:
they belong to the registry (ADR-294) and this extension keeps them in memory.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EXTENSION_SCHEMA = "workloads"


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


#: JSON on every database, JSONB on Postgres (the runtime database, ADR-174).
JSONDoc = JSON().with_variant(JSONB(), "postgresql")


class WorkloadRow(Base):
    """One workload. The columns index ``body``, which is the whole entry as it was written."""

    __tablename__ = "workloads"
    __table_args__ = (UniqueConstraint("origin", "idempotency_key", name="uq_workloads_origin_key"),)

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    origin: Mapped[str] = mapped_column(String(255), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(128), nullable=False)
    state: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    target_id: Mapped[str] = mapped_column(String(255), nullable=False, default="", index=True)
    run_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    parent: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    body: Mapped[dict] = mapped_column(JSONDoc, nullable=False)


class ReceiptRow(Base):
    """One state receipt. Append-only: a row is never updated or deleted."""

    __tablename__ = "workload_receipts"

    workload_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    previous: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    body: Mapped[dict] = mapped_column(JSONDoc, nullable=False)


__all__ = ["EXTENSION_SCHEMA", "Base", "JSONDoc", "ReceiptRow", "WorkloadRow"]
