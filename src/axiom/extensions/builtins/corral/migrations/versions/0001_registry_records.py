# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The registry's tables: revisions, transitions, lineage edges and validations.

New tables only (expand, ADR-182). Every op names ``schema=SCHEMA``: ``engine_for`` does not
set the search path, so an unqualified op would write to ``public``.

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

SCHEMA = "corral"
TZ = sa.DateTime(timezone=True)
REF = 320


def upgrade() -> None:
    op.create_table(
        "revisions",
        sa.Column("ref", sa.String(REF), primary_key=True),
        sa.Column("record_type", sa.String(32), nullable=False),
        sa.Column("kind", sa.String(128), nullable=False),
        sa.Column("kind_schema_version", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("revision", sa.String(100), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("owner", sa.String(255), nullable=False),
        sa.Column("labels", postgresql.JSONB(), nullable=False),
        sa.Column("parents", postgresql.JSONB(), nullable=False),
        sa.Column("artifacts", postgresql.JSONB(), nullable=False),
        sa.Column("kind_fields", postgresql.JSONB(), nullable=False),
        sa.Column("derived", postgresql.JSONB(), nullable=False),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("created_at", TZ, nullable=False),
        sa.Column("created_by", sa.String(255), nullable=False),
        sa.Column("source", sa.String(64), nullable=False, server_default="native"),
        sa.CheckConstraint(
            "record_type IN ('trained_model', 'input_model', 'code', 'execution_target', 'recipe')",
            name="ck_revisions_record_type"),
        schema=SCHEMA,
    )
    op.create_index("ix_revisions_record_type", "revisions", ["record_type"], schema=SCHEMA)
    op.create_index("ix_revisions_kind", "revisions", ["kind"], schema=SCHEMA)
    op.create_index("ix_revisions_name", "revisions", ["name"], schema=SCHEMA)
    op.create_table(
        "transitions",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("ref", sa.String(REF), nullable=False),
        sa.Column("from_state", sa.String(16), nullable=True),
        sa.Column("to_state", sa.String(16), nullable=False),
        sa.Column("by", sa.String(255), nullable=False),
        sa.Column("at", TZ, nullable=False),
        sa.Column("evidence", postgresql.JSONB(), nullable=False),
        sa.Column("approval", sa.String(128), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("scope", sa.String(128), nullable=False, server_default="registry"),
        schema=SCHEMA,
    )
    op.create_index("ix_transitions_ref_scope", "transitions", ["ref", "scope"], schema=SCHEMA)
    op.create_table(
        "lineage_edges",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("from_ref", sa.String(REF), nullable=False),
        sa.Column("to_ref", sa.String(REF), nullable=False),
        sa.Column("type", sa.String(32), nullable=False),
        sa.Column("journal_entry", sa.String(128), nullable=True),
        sa.Column("source", sa.String(16), nullable=False, server_default="journal"),
        sa.Column("at", TZ, nullable=False),
        schema=SCHEMA,
    )
    op.create_index("ix_lineage_edges_from_ref", "lineage_edges", ["from_ref"], schema=SCHEMA)
    op.create_index("ix_lineage_edges_to_ref", "lineage_edges", ["to_ref"], schema=SCHEMA)
    op.create_table(
        "validations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("ref", sa.String(REF), nullable=False),
        sa.Column("target", sa.String(REF), nullable=False),
        sa.Column("hardware_class", sa.String(128), nullable=False),
        sa.Column("latency_ms_p99", sa.Float(), nullable=True),
        sa.Column("deadline_ms", sa.Integer(), nullable=True),
        sa.Column("passed", sa.Boolean(), nullable=False),
        sa.Column("report", postgresql.JSONB(), nullable=True),
        sa.Column("by", sa.String(255), nullable=False),
        sa.Column("at", TZ, nullable=False),
        schema=SCHEMA,
    )
    op.create_index("ix_validations_ref", "validations", ["ref"], schema=SCHEMA)


def downgrade() -> None:
    op.drop_table("validations", schema=SCHEMA)
    op.drop_table("lineage_edges", schema=SCHEMA)
    op.drop_table("transitions", schema=SCHEMA)
    op.drop_table("revisions", schema=SCHEMA)
