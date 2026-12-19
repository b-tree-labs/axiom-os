# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The silver cutover (ADR-265 step 1, #2137) cannot run because a pull request merged.

Renaming ``silver.signals`` to ``silver.readings`` is a contracting change and a
service-state change: the owner's yes is needed for the production run, it waits on an
upstream backfill, and conform must be stopped on the old name for the window. So
the revision lives OUTSIDE every path that upgrades a node by itself:

- it is not in a ``migrations/`` directory, so ``extensions_with_migrations`` (start-up,
  ``serve``, ``db migrate``, a store's first use) never finds it;
- its environment refuses to run unless the operator sets an explicit opt-in, so a
  hand-run ``alembic upgrade`` against it refuses too;
- it stamps its own version table, so it is never part of any extension's head;
- and the expand/contract guard flags it, so moving it into a ``migrations/`` directory
  without a ``# contract:`` marker naming a released version is refused by CI.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from axiom.extensions.builtins.data_platform.cutovers import silver_readings as cut
from axiom.infra import db
from axiom.infra.deploy import migration_guard

#: An address nothing listens on: a refusal must come from the gate, before any connection.
NOWHERE = "postgresql://nobody:nothing@127.0.0.1:9/none"

SRC = Path(db.__file__).resolve().parents[2]


def _revisions() -> list[Path]:
    return sorted(
        p for p in (cut.MIGRATIONS_DIR / "versions").glob("*.py") if p.name != "__init__.py"
    )


def test_no_node_upgrade_path_discovers_it():
    found = {directory.resolve() for _, directory in db.extensions_with_migrations()}
    assert cut.MIGRATIONS_DIR.resolve() not in found
    assert cut.MIGRATIONS_DIR.name != "migrations"
    scanned = {directory.resolve() for _, directory in db.scan_migration_roots([SRC / "axiom"])}
    assert cut.MIGRATIONS_DIR.resolve() not in scanned


@pytest.mark.parametrize("value", [None, "", "1", "yes", "true"])
def test_it_refuses_without_the_exact_opt_in(monkeypatch, value):
    if value is None:
        monkeypatch.delenv(cut.OPT_IN_ENV, raising=False)
    else:
        monkeypatch.setenv(cut.OPT_IN_ENV, value)
    for run in (cut.upgrade, cut.downgrade):
        with pytest.raises(cut.NotOptedIn) as refused:
            run(NOWHERE)
        assert cut.OPT_IN_ENV in str(refused.value)


def test_a_hand_run_alembic_upgrade_refuses_too(monkeypatch):
    """The gate is in env.py, not only in the helper, so plain Alembic cannot go round it."""
    from alembic import command
    from alembic.config import Config

    monkeypatch.delenv(cut.OPT_IN_ENV, raising=False)
    config = Config()
    config.set_main_option("script_location", str(cut.MIGRATIONS_DIR))
    config.set_main_option("sqlalchemy.url", NOWHERE)
    with pytest.raises(cut.NotOptedIn):
        command.upgrade(config, "head")


def test_it_is_one_revision_on_its_own_version_table():
    revisions = _revisions()
    assert len(revisions) == 1, revisions
    text = revisions[0].read_text(encoding="utf-8")
    assert "down_revision: str | None = None" in text
    assert cut.VERSION_TABLE != "alembic_version"


def test_the_expand_contract_guard_flags_it():
    """If someone moves it under migrations/, CI's guard refuses it as a rename."""
    (revision,) = _revisions()
    ops = migration_guard.contracting_operations(revision.read_text(encoding="utf-8"))
    assert "renames (SQL)" in ops
    assert migration_guard.guard([revision], released=set()), (
        "the guard must refuse it as it stands"
    )
