# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The platform's cursor for each log subscription (ADR-292 D6).

An extension declares ``kind = "log_subscription"``; the platform calls its skill for each new
entry, in order, at least once, from a cursor it keeps here: one row per subscription, site and
log, holding the last sequence number delivered, the failures since, and when to try again.

Expand only (ADR-182): a new table, nothing existing changes. A release that does not know it
never reads it. Working state, not a record: it may be rewritten as delivery advances.

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-30
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    schema = op.get_context().version_table_schema
    if not schema:
        raise RuntimeError("attest migrations need version_table_schema (ADR-052)")
    tz = sa.DateTime(timezone=True)
    op.create_table(
        "attest_subscription_cursors",
        sa.Column("subscription_id", sa.String(160), nullable=False),
        sa.Column("site_id", sa.String(128), nullable=False),
        sa.Column("logbook", sa.String(64), nullable=False),
        sa.Column("seq", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_attempt_at", tz, nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("delivered_at", tz, nullable=True),
        sa.Column("updated_at", tz, nullable=False),
        sa.PrimaryKeyConstraint("subscription_id", "site_id", "logbook"),
        schema=schema,
    )


def downgrade() -> None:
    schema = op.get_context().version_table_schema
    op.drop_table("attest_subscription_cursors", schema=schema)
