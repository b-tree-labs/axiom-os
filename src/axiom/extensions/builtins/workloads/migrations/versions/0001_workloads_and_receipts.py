# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Workloads and their receipt chains: the workloads schema's first tables (ADR-297 slice A1).

Every op names ``schema=SCHEMA``: ``engine_for`` does not set the search
path, so an unqualified op would land outside the extension's schema.
Additions only. Execution targets have no table here: they belong to the registry.

Revision ID: 0001
Revises:
Create Date: 2026-12-02
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

SCHEMA = "workloads"


def upgrade() -> None:
    op.create_table(
        "workloads",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("origin", sa.String(255), nullable=False),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("kind", sa.String(128), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("target_id", sa.String(255), nullable=False, server_default=""),
        sa.Column("run_id", sa.String(64), nullable=True),
        sa.Column("parent", sa.String(64), nullable=True),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("body", postgresql.JSONB, nullable=False),
        sa.UniqueConstraint("origin", "idempotency_key", name="uq_workloads_origin_key"),
        schema=SCHEMA,
    )
    op.create_index("ix_workloads_state", "workloads", ["state"], schema=SCHEMA)
    op.create_index("ix_workloads_target_id", "workloads", ["target_id"], schema=SCHEMA)
    op.create_index("ix_workloads_run_id", "workloads", ["run_id"], schema=SCHEMA)
    op.create_index("ix_workloads_parent", "workloads", ["parent"], schema=SCHEMA)
    op.create_table(
        "workload_receipts",
        sa.Column("workload_id", sa.String(64), primary_key=True),
        sa.Column("seq", sa.Integer, primary_key=True),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("previous", sa.String(64), nullable=False, server_default=""),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("body", postgresql.JSONB, nullable=False),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("workload_receipts", schema=SCHEMA)
    for name in ("ix_workloads_parent", "ix_workloads_run_id", "ix_workloads_target_id", "ix_workloads_state"):
        op.drop_index(name, table_name="workloads", schema=SCHEMA)
    op.drop_table("workloads", schema=SCHEMA)
