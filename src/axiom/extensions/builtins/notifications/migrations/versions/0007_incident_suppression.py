# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Incidents: what suppression reads (prd-notices §6 SL, NT-SL-1, NT-SL-3).

Adds ``suppression``, a nullable JSON column holding when a person was last sent
the incident and at what priority (the cool-down runs from there), who has it in
hand, why it is quiet until its date (snoozed or expected), which cause explains
it, and the last send decision with its rule.

Only adds (ADR-182): one nullable column. An older release ignores it.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

FALLBACK_SCHEMA = "notifications"  # ADR-052: never the public schema


def _schema() -> str:
    """The schema the migration environment targets, never a literal."""
    return op.get_context().version_table_schema or FALLBACK_SCHEMA


def upgrade() -> None:
    op.add_column("incidents", sa.Column("suppression", sa.JSON(), nullable=True), schema=_schema())


def downgrade() -> None:
    op.drop_column("incidents", "suppression", schema=_schema())
