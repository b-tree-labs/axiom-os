# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The corral schema (ADR-052): the site registry's revisions, transitions, lineage edges and validations.

No ``schema=`` on the tables: ``session_for("corral")`` sets the search path, and the migration
names the schema on every op. No column can hold artifact bytes: an artifact is a pointer in
``artifacts`` (CR-R9). Transitions, edges and validations are append-only; the store refuses an
update or a delete of any row (CR-L4).
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, DateTime, Float, Index, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EXTENSION_SCHEMA = "corral"

#: JSON on every database, JSONB on Postgres (the runtime database, ADR-174).
JSONDoc = JSON().with_variant(JSONB(), "postgresql")
#: ``corral:`` + a 200-character name + ``@`` + a 100-character revision.
REF = 320


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class RevisionRow(Base):
    """One immutable revision (spec 2.2). Its state lives in ``transitions``."""

    __tablename__ = "revisions"

    ref: Mapped[str] = mapped_column(String(REF), primary_key=True)
    record_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    kind: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    kind_schema_version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False, index=True)
    revision: Mapped[str] = mapped_column(String(100), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner: Mapped[str] = mapped_column(String(255), nullable=False)
    labels: Mapped[list] = mapped_column(JSONDoc, nullable=False, default=list)
    parents: Mapped[list] = mapped_column(JSONDoc, nullable=False, default=list)
    #: Pointers only: ``{role, uri, sha256, bytes, signature, media_type}``.
    artifacts: Mapped[list] = mapped_column(JSONDoc, nullable=False, default=list)
    kind_fields: Mapped[dict] = mapped_column(JSONDoc, nullable=False, default=dict)
    derived: Mapped[dict] = mapped_column(JSONDoc, nullable=False, default=dict)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    created_by: Mapped[str] = mapped_column(String(255), nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False, default="native")


class TransitionRow(Base):
    """One lifecycle transition (spec 4). Append-only."""

    __tablename__ = "transitions"
    __table_args__ = (Index("ix_transitions_ref_scope", "ref", "scope"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ref: Mapped[str] = mapped_column(String(REF), nullable=False)
    from_state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    to_state: Mapped[str] = mapped_column(String(16), nullable=False)
    by: Mapped[str] = mapped_column(String(255), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    evidence: Mapped[list] = mapped_column(JSONDoc, nullable=False, default=list)
    approval: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    scope: Mapped[str] = mapped_column(String(128), nullable=False, default="registry")


class EdgeRow(Base):
    """One lineage edge (spec 9.2). Written from the chain journal only, or ``legacy`` by an import."""

    __tablename__ = "lineage_edges"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    from_ref: Mapped[str] = mapped_column(String(REF), nullable=False, index=True)
    to_ref: Mapped[str] = mapped_column(String(REF), nullable=False, index=True)
    type: Mapped[str] = mapped_column(String(32), nullable=False)
    journal_entry: Mapped[str | None] = mapped_column(String(128), nullable=True)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="journal")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


class ValidationRow(Base):
    """One placement validation of a revision (spec 2.5), recorded after registration. Append-only."""

    __tablename__ = "validations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ref: Mapped[str] = mapped_column(String(REF), nullable=False, index=True)
    target: Mapped[str] = mapped_column(String(REF), nullable=False)
    hardware_class: Mapped[str] = mapped_column(String(128), nullable=False)
    latency_ms_p99: Mapped[float | None] = mapped_column(Float, nullable=True)
    deadline_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    passed: Mapped[bool] = mapped_column(Boolean, nullable=False)
    #: An artifact pointer to the report, never the report.
    report: Mapped[dict | None] = mapped_column(JSONDoc, nullable=True)
    by: Mapped[str] = mapped_column(String(255), nullable=False)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)


APPEND_ONLY = (RevisionRow, TransitionRow, EdgeRow, ValidationRow)

__all__ = ["APPEND_ONLY", "EXTENSION_SCHEMA", "REF", "Base", "EdgeRow", "JSONDoc", "RevisionRow", "TransitionRow",
           "ValidationRow"]
