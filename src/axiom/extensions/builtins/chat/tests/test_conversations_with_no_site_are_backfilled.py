# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""NS-6: conversations stored with no site are stamped with the node's one site.

On real Postgres, through the migration chain a node runs: the schema is taken to
the revision before the backfill, rows are written as earlier releases wrote them,
and the node's own provisioning step brings it to head. A node that serves several
sites cannot say whose such a conversation is, so it leaves them and says how many.
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

OWN = "site-a"
OTHER = "site-b"
BEFORE = "0003"


@pytest.fixture
def chat_schema_before_the_backfill(fresh_postgres, monkeypatch):
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    from axiom.extensions.builtins import chat
    from axiom.infra import db

    for name in ("AXIOM_SERVED_SITES", "AXIOM_SITE", "AXIOM_HOME_SITES", "AXIOM_TENANTS_FILE",
                 "AXIOM_TEST_SCHEMA_SUFFIX"):
        monkeypatch.delenv(name, raising=False)
    config = Config()
    config.set_main_option("script_location", str(Path(chat.__file__).parent / "migrations"))
    command.upgrade(config, BEFORE)
    engine = db.get_engine()
    with engine.begin() as conn:
        for sid, site in (("old-1", ""), ("old-2", ""), ("stamped", OTHER)):
            conn.execute(
                text(
                    "INSERT INTO chat.chat_sessions (session_id, principal_id, site_id, tenant_id,"
                    " starred, title, archived, payload, created_at, updated_at)"
                    " VALUES (:sid, '@alice:local', :site, '', false, '', false, '{}', now(), now())"
                ),
                {"sid": sid, "site": site},
            )

    def sites() -> dict[str, str]:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT session_id, site_id FROM chat.chat_sessions"))
            return {r.session_id: r.site_id for r in rows}

    return config, sites


def _migrate():
    from axiom.infra.db import provision_extension

    result = provision_extension("chat")
    assert result.ok, result.error
    return result


@pytest.mark.acceptance("NS-6")
def test_ns_6_a_node_with_one_site_stamps_its_unsited_conversations(
    chat_schema_before_the_backfill, monkeypatch
):
    from alembic import command

    config, sites = chat_schema_before_the_backfill
    monkeypatch.setenv("AXIOM_SERVED_SITES", OWN)
    assert _migrate().after > BEFORE
    assert sites() == {"old-1": OWN, "old-2": OWN, "stamped": OTHER}

    # Idempotent: the step again, from the revision before it, changes nothing more.
    command.stamp(config, BEFORE)
    _migrate()
    assert sites() == {"old-1": OWN, "old-2": OWN, "stamped": OTHER}


@pytest.mark.acceptance("NS-6")
def test_ns_6_a_node_with_several_sites_leaves_them_and_says_how_many(
    chat_schema_before_the_backfill, monkeypatch, caplog
):
    _, sites = chat_schema_before_the_backfill
    monkeypatch.setenv("AXIOM_SERVED_SITES", f"{OWN},{OTHER}")
    monkeypatch.setenv("AXIOM_SITE", OWN)
    with caplog.at_level(logging.WARNING):
        assert _migrate().after > BEFORE
    assert sites() == {"old-1": "", "old-2": "", "stamped": OTHER}
    [message] = [r.getMessage() for r in caplog.records if "no site" in r.getMessage()]
    assert "2 conversation(s)" in message
    assert "UPDATE chat.chat_sessions SET site_id" in message


@pytest.mark.acceptance("NS-6")
def test_ns_6_the_backfill_only_adds():
    from axiom.extensions.builtins import chat
    from axiom.infra.deploy.migration_guard import contracting_operations

    [path] = (Path(chat.__file__).parent / "migrations" / "versions").glob("0004_*.py")
    assert contracting_operations(path.read_text()) == []
