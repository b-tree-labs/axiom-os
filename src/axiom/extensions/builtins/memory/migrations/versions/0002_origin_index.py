# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""An index on the fragment's origin, so an import's echo check is a lookup (#2765).

The absorb importer and the memory-store sync ask "which fragments came from this
source?" for every candidate. Without an index that is a read of every fragment, so a
changed file costs more as the ledger grows (ADR-20261204-0239 D7a item 2). This indexes
the source reference inside the fragment's JSON with the exact expression
``PostgresBackend.find_by_origin`` queries. Additive only (expand, never contract).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-09
"""

from __future__ import annotations

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

FALLBACK_SCHEMA = "memory"  # ADR-052: never the public schema
INDEX = "ix_artifact_origin"


def _schema() -> str:
    """The schema the migration environment targets, never a literal (see 0001)."""
    return op.get_context().version_table_schema or FALLBACK_SCHEMA


def upgrade() -> None:
    op.execute(
        f'CREATE INDEX IF NOT EXISTS {INDEX} ON "{_schema()}".artifact '
        "(scope, kind, (data #>> '{provenance,origin,source_ref}'))"
    )


def downgrade() -> None:
    op.execute(f'DROP INDEX IF EXISTS "{_schema()}".{INDEX}')
