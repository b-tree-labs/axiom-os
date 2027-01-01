# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Conversations stored with no site are stamped with the node's one site.

The web chat stored ``site_id = ''`` whenever the request's scope was not a single
site. Reads now treat such a conversation as the node's own
(``axiom.infra.orchestrator.conversation_site``), so nothing depends on this step;
it makes the stored rows say what the reads already assume.

- A node that serves exactly one site (or serves no declared list and names its
  home site): every conversation with no site is stamped with that site.
- A node that serves several sites: nobody can say from here whose each one is, so
  they are left as they are and counted in a warning that names the statement to
  run once somebody has decided.
- A node that declares no site: nothing to stamp.

Data only: no column or table changes, so the release still running beside this one
is unaffected (expand/contract). Running it again changes nothing.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-16
"""

from __future__ import annotations

import logging

import sqlalchemy as sa
from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

SCHEMA = "chat"

log = logging.getLogger("axiom.chat.migrations")


def _one_site() -> tuple[str | None, int]:
    """The site to stamp, and how many sites the node serves."""
    from axiom.infra import site_scope
    from axiom.infra.orchestrator import conversation_site

    served = site_scope.deployment_sites()
    count = len(served) if served is not None else 0
    return (conversation_site.own_site() if count <= 1 else None), count


def upgrade() -> None:
    site, served = _one_site()
    bind = op.get_bind()
    sessions = sa.table("chat_sessions", sa.column("site_id", sa.String), schema=SCHEMA)
    unsited = sessions.c.site_id == ""
    if site:
        done = bind.execute(sa.update(sessions).where(unsited).values(site_id=site))
        if done.rowcount:
            log.info("chat: stamped %d conversation(s) that had no site with %s", done.rowcount, site)
        return
    if served > 1:
        left = bind.execute(sa.select(sa.func.count()).select_from(sessions).where(unsited)).scalar() or 0
        if left:
            log.warning(
                "chat: %d conversation(s) have no site and this node serves %d sites, so they "
                "were left as they are. They are read as the node's home site (AXIOM_SITE) when "
                "one is declared. To give them a site: "
                "UPDATE chat.chat_sessions SET site_id = '<site>' WHERE site_id = ''",
                left, served,
            )


def downgrade() -> None:
    # Which rows were stamped here is not recorded, and a stamped row is correct under the
    # older release too, so there is nothing to undo.
    pass
