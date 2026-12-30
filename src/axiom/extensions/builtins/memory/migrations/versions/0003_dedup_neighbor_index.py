# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Tables for the near-duplicate check's neighbor index (#2765).

``DedupEngine.write_time_check`` compared each new memory with every live fragment of the
person. These tables hold, per indexed fragment, its person, type, normalized length and a
character histogram (``fragment_key``) and its blocking tokens (``fragment_token``), plus how
far the index has read the ledger (``fragment_index_state``). They are derived from the ledger
and rebuildable from it. Postgres, in the memory schema (ADR-052, ADR-174). Additive only.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

FALLBACK_SCHEMA = "memory"  # ADR-052: never the public schema


def _schema() -> str:
    return op.get_context().version_table_schema or FALLBACK_SCHEMA


def upgrade() -> None:
    schema = _schema()
    op.create_table(
        "fragment_key",
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("artifact_id", sa.String(), nullable=False),
        sa.Column("fragment_id", sa.String(), nullable=False),
        sa.Column("principal", sa.String(), nullable=False),
        sa.Column("ctype", sa.String(), nullable=False),
        sa.Column("created_at", sa.Float(53), nullable=False),
        sa.Column("nlen", sa.BigInteger(), nullable=False),
        sa.Column("hist", sa.LargeBinary(), nullable=True),
        sa.PrimaryKeyConstraint("scope", "artifact_id"),
        schema=schema,
    )
    op.create_index("ix_fragment_key_pc", "fragment_key", ["scope", "principal", "ctype", "nlen"], schema=schema)
    op.create_table(
        "fragment_token",
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("token", sa.String(), nullable=False),
        sa.Column("artifact_id", sa.String(), nullable=False),
        sa.PrimaryKeyConstraint("scope", "token", "artifact_id"),
        schema=schema,
    )
    op.create_index("ix_fragment_token_artifact", "fragment_token", ["scope", "artifact_id"], schema=schema)
    op.create_table(
        "fragment_index_state",
        sa.Column("scope", sa.String(), nullable=False),
        sa.Column("watermark", sa.Float(53), nullable=False, server_default="0"),
        sa.PrimaryKeyConstraint("scope"),
        schema=schema,
    )


def downgrade() -> None:
    schema = _schema()
    op.drop_table("fragment_index_state", schema=schema)
    op.drop_index("ix_fragment_token_artifact", table_name="fragment_token", schema=schema)
    op.drop_table("fragment_token", schema=schema)
    op.drop_index("ix_fragment_key_pc", table_name="fragment_key", schema=schema)
    op.drop_table("fragment_key", schema=schema)
