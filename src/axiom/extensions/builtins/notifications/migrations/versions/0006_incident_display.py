# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Incidents: what a person reads instead of keys (prd-notices §8, NT-NM-1, NT-NM-2).

Adds ``display``, a nullable JSON column holding each subject's name and the
time its condition began, and when each unmet requirement may be expected. A
notice names a subject the way its owner does, and says how long it has held,
without putting a date into the subject's key.

Only adds (ADR-182): one nullable column. An older release ignores it.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

FALLBACK_SCHEMA = "notifications"  # ADR-052: never the public schema


def _schema() -> str:
    """The schema the migration environment targets, never a literal."""
    return op.get_context().version_table_schema or FALLBACK_SCHEMA


def upgrade() -> None:
    op.add_column("incidents", sa.Column("display", sa.JSON(), nullable=True), schema=_schema())


def downgrade() -> None:
    op.drop_column("incidents", "display", schema=_schema())
