# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The decision ledger and its ingest cursor (#2390): the release schema's first tables.

Every op names ``schema=SCHEMA``: ``engine_for`` does not set the search
path, so an unqualified op would land outside the extension's schema.
Additions only.

Revision ID: 0001
Revises:
Create Date: 2026-12-01
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

SCHEMA = "release"


def upgrade() -> None:
    op.create_table(
        "lander_decisions",
        sa.Column("id", sa.String(40), primary_key=True),
        sa.Column("repo", sa.String(255), nullable=False),
        sa.Column("pr", sa.Integer, nullable=False),
        sa.Column("head_sha", sa.String(64), nullable=False),
        sa.Column("decision", sa.String(16), nullable=False),
        sa.Column("reason_code", sa.String(64), nullable=False, server_default=""),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("body", postgresql.JSONB, nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        schema=SCHEMA,
    )
    op.create_index(
        "ix_lander_decisions_repo_decided_at", "lander_decisions", ["repo", "decided_at"], schema=SCHEMA
    )
    op.create_index("ix_lander_decisions_repo_pr", "lander_decisions", ["repo", "pr"], schema=SCHEMA)
    op.create_table(
        "decision_ingest_cursor",
        sa.Column("repo", sa.String(255), primary_key=True),
        sa.Column("last_artifact_id", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("last_run_id", sa.BigInteger, nullable=False, server_default="0"),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("decision_ingest_cursor", schema=SCHEMA)
    op.drop_index("ix_lander_decisions_repo_pr", table_name="lander_decisions", schema=SCHEMA)
    op.drop_index("ix_lander_decisions_repo_decided_at", table_name="lander_decisions", schema=SCHEMA)
    op.drop_table("lander_decisions", schema=SCHEMA)
