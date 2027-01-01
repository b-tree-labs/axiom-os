# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""silver.signals becomes silver.readings, with a read-only view under the old name.

Revision ID: silver_readings_0001
Revises: (none: its own chain, stamped in data_platform.silver_readings_cutover_version)
Create Date: 2026-11-25

ADR-265 step 1 (D9), #2137. Gated: see the package docstring. This file is NOT under a
``migrations/`` directory, and it carries no ``# contract:`` marker on purpose, so the
expand/contract guard refuses it if anyone moves it onto the automatic path.

Upgrade, in one transaction:

1. Check the catalogue: ``silver.signals`` is a table (plain or hypertable) and
   ``silver.readings`` does not exist; the same for the uncertainty companion when it is
   there. Anything else stops before a change, by name.
2. ``SET LOCAL lock_timeout``, then lock every table in one statement, so the cutover
   gives up rather than queueing behind a long reader (which would queue every later
   reader behind it) and no writer slips in between two renames.
3. ``ALTER TABLE ... RENAME``. A catalogue edit on a TimescaleDB hypertable: the chunks,
   the compressed chunks, the compression settings and the policy jobs are keyed by the
   hypertable's id, not its name, and follow it. Index and constraint NAMES are left as
   they are (``signals_pkey`` and so on): the conform DDL creates and drops them by name
   with ``IF NOT EXISTS``, and renaming them would make that DDL build a second copy of
   every index on the largest table there is.
4. A view under each old name, owned by the table's owner, with the table's SELECT
   grants, and an INSTEAD OF trigger that refuses every write naming the new table.

Downgrade reverses it exactly: drop the views (RESTRICT, so anything that has come to
depend on a view stops the downgrade by name instead of being dropped with it) and the
function, then rename the tables back.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from axiom.extensions.builtins.data_platform.cutovers.silver_readings import RENAMES, lock_timeout

# revision identifiers, used by Alembic.
revision: str = "silver_readings_0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SCHEMA = "silver"
REFUSE = "readings_compat_refuse_write"
TRIGGER = "refuse_write"


class CutoverRefused(RuntimeError):
    """The database is not in the state the cutover (or its undo) starts from."""


def _kind(bind, name: str) -> str | None:
    return bind.execute(
        sa.text(
            "SELECT c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = :s AND c.relname = :n"
        ),
        {"s": SCHEMA, "n": name},
    ).scalar()


def _is_our_view(bind, name: str) -> bool:
    return bool(
        bind.execute(
            sa.text(
                "SELECT 1 FROM pg_trigger t JOIN pg_proc p ON p.oid = t.tgfoid "
                "JOIN pg_namespace n ON n.oid = p.pronamespace "
                "WHERE t.tgrelid = to_regclass(:v) AND t.tgname = :t AND n.nspname = :s AND p.proname = :f"
            ),
            {"v": f"{SCHEMA}.{name}", "t": TRIGGER, "s": SCHEMA, "f": REFUSE},
        ).scalar()
    )


def _lock(tables: list[str]) -> None:
    op.execute(f"SET LOCAL lock_timeout = '{lock_timeout()}'")
    listed = ", ".join(f'{SCHEMA}."{t}"' for t in tables)
    # nosemgrep: avoid-sqlalchemy-text -- names come from RENAMES, constants
    op.execute(f"LOCK TABLE {listed} IN ACCESS EXCLUSIVE MODE")


def upgrade() -> None:
    bind = op.get_bind()
    pairs: list[tuple[str, str]] = []
    for old, new in RENAMES:
        old_kind, new_kind = _kind(bind, old), _kind(bind, new)
        if old_kind is None:
            if old == "signals":
                raise CutoverRefused("silver.signals does not exist: there is nothing to cut over")
            continue  # no uncertainty companion on this node
        if old_kind not in ("r", "p"):
            raise CutoverRefused(
                f"silver.{old} is not a table (relkind {old_kind!r}); already cut over?"
            )
        if new_kind is not None:
            raise CutoverRefused(
                f"silver.{new} already exists; resolve it by hand before the cutover"
            )
        pairs.append((old, new))

    _lock([old for old, _ in pairs])
    for old, new in pairs:
        # nosemgrep: avoid-sqlalchemy-text -- names come from RENAMES, constants
        op.execute(f'ALTER TABLE {SCHEMA}."{old}" RENAME TO "{new}"')

    op.execute(
        f"""CREATE FUNCTION {SCHEMA}.{REFUSE}() RETURNS trigger LANGUAGE plpgsql AS $fn$
        BEGIN
          RAISE EXCEPTION USING
            ERRCODE = 'object_not_in_prerequisite_state',
            MESSAGE = format('%I.%I is a read-only compatibility view (ADR-265, #2137)',
                             TG_TABLE_SCHEMA, TG_TABLE_NAME),
            HINT = format('write to %I.%I', TG_TABLE_SCHEMA, TG_ARGV[0]);
        END
        $fn$"""
    )
    for old, new in pairs:
        # nosemgrep: avoid-sqlalchemy-text -- names come from RENAMES, constants
        op.execute(f'CREATE VIEW {SCHEMA}."{old}" AS SELECT * FROM {SCHEMA}."{new}"')
        op.execute(
            f'CREATE TRIGGER {TRIGGER} INSTEAD OF INSERT OR UPDATE OR DELETE ON {SCHEMA}."{old}" '
            f"FOR EACH ROW EXECUTE FUNCTION {SCHEMA}.{REFUSE}('{new}')"
        )
        op.execute(
            f'COMMENT ON VIEW {SCHEMA}."{old}" IS \'Read-only compatibility name for {SCHEMA}.{new} '
            "(ADR-265 step 1, #2137). Dropped one release after the cutover, by its own PR.'"
        )
        # The view answers with its owner's rights on the table, so it is owned by the
        # table's owner, and readers get on the view exactly the SELECT they had on the table.
        op.execute(
            f"""DO $do$
            DECLARE t oid := '{SCHEMA}."{new}"'::regclass; owner name; r record;
            BEGIN
              SELECT pg_get_userbyid(relowner) INTO owner FROM pg_class WHERE oid = t;
              IF owner <> current_user THEN
                EXECUTE format('ALTER VIEW {SCHEMA}.%I OWNER TO %I', '{old}', owner);
              END IF;
              FOR r IN
                SELECT a.grantee, a.is_grantable
                FROM pg_class c, aclexplode(c.relacl) a
                WHERE c.oid = t AND a.privilege_type = 'SELECT' AND a.grantee <> c.relowner
              LOOP
                EXECUTE format('GRANT SELECT ON {SCHEMA}.%I TO %s%s', '{old}',
                  CASE WHEN r.grantee = 0 THEN 'PUBLIC' ELSE quote_ident(pg_get_userbyid(r.grantee)) END,
                  CASE WHEN r.is_grantable THEN ' WITH GRANT OPTION' ELSE '' END);
              END LOOP;
            END
            $do$"""
        )


def downgrade() -> None:
    bind = op.get_bind()
    pairs: list[tuple[str, str]] = []
    for old, new in RENAMES:
        new_kind = _kind(bind, new)
        if new_kind is None:
            if new == "readings":
                raise CutoverRefused("silver.readings does not exist: there is nothing to undo")
            continue
        if new_kind not in ("r", "p"):
            raise CutoverRefused(f"silver.{new} is not a table (relkind {new_kind!r})")
        if _kind(bind, old) != "v" or not _is_our_view(bind, old):
            raise CutoverRefused(
                f"silver.{old} is not the cutover's compatibility view; undo by hand"
            )
        pairs.append((old, new))

    _lock([new for _, new in pairs])
    for old, _new in pairs:
        # nosemgrep: avoid-sqlalchemy-text -- names come from RENAMES, constants
        op.execute(f'DROP VIEW {SCHEMA}."{old}" RESTRICT')
    op.execute(f"DROP FUNCTION {SCHEMA}.{REFUSE}() RESTRICT")
    for old, new in pairs:
        # nosemgrep: avoid-sqlalchemy-text -- names come from RENAMES, constants
        op.execute(f'ALTER TABLE {SCHEMA}."{new}" RENAME TO "{old}"')
