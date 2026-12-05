# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Alembic environment for the silver.readings cutover (ADR-265 step 1, #2137).

The opt-in is checked here, first, before a connection is made: this file is what
Alembic runs however it is invoked, so the gate holds for a hand-run
``alembic upgrade`` as well as for :func:`..upgrade`. The database is the
``sqlalchemy.url`` the caller set; there is no default address to fall back on.
"""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine, pool, text

from axiom.extensions.builtins.data_platform.cutovers.silver_readings import (
    VERSION_SCHEMA,
    VERSION_TABLE,
    require_opt_in,
)
from axiom.infra.db import require_named_driver

require_opt_in()

config = context.config

if context.is_offline_mode():
    raise RuntimeError(
        "the silver.readings cutover reads the catalogue before it acts; it has no offline mode"
    )

url = config.get_main_option("sqlalchemy.url")
if not url:
    raise RuntimeError(
        "the silver.readings cutover needs the database named explicitly (sqlalchemy.url)"
    )

engine = create_engine(require_named_driver(url), poolclass=pool.NullPool)
try:
    with engine.connect() as connection:
        # nosemgrep: avoid-sqlalchemy-text -- VERSION_SCHEMA is a module constant
        connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{VERSION_SCHEMA}"'))
        connection.commit()
        # One transaction for the whole revision and its stamp (transactional DDL).
        context.configure(
            connection=connection,
            version_table=VERSION_TABLE,
            version_table_schema=VERSION_SCHEMA,
            transaction_per_migration=False,
        )
        with context.begin_transaction():
            context.run_migrations()
finally:
    engine.dispose()
