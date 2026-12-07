# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``approved`` is a stored state of a follow-up (ADR-298).

Expand-only: two nullable columns (``approved_by``, ``approved_at``) and the
state check widened to admit ``approved``. Nothing is dropped or renamed; the
replaced check is strictly wider, so rows valid before stay valid and a
release that predates this one still reads and writes every row it knows.

Backfill: a follow-up whose journal already carries an ``approved`` event (the
pre-ADR-298 ``followup_mark``) takes its approver and time from the earliest
such event. One not yet closed moves to ``approved``; a closed one keeps
``done``. A scheduler row left armed for a backfilled follow-up fires once and
finds nothing to do. Every op names ``schema=SCHEMA`` (see 0001).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-01
"""

from __future__ import annotations

from typing import Any

import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

SCHEMA = "program"

_WIDE = "state IN ('open','due','acknowledged','snoozed','approved','done','expired')"
_NARROW = "state IN ('open','due','acknowledged','snoozed','done','expired')"


def backfill(bind: Any, *, schema: str | None = SCHEMA) -> int:
    """Copy each follow-up's earliest ``approved`` journal event onto its record.

    Returns the number of follow-ups changed. Idempotent: a record that already
    has an approver is left alone.
    """
    followup = sa.table(
        "followup", sa.column("id"), sa.column("state"), sa.column("approved_by"),
        sa.column("approved_at"), sa.column("next_action_at"), schema=schema,
    )
    event = sa.table(
        "followup_event", sa.column("seq"), sa.column("followup_id"), sa.column("kind"),
        sa.column("actor"), sa.column("at"), schema=schema,
    )
    rows = bind.execute(
        sa.select(event.c.followup_id, event.c.actor, event.c.at)
        .select_from(event.join(followup, followup.c.id == event.c.followup_id))
        .where(event.c.kind == "approved", followup.c.approved_by.is_(None))
        .order_by(event.c.followup_id, event.c.seq)
    ).all()
    first: dict[str, tuple[str, Any]] = {}
    for fid, actor, at in rows:
        first.setdefault(fid, (actor, at))
    for fid, (actor, at) in first.items():
        bind.execute(
            sa.update(followup).where(followup.c.id == fid, followup.c.state == "done")
            .values(approved_by=actor, approved_at=at)
        )
        bind.execute(
            sa.update(followup).where(followup.c.id == fid, followup.c.state != "done")
            .values(state="approved", approved_by=actor, approved_at=at, next_action_at=None)
        )
    return len(first)


def upgrade() -> None:
    op.add_column("followup", sa.Column("approved_by", sa.String(200), nullable=True), schema=SCHEMA)
    op.add_column("followup", sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True), schema=SCHEMA)
    op.drop_constraint("ck_followup_state", "followup", schema=SCHEMA, type_="check")
    op.create_check_constraint("ck_followup_state", "followup", _WIDE, schema=SCHEMA)
    backfill(op.get_bind(), schema=SCHEMA)


def downgrade() -> None:
    # Approved rows go back to the state the narrower check admits; the approver columns stay
    # (expand-only: a contract migration would remove them in a later release).
    followup = sa.table("followup", sa.column("state"), schema=SCHEMA)
    op.execute(sa.update(followup).where(followup.c.state == "approved").values(state="acknowledged"))
    op.drop_constraint("ck_followup_state", "followup", schema=SCHEMA, type_="check")
    op.create_check_constraint("ck_followup_state", "followup", _NARROW, schema=SCHEMA)
