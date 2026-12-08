# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Move items filed under a sign-in authority, read as if it were a site, to the home site.

Before SITE-A1 a handle's context was taken as the caller's site whatever it named,
so a person signed in through a web gate filed as a tenant called after the gate's
authority: their site-visible uploads went to ``rag-tenant:<authority>``, which no
conversation on a single-tenant install reads, and the access line said "Everyone
at <authority>". Those people now file on the home site; this moves what they filed
before, so they still see it and chat finds it (SITE-A3).

Expand-only: rows are re-pointed, the derived files are copied (the old copy
stays), and the bronze bytes do not move because their paths are stored. An item
with a sealed export-control review chain is left where it is and named, because
that chain is per site and re-pointing its rows would break its seal; a reviewer
decides those. A dry run is the default.
"""

from __future__ import annotations

import os
import shutil
from typing import Any

from axiom.extensions.builtins.library.db_models import (
    LibraryCorrection,
    LibraryEcReview,
    LibraryEvent,
    LibraryFolder,
    LibraryItem,
    LibraryJob,
    LibraryMark,
    LibraryUpload,
    LibraryVersion,
)
from axiom.extensions.builtins.library.scope import (
    DEFAULT_SITE,
    _configured,
    canonical_site,
    personal_corpus,
    site_root,
)
from axiom.extensions.builtins.library.store import rag_store, session_scope

ACTOR = "@library:system"


def _home() -> str:
    return canonical_site(os.environ.get("AXIOM_SITE") or DEFAULT_SITE)


def _to_corpus(item: LibraryItem) -> str:
    if item.visibility == "private":
        return personal_corpus(item.owner)
    from axiom.rag.store import CORPUS_ORG

    return CORPUS_ORG


def _plan(session: Any, limit: int) -> tuple[str, list[dict[str, Any]], list[dict[str, Any]]]:
    from axiom.infra.variants import variant_tenant

    home = _home()
    if variant_tenant():
        return home, [], []  # an isolated variant's one tenant is its site by declaration
    sites = {s for (s,) in session.query(LibraryItem.site).distinct().all()}
    stray = sorted(s for s in sites if s and not _configured(s))
    if not stray:
        return home, [], []
    reviewed = {i for (i,) in session.query(LibraryEcReview.item_id).filter(LibraryEcReview.site.in_(stray)).all()}
    moves: list[dict[str, Any]] = []
    left: list[dict[str, Any]] = []
    for item in session.query(LibraryItem).filter(LibraryItem.site.in_(stray)).order_by(LibraryItem.created_at).limit(limit):
        row = {"id": item.id, "file_name": item.file_name, "owner": item.owner, "from_site": item.site,
               "from_corpus": item.corpus, "to_site": home, "to_corpus": _to_corpus(item)}
        if item.id in reviewed:
            left.append({**row, "why": f"its export-control review chain is sealed at {item.site}; a reviewer decides"})
        else:
            moves.append(row)
    return home, moves, left


def resite_unconfigured(*, apply: bool = False, limit: int = 500) -> dict[str, Any]:
    """Items filed under a site this node does not know, moved to the home site (dry run unless ``apply``)."""
    with session_scope() as session:
        home, moves, left = _plan(session, limit)
    if not apply:
        return {"dry_run": True, "home": home, "items": moves, "left": left,
                "next": "run again with apply to move these" if moves else "nothing is filed under an unknown site"}
    moved = []
    for m in moves:
        _move(m["id"], home)
        moved.append(m)
    _move_folders({m["from_site"] for m in moved}, home)
    return {"dry_run": False, "home": home, "items": moves, "moved": moved, "left": left}


def _move(item_id: str, home: str) -> None:
    from axiom.extensions.builtins.library import pipeline

    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
        old_site, old_corpus, old_path = item.site, item.corpus, item.source_path
        old_derived = site_root(old_site) / pipeline.SOURCE_NAME / "_derived" / item.id
        new_derived = site_root(home) / pipeline.SOURCE_NAME / "_derived" / item.id
        if old_derived.is_dir():
            shutil.copytree(old_derived, new_derived, dirs_exist_ok=True)
        item.site = home
        item.corpus = _to_corpus(item)
        prefix = f"{pipeline.SOURCE_NAME}/{old_site}/"
        if (item.source_path or "").startswith(prefix):
            item.source_path = f"{pipeline.SOURCE_NAME}/{home}/" + item.source_path[len(prefix):]
        for model, col in ((LibraryJob, LibraryJob.item_id), (LibraryEvent, LibraryEvent.item_id),
                           (LibraryVersion, LibraryVersion.item_id)):
            for row in session.query(model).filter(col == item.id, model.site == old_site).all():
                row.site = home
        for mark in session.query(LibraryMark).filter(LibraryMark.site == old_site, LibraryMark.kind == "item",
                                                      LibraryMark.target == item.id).all():
            mark.site = home
        for up in session.query(LibraryUpload).filter(LibraryUpload.site == old_site,
                                                      LibraryUpload.job_id == item.job_id).all():
            up.site = home
        session.add(LibraryEvent(item_id=item.id, site=home, principal=ACTOR, action="resite", surface="repair",
                                 detail={"from_site": old_site, "from_corpus": old_corpus, "to_corpus": item.corpus},
                                 at=pipeline._now()))
        session.commit()
    _move_access(item_id, home)
    store = rag_store()
    if store is not None:
        try:
            store.delete_document(old_path, corpus=old_corpus)
        except Exception:  # noqa: BLE001 - nothing there to remove
            pass
    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
        if item.index_status in ("indexed", pipeline.BLOCKED):
            item.index_status = "pending"
            session.commit()
    pipeline.reindex(item_id)


def _move_access(object_id: str, home: str) -> None:
    from axiom.extensions.builtins.authz.db_models import AccessGrant, AccessSettings
    from axiom.governance.access import store

    with store.session_scope() as s:
        for model in (AccessGrant, AccessSettings):
            for row in s.query(model).filter(model.object_id == object_id).all():
                row.site = home
        s.commit()


def _move_folders(sites: set[str], home: str) -> None:
    """A stray site's folders and corrections follow once nothing is left filed under it."""
    if not sites:
        return
    with session_scope() as session:
        for old in sites:
            if session.query(LibraryItem.id).filter(LibraryItem.site == old).first() is not None:
                continue
            for model in (LibraryFolder, LibraryCorrection):
                for row in session.query(model).filter(model.site == old).all():
                    row.site = home
                    if model is LibraryFolder:
                        _move_access(row.id, home)
        session.commit()


__all__ = ["resite_unconfigured"]
