# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A conversation's subject log: what earlier answers showed, for "this", "that" and "the previous one".

Expand only: one new table, nothing existing changes. Content-free rows (parameters and a label,
never a reading), deleted with their conversation (spec-chat-prompt-pipeline §2b).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-16
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

SCHEMA = "chat"


def upgrade() -> None:
    # Idempotent: a schema re-stamped to an earlier revision and upgraded again keeps its table.
    if sa.inspect(op.get_bind()).has_table("chat_subjects", schema=SCHEMA):
        return
    op.create_table(
        "chat_subjects",
        sa.Column("session_id", sa.String(64), primary_key=True),
        sa.Column("subject_id", sa.String(32), primary_key=True),
        sa.Column("seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("kind", sa.String(24), nullable=False, server_default=""),
        sa.Column("source", sa.String(48), nullable=False, server_default=""),
        sa.Column("label", sa.String(240), nullable=False, server_default=""),
        sa.Column("spec", sa.JSON(), nullable=False),
        sa.Column("is_current", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("pinned", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("pending", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["session_id"], [f"{SCHEMA}.chat_sessions.session_id"], ondelete="CASCADE"
        ),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("chat_subjects", schema=SCHEMA)
