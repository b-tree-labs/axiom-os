# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What the projection reads to build ``gold.reader_home_context`` (ADR-128: building gold).

Each collector reads one source for ONE reader and returns :class:`.home.Activity` facts; a
source that cannot be read gives nothing (logged), never an error. Nothing here is imported by
serving: the home's cards are served from the gold row alone.

- the action ledger (the policy record every command run writes): commands the reader ran, the
  documents they uploaded, and whether they have asked about one since;
- the conversation store: a conversation the reader left unfinished;
- the saved views: the chart group the reader last opened;
- the gold freshness view, the library's shares and the node's shared groups: what is new on the
  reader's site since their last visit.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from .home import RECENT, Activity, Reader, ReaderContext, _aware

log = logging.getLogger(__name__)

#: Ledger action names that put a document in the library.
UPLOAD_ACTIONS = ("library.upload", "library.add")
OK = (None, "", "ok", "applied", "allowed", "proceeded")
#: A conversation is unfinished when it was left a while ago, but not long ago.
PICK_UP_AFTER = timedelta(minutes=15)


def _mentions(row: Mapping[str, Any], ref: str) -> bool:
    if str(row.get("candidate") or "") == ref:
        return True
    meta = row.get("metadata")
    return isinstance(meta, Mapping) and ref in str(meta)


def from_ledger(reader: Reader, *, now: datetime, search: Any = None) -> list[Activity]:
    if search is None:
        from axiom.policy.action_ledger import search_actions as search
    since = (now - timedelta(days=28)).isoformat()
    rows = (search(agent=reader.principal, since=since, limit=500) or {}).get("actions") or []
    mine = []
    for row in rows:
        meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
        where = str(meta.get("account") or meta.get("site") or "")
        if where and where != reader.account:
            continue  # another account's record of the same principal name
        if row.get("outcome") not in OK or row.get("dry_run"):
            continue
        mine.append(row)
    mine.sort(key=lambda r: str(r.get("ts") or ""))
    out: list[Activity] = []
    for i, row in enumerate(mine):
        name, at = str(row.get("name") or ""), _aware(row.get("ts"))
        out.append(Activity(kind="ran", ref=name, label=name, at=at))
        if name in UPLOAD_ACTIONS:
            ref = str(row.get("candidate") or "")
            meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else {}
            asked = any(_mentions(later, ref) and str(later.get("name") or "") not in UPLOAD_ACTIONS
                        for later in mine[i + 1:])
            out.append(Activity(kind="upload", ref=ref, label=str(meta.get("title") or meta.get("filename") or ref),
                                at=at, detail={"asked": asked}))
    return out


def from_conversations(reader: Reader, *, now: datetime, store: Any = None) -> list[Activity]:
    if store is None:
        from axiom.infra.orchestrator.conversation_store import resolve_conversation_store

        store = resolve_conversation_store(None)
    out = []
    for meta in store.list_meta(principal=reader.principal, limit=5):
        title = str(meta.get("title") or "").strip()
        if not meta.get("updated_at") or not title or title == "New Chat":
            continue
        at = _aware(meta["updated_at"])
        if PICK_UP_AFTER <= now - at <= RECENT:
            out.append(Activity(kind="conversation", ref=str(meta["id"]), label=title, at=at))
    return out[:1]


def from_saved_views(reader: Reader, *, now: datetime) -> list[Activity]:
    import json

    from axiom.extensions.builtins.webapp.views.models import SavedView
    from axiom.extensions.builtins.webapp.views.store import LAST, session_scope

    with session_scope() as session:
        row = session.get(SavedView, (reader.principal, "groups", LAST))
        if row is None:
            return []
        doc = json.loads(row.document or "{}")
        at = getattr(row, "updated_at", None) or getattr(row, "saved_at", None)
    groups = [g for g in doc.get("groups") or [] if isinstance(g, Mapping) and g.get("name")]
    active = str(doc.get("active") or "") or (str(groups[0]["name"]) if groups else "")
    if not active or at is None:
        return []
    return [Activity(kind="group_opened", ref=active.lower().replace(" ", "-")[:80], label=active, at=_aware(at))]


def from_new_readings(reader: Reader, *, now: datetime) -> list[Activity]:
    import logging as _logging

    from axiom.extensions.builtins.data_platform.skills import ingest_freshness
    from axiom.infra.skills import SkillContext, SkillRegistry

    ctx = SkillContext(registry=SkillRegistry(), state_dir=None, logger=_logging.getLogger("axi.next"))
    result = ingest_freshness.run({"site": reader.account}, ctx)
    if not result.ok:
        return []
    latest: datetime | None = None

    def walk(v: Any) -> None:
        nonlocal latest
        if isinstance(v, Mapping):
            ts = v.get("last_ts")
            if ts:
                try:
                    t = _aware(ts)
                    latest = t if latest is None or t > latest else latest
                except ValueError:
                    pass
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(result.value)
    return [Activity(kind="new_readings", ref="readings", label="readings", at=latest)] if latest else []


def from_shared_documents(reader: Reader, *, now: datetime) -> list[Activity]:
    from axiom.extensions.builtins.library.scope import Caller
    from axiom.extensions.builtins.library.views import shared_with_me

    out = []
    for item in (shared_with_me(Caller(principal=reader.principal, site=reader.account), limit=50) or {}).get(
        "items", []
    ) or []:
        at = item.get("shared_at")
        if at and item.get("id"):
            out.append(Activity(kind="document_shared", ref=str(item["id"]),
                                label=str(item.get("title") or item.get("name") or item["id"]), at=_aware(at)))
    return out


def from_shared_groups(reader: Reader, *, now: datetime, previous: ReaderContext | None) -> list[Activity]:
    """Shared groups carry no time, so a group is new when the reader's previous row did not know
    it. The first row knows them all (nothing is "new" on a first visit)."""
    from axiom.extensions.builtins.charts import prebuilt
    from axiom.infra.paths import get_user_state_dir

    known = {a.ref: a.at for a in (previous.activity if previous else ()) if a.kind == "group_shared"}
    first = previous is None
    out = []
    for g in prebuilt.listing(get_user_state_dir()):
        gid = str(g.get("id") or g.get("name") or "")
        if not gid or g.get("visibility") == "hidden":
            continue
        at = known.get(gid) or (datetime.min.replace(tzinfo=now.tzinfo) if first else now)
        out.append(Activity(kind="group_shared", ref=gid, label=str(g.get("name") or gid), at=at))
    return out


def collect(reader: Reader, *, previous: ReaderContext | None, now: datetime) -> Iterable[Activity]:
    """Every source for one reader. A source that fails gives nothing; the others still count."""
    if not reader.principal:
        return []
    out: list[Activity] = []
    sources = {
        "ledger": lambda: from_ledger(reader, now=now),
        "conversations": lambda: from_conversations(reader, now=now),
        "saved_views": lambda: from_saved_views(reader, now=now),
        "new_readings": lambda: from_new_readings(reader, now=now),
        "shared_documents": lambda: from_shared_documents(reader, now=now),
        "shared_groups": lambda: from_shared_groups(reader, now=now, previous=previous),
    }
    for name, read in sources.items():
        try:
            out.extend(read())
        except Exception as exc:  # noqa: BLE001 - one unreadable source never blocks the rest
            log.info("next home: source %s unreadable for %s: %s", name, reader.principal, exc)
    return out


__all__ = ["collect", "from_conversations", "from_ledger", "from_new_readings", "from_saved_views",
           "from_shared_documents", "from_shared_groups"]
