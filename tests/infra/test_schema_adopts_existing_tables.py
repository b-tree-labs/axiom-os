# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""An extension whose tables exist with no migration history is adopted only when they match.

Tables made outside Alembic (a ``create_all``, an older release) leave the extension at
``base`` with its tables already present, so the first revision fails on "already exists"
and nothing after it can ever run. Provisioning now checks what the first revision would
create (run into a scratch schema inside a transaction that is rolled back) against the
live tables. Identical: the first revision is recorded as applied and the rest run as
normal. Different: nothing is recorded, and the report names the extension, the table and
the first column that differs. It never guesses.
"""

from __future__ import annotations

import textwrap
import uuid
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text

from axiom.infra.db import current_revision, provision_extension

ENV_PY = textwrap.dedent(
    '''
    from alembic import context

    from axiom.infra.db import engine_for

    EXTENSION_NAME = "{ext}"

    engine, schema = engine_for(EXTENSION_NAME)
    with engine.connect() as connection:
        context.configure(connection=connection, version_table_schema=schema, include_schemas=True)
        with context.begin_transaction():
            context.run_migrations()
    '''
)

BASE = textwrap.dedent(
    '''
    import sqlalchemy as sa
    from alembic import op

    revision = "0001"
    down_revision = None
    branch_labels = None
    depends_on = None


    def upgrade():
        op.create_table(
            "items",
            sa.Column("id", sa.String(), primary_key=True),
            sa.Column("label", sa.Text(), nullable=False),
            sa.Column("weight", sa.Integer(), nullable=True),
            schema="{ext}",
        )


    def downgrade():
        op.drop_table("items", schema="{ext}")
    '''
)

SECOND = textwrap.dedent(
    '''
    import sqlalchemy as sa
    from alembic import op

    revision = "0002"
    down_revision = "0001"
    branch_labels = None
    depends_on = None


    def upgrade():
        op.create_table("notes", sa.Column("id", sa.String(), primary_key=True), schema="{ext}")


    def downgrade():
        op.drop_table("notes", schema="{ext}")
    '''
)


@pytest.fixture
def ext(fresh_postgres, monkeypatch, tmp_path) -> tuple[str, Path, str]:
    # The revisions write to the production schema name, so run without the xdist suffix.
    monkeypatch.delenv("AXIOM_TEST_SCHEMA_SUFFIX", raising=False)
    name = f"adoptx{uuid.uuid4().hex[:8]}"
    directory = tmp_path / "migrations"
    (directory / "versions").mkdir(parents=True)
    (directory / "env.py").write_text(ENV_PY.format(ext=name))
    (directory / "versions" / "0001_base.py").write_text(BASE.format(ext=name))
    (directory / "versions" / "0002_notes.py").write_text(SECOND.format(ext=name))
    return name, directory, fresh_postgres


def _sql(url: str, *statements: str):
    engine = create_engine(url)
    try:
        out = []
        with engine.begin() as connection:
            for statement in statements:
                result = connection.execute(text(statement))
                out.append(result.fetchall() if result.returns_rows else None)
        return out
    finally:
        engine.dispose()


# SA-1
def test_identical_tables_are_adopted_and_the_rest_runs(ext):
    name, directory, url = ext
    _sql(url, f'CREATE SCHEMA "{name}"',
         f'CREATE TABLE "{name}".items (id varchar PRIMARY KEY, label text NOT NULL, weight integer)',
         f"INSERT INTO \"{name}\".items VALUES ('a', 'kept', 1)")

    result = provision_extension(name, migrations_dir=directory)

    assert result.ok, result.error
    assert result.adopted == "0001"
    assert current_revision(name) == "0002"
    assert "adopted" in result.summary and "0002" in result.summary
    rows = _sql(url, f'SELECT label FROM "{name}".items')[0]
    assert [r[0] for r in rows] == ["kept"], "adopting never rewrites the data"


# SA-2
def test_a_differing_table_is_not_adopted_and_the_report_names_the_column(ext):
    name, directory, url = ext
    _sql(url, f'CREATE SCHEMA "{name}"',
         f'CREATE TABLE "{name}".items (id varchar PRIMARY KEY, label text, weight integer)')

    result = provision_extension(name, migrations_dir=directory)

    assert not result.ok and not result.adopted
    assert name in result.error and "items" in result.error and "label" in result.error
    assert current_revision(name) == ""


# SA-3
def test_unrelated_tables_do_not_trigger_adoption(ext):
    name, directory, url = ext
    _sql(url, f'CREATE SCHEMA "{name}"', f'CREATE TABLE "{name}".scratchpad (id integer)')

    result = provision_extension(name, migrations_dir=directory)

    assert result.ok, result.error
    assert not result.adopted and current_revision(name) == "0002"


# SA-4
def test_the_check_leaves_nothing_behind(ext):
    name, directory, url = ext
    _sql(url, f'CREATE SCHEMA "{name}"',
         f'CREATE TABLE "{name}".items (id varchar PRIMARY KEY, label text NOT NULL, weight integer)')
    provision_extension(name, migrations_dir=directory)
    left = _sql(url, "SELECT schema_name FROM information_schema.schemata WHERE schema_name LIKE 'adopt\\_%'")[0]
    assert left == []
