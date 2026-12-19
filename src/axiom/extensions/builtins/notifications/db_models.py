# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""SQLAlchemy models for the ``notifications`` schema.

Per spec-axiom-notifications §8 + spec-governance-fabric §8.3 + ADR-052:
the HERALD primitive owns ``notifications.*``. The Postgres tables ship
unused at SEC-1 (the in-memory store covers all SEC-1 tests); HERALD-2
swaps the store via ``axiom.infra.db.session_for("notifications")``.

The schema is locked here so HERALD-2 ships with a deterministic
migration history rather than a fresh DDL pass.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

EXTENSION_SCHEMA = "notifications"


class Base(DeclarativeBase):
    pass


class DeliveryReceipt(Base):
    """One row per ``send()`` invocation. Spec §8."""

    __tablename__ = "delivery_receipts"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    envelope_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    intent: Mapped[str] = mapped_column(String, nullable=False, index=True)
    actor: Mapped[str] = mapped_column(String, nullable=False, index=True)
    recipient: Mapped[str] = mapped_column(String, nullable=False, index=True)
    classification: Mapped[str] = mapped_column(String, nullable=False)
    priority: Mapped[str] = mapped_column(String, nullable=False)
    channel_selected: Mapped[str | None] = mapped_column(String, nullable=True)
    outcome: Mapped[str] = mapped_column(String, nullable=False)
    """pending|succeeded|failed|denied|expired."""
    vendor_correlation: Mapped[str | None] = mapped_column(String, nullable=True)
    correlation_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    routing_rationale: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    fragment_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )


class NotificationsInbox(Base):
    """Per-recipient row. Spec §1 + §8."""

    __tablename__ = "notifications_inbox"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    receipt_id: Mapped[str] = mapped_column(
        String,
        ForeignKey("delivery_receipts.id"),
        nullable=False,
        index=True,
    )
    recipient: Mapped[str] = mapped_column(String, nullable=False, index=True)
    classification: Mapped[str] = mapped_column(String, nullable=False)
    priority: Mapped[str] = mapped_column(String, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    body_ref: Mapped[str | None] = mapped_column(String, nullable=True)
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String, nullable=True)
    """WHO took it up. Null until acknowledged.

    `acknowledged_at` alone is unambiguous only while "the recipient is the
    only possible answerer" holds — which group recipients end. Recorded now,
    before there are rows whose acknowledger could no longer be determined."""
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    muted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )


class Thread(Base):
    """correlation_id ↔ vendor thread mapping. Spec §3.

    ``receipt_id`` is nullable: an in-thread answer mints a correlation with no
    delivery receipt behind it. ``actor`` and ``token`` are what a reply binds
    back to; ``resolved_at`` lets a reply act once, and ``claim_id`` names the
    claim that holds it, so only that claim can reopen it."""

    __tablename__ = "threads"

    correlation_id: Mapped[str] = mapped_column(String, primary_key=True)
    receipt_id: Mapped[str | None] = mapped_column(
        String,
        ForeignKey("delivery_receipts.id"),
        nullable=True,
        index=True,
    )
    channel: Mapped[str] = mapped_column(String, nullable=False)
    vendor_thread_id: Mapped[str | None] = mapped_column(String, nullable=True)
    actor: Mapped[str | None] = mapped_column(String, nullable=True)
    token: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    claim_id: Mapped[str | None] = mapped_column(String, nullable=True)
    cross_channel: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )


class ChannelPreference(Base):
    """Per-recipient per-class channel ordering. Spec §8."""

    __tablename__ = "channel_preferences"

    recipient: Mapped[str] = mapped_column(String, primary_key=True)
    classification: Mapped[str] = mapped_column(String, primary_key=True)
    priority: Mapped[str] = mapped_column(String, primary_key=True)
    ordered_channels: Mapped[list] = mapped_column(JSON, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )


class ChannelRegistryRow(Base):
    """Recipient → channel-address (via vault ref). Spec §8."""

    __tablename__ = "channel_registry"

    recipient: Mapped[str] = mapped_column(String, primary_key=True)
    channel: Mapped[str] = mapped_column(String, primary_key=True)
    address_ref: Mapped[str] = mapped_column(String, nullable=False)
    """Name of the vault.secret_refs entry; NEVER plaintext."""
    classification: Mapped[str] = mapped_column(String, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )


class DedupLog(Base):
    """Sliding-window idempotency per fabric §6.1."""

    __tablename__ = "dedup_log"

    primitive: Mapped[str] = mapped_column(String, primary_key=True, default="notifications")
    actor: Mapped[str] = mapped_column(String, primary_key=True)
    dedup_key: Mapped[str] = mapped_column(String, primary_key=True)
    receipt_id: Mapped[str] = mapped_column(String, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class IncidentRow(Base):
    """One cause, as the incident stage holds it (ADR-249 D2, ADR-252).

    A notification sent with a ``cause`` lands here instead of going out. The
    stage is stateful and its senders run in other processes, so everything it
    decides from lives here: a restart loses no incident and no hold window.
    One row per fingerprint; a recurrence reopens the row rather than adding
    one, so an incident's history stays in one place.
    """

    __tablename__ = "incidents"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    area: Mapped[str] = mapped_column(String, nullable=False)
    kind: Mapped[str] = mapped_column(String, nullable=False)
    action: Mapped[str] = mapped_column(String, nullable=False)
    error_class: Mapped[str] = mapped_column(String, nullable=False)
    priority: Mapped[str] = mapped_column(String, nullable=False)
    owner_agent: Mapped[str] = mapped_column(String, nullable=False, default="")
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    remedy: Mapped[str] = mapped_column(String, nullable=False, default="")
    unmet: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    delivery: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    """How the held notification goes out: recipient, classification, intent."""
    subjects: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    first_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_seen: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    state: Mapped[str] = mapped_column(String, nullable=False, index=True)
    hold_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    evidence_refs: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    reopened: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    notified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)
    display: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    """What a person reads instead of keys: subject names and start times, and when
    each unmet requirement may be expected (prd-notices §8). Null on older rows."""
    suppression: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    """What suppression reads: when it was last sent and at what priority, who has it in
    hand, why it is quiet, what explains it, and the last send decision (prd-notices
    NT-SL-3). Null on older rows."""
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    """When it last became ``healed`` or ``resolved``; what the digest reads."""
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        nullable=False,
    )


class ActionLinkRow(Base):
    """One action link in a notice (prd-notices NT-AC-1, NT-AC-2, NT-AC-6).

    A link names one incident, one action, one recipient and one tenant, and the epoch
    of the home that issued it. Only a hash of its secret is kept: the secret exists
    once, in the link a person was sent. ``used_at`` is set by one conditional update,
    so two presses of the confirm button cannot both act.
    """

    __tablename__ = "action_links"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    """The public half of the link; not a credential on its own."""
    digest: Mapped[str] = mapped_column(String, nullable=False)
    """SHA-256 of the secret half, hex."""
    incident_id: Mapped[str] = mapped_column(String, nullable=False, index=True)
    action: Mapped[str] = mapped_column(String, nullable=False)
    params: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    recipient: Mapped[str] = mapped_column(String, nullable=False)
    tenant: Mapped[str] = mapped_column(String, nullable=False, default="")
    epoch: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    zone: Mapped[str] = mapped_column(String, nullable=False, default="UTC")
    """The recipient's time zone, for showing times; every stored instant is UTC."""
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    used_by: Mapped[str] = mapped_column(String, nullable=False, default="")
    used_via: Mapped[str] = mapped_column(String, nullable=False, default="")


__all__ = [
    "ActionLinkRow",
    "Base",
    "ChannelPreference",
    "ChannelRegistryRow",
    "DedupLog",
    "DeliveryReceipt",
    "EXTENSION_SCHEMA",
    "IncidentRow",
    "NotificationsInbox",
    "Thread",
]
