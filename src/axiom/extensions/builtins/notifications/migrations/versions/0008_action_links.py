# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Action links: a notice's buttons as single-use, expiring links (prd-notices NT-AC-1).

One row per link: the incident, action, recipient, tenant and home epoch it is bound to,
when it expires, and who used it and when. Only a hash of the link's secret is stored.

Only adds (ADR-182): a new table, nothing existing is altered.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

FALLBACK_SCHEMA = "notifications"  # ADR-052: never the public schema


def _schema() -> str:
    """The schema the migration environment targets, never a literal."""
    return op.get_context().version_table_schema or FALLBACK_SCHEMA


def upgrade() -> None:
    schema = _schema()
    ts = sa.DateTime(timezone=True)
    op.create_table(
        "action_links",
        sa.Column("id", sa.String(), primary_key=True),
        sa.Column("digest", sa.String(), nullable=False),
        sa.Column("incident_id", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("recipient", sa.String(), nullable=False),
        sa.Column("tenant", sa.String(), nullable=False),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("zone", sa.String(), nullable=False),
        sa.Column("issued_at", ts, nullable=False),
        sa.Column("expires_at", ts, nullable=False),
        sa.Column("used_at", ts, nullable=True),
        sa.Column("used_by", sa.String(), nullable=False),
        sa.Column("used_via", sa.String(), nullable=False),
        schema=schema,
    )
    op.create_index("ix_action_links_incident_id", "action_links", ["incident_id"], schema=schema)


def downgrade() -> None:
    schema = _schema()
    op.drop_index("ix_action_links_incident_id", table_name="action_links", schema=schema)
    op.drop_table("action_links", schema=schema)
