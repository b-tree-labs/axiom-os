# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""ADR-265 step 1 (#2137): ``silver.signals`` becomes ``silver.readings``.

What it does, in one transaction (see ``versions/`` for the revision itself):

- ``silver.signals`` -> ``silver.readings`` and ``silver.signal_uncertainty`` ->
  ``silver.readings_uncertainty``. A rename is a catalogue edit: the table keeps its OID,
  rows, chunks, compression, policies, indexes, constraints and grants, and every view
  over it (the gold views) follows it by OID.
- A read-only view under each old name, for one release, so a reader not yet moved
  keeps working. A plain view over one table is auto-updatable in PostgreSQL, ON
  CONFLICT included, so each view carries an INSTEAD OF trigger that refuses every
  write by name: a writer still on the old name fails loudly instead of writing.
- The down-migration drops the views and renames the tables back.

The gate. It runs only when all of these hold, and nothing in a merge or a deploy
makes them hold:

1. Someone calls :func:`upgrade` (or ``python -m`` this package) on purpose. The
   revisions are not under ``migrations/``, so ``extensions_with_migrations`` (start-up,
   ``serve``, ``db migrate``, a store's first use) never sees them.
2. ``AXIOM_SILVER_READINGS_CUTOVER`` is set to exactly :data:`OPT_IN_VALUE`. ``env.py``
   checks it before connecting, so a hand-run ``alembic upgrade`` refuses too.
3. Its version is stamped in its own table (``data_platform.silver_readings_cutover_version``),
   so it is never part of any extension's head and ``db migrate`` cannot reach it.

Before the production run, the owner's conditions on #2137 all apply: the upstream backfill
done, a rehearsal on a restored copy, a fresh verified backup, and the owner's explicit yes.
Writers find the table by asking the database (``silver_names.names``), so the same release
writes before and after the rename: stop every writer, run this, restart them. A writer left
running keeps the old name, and the view under it refuses its writes.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

#: The environment variable that opens the gate, and the only value that does.
OPT_IN_ENV = "AXIOM_SILVER_READINGS_CUTOVER"
OPT_IN_VALUE = "rename silver.signals to silver.readings"

#: How long the cutover waits for its exclusive lock before giving up. A pending
#: ACCESS EXCLUSIVE request queues every later reader behind it, so a long wait is an
#: outage; failing fast and retrying in a quieter moment is not.
LOCK_TIMEOUT_ENV = "AXIOM_SILVER_READINGS_CUTOVER_LOCK_TIMEOUT"
DEFAULT_LOCK_TIMEOUT = "10s"

#: The Alembic script location: ``env.py`` and ``versions/`` live beside this file.
MIGRATIONS_DIR = Path(__file__).resolve().parent

VERSION_SCHEMA = "data_platform"
VERSION_TABLE = "silver_readings_cutover_version"
REVISION = "silver_readings_0001"

#: (old, new) in ``silver``, in the order they are locked and renamed.
RENAMES = (("signals", "readings"), ("signal_uncertainty", "readings_uncertainty"))


class NotOptedIn(RuntimeError):
    """The cutover was asked to run without the explicit opt-in."""


def require_opt_in() -> None:
    if os.environ.get(OPT_IN_ENV) != OPT_IN_VALUE:
        raise NotOptedIn(
            f"the silver.readings cutover runs only when {OPT_IN_ENV}={OPT_IN_VALUE!r} is set. "
            "It is a contracting, service-state change (#2137): rehearse on a restored copy, "
            "take a verified backup, stop conform on the old name, and have the owner's explicit yes first."
        )


def lock_timeout() -> str:
    value = os.environ.get(LOCK_TIMEOUT_ENV) or DEFAULT_LOCK_TIMEOUT
    if not re.fullmatch(r"\d+(ms|s|min)?", value):
        raise ValueError(f"{LOCK_TIMEOUT_ENV}={value!r} is not a duration like '10s' or '500ms'")
    return value


def _config(url: str):
    from alembic.config import Config

    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    # Alembic's Config is a ConfigParser: a literal % must be doubled.
    config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return config


def upgrade(url: str) -> None:
    """Run the cutover against ``url``. Refuses without the opt-in, before connecting."""
    require_opt_in()
    from alembic import command

    try:
        command.upgrade(_config(url), REVISION)
    finally:
        # Writers find the table by asking the database (``silver_names``); this process asks again.
        # Every other writer must be restarted: one left running keeps the old name and its writes
        # are refused by the view.
        from ... import silver_names

        silver_names.forget()


def downgrade(url: str) -> None:
    """Undo the cutover against ``url``. Refuses without the opt-in, before connecting."""
    require_opt_in()
    from alembic import command

    try:
        command.downgrade(_config(url), "base")
    finally:
        from ... import silver_names

        silver_names.forget()


def current(url: str) -> str:
    """The cutover revision stamped in ``url``'s database, or ``""``. Reads only."""
    from sqlalchemy import create_engine, pool, text

    from axiom.infra.db import require_named_driver

    engine = create_engine(require_named_driver(url), poolclass=pool.NullPool)
    try:
        with engine.connect() as connection:
            qualified = f"{VERSION_SCHEMA}.{VERSION_TABLE}"
            if (
                connection.execute(text("SELECT to_regclass(:t)"), {"t": qualified}).scalar()
                is None
            ):
                return ""
            # nosemgrep: avoid-sqlalchemy-text -- identifiers are this module's constants, never input
            stamp = text(f'SELECT version_num FROM "{VERSION_SCHEMA}"."{VERSION_TABLE}"')
            return connection.execute(stamp).scalar() or ""
    finally:
        engine.dispose()


__all__ = [
    "DEFAULT_LOCK_TIMEOUT",
    "LOCK_TIMEOUT_ENV",
    "MIGRATIONS_DIR",
    "OPT_IN_ENV",
    "OPT_IN_VALUE",
    "RENAMES",
    "REVISION",
    "VERSION_SCHEMA",
    "VERSION_TABLE",
    "NotOptedIn",
    "current",
    "downgrade",
    "lock_timeout",
    "require_opt_in",
    "upgrade",
]
