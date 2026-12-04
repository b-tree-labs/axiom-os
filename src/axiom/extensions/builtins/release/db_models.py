# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The release schema: the decision ledger and where its ingest stopped (#2390), per ADR-052.

No schema= on the tables: session_for("release") sets the search path, and the migration
names the schema on every op.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, BigInteger, DateTime, Integer, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EXTENSION_SCHEMA = "release"


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


#: JSON on every database, JSONB on Postgres (the runtime database, ADR-174).
JSONDoc = JSON().with_variant(JSONB(), "postgresql")


class DecisionRow(Base):
    """One decision record. Append-only: a row is never updated or deleted."""

    __tablename__ = "lander_decisions"

    #: The record's own id; for a record without one, a digest of what it says.
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    repo: Mapped[str] = mapped_column(String(255), nullable=False)
    pr: Mapped[int] = mapped_column(Integer, nullable=False)
    head_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    reason_code: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    decided_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: The whole record as it was written (``DecisionRecord.to_dict``); the columns above index it.
    body: Mapped[dict] = mapped_column(JSONDoc, nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class IngestCursor(Base):
    """Per repository, the newest run artifact whose records were ingested."""

    __tablename__ = "decision_ingest_cursor"

    repo: Mapped[str] = mapped_column(String(255), primary_key=True)
    last_artifact_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    last_run_id: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
