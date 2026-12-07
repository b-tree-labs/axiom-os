# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A filed table enters the data path: the library deposits it in bronze, and no further.

Filing a delimited file (or a new version of one) writes a deposit under the
data platform's bronze root, in the layout every whole-file deposit uses
(``data_platform.bronze.sinks``): the bytes content-addressed, and one record
with the item's provenance (who filed it, when, which version, the stated
units) and its **access labels**. The data platform's conform pass types it into
silver and gold serves it (``data_platform.conformance.filed_tables``); the
library keeps no table of its own, and every reader (chat, charts, tools,
exports, the retrieval index) reads gold.

The labels carried are what gold enforces at read:

- ``access_tier``: the item's confirmed export-control label, or ``unlabelled``;
- ``audience``: ``site`` when the item's general access is its site, else
  ``restricted``;
- ``owner`` and ``readers``: the people with a direct, non-expiring grant on the
  item. A grant to a group, a grant that expires, and access inherited from a
  folder are not carried (gold cannot evaluate them), so those readers are
  refused by gold: narrower than the library, never wider.

An item that must not be served (deleted, purged, held for review, a sample, or
unlabelled while labels are enforced) is **withdrawn**: its newest record is not
``allow``, and the conform pass removes its rows. Every change to an item's
access re-deposits its labels (:func:`refresh`).

After writing the deposit the route asks for that one item to be conformed now,
so a person who files a table can read it at once; the scheduled conform pass
does the same work for anything that was missed.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

#: The route's name on an item's pipeline.
ROUTE_NAME = "core.route.filed_table"
REF_PREFIX = "library:"
EXTRACTOR = "core.extract.delimited"
#: Overrides where the deposit is written (tests, a lane); else the data platform's bronze root.
ROOT_ENV = "DP1_BRONZE_ROOT"


def bronze_root() -> Path:
    from axiom.extensions.builtins.data_platform.bronze import default_bronze_root

    explicit = (os.environ.get(ROOT_ENV) or "").strip()
    return Path(explicit).expanduser() if explicit else default_bronze_root()


def _conformance():
    from axiom.extensions.builtins.data_platform.conformance import filed_tables

    return filed_tables


# ------------------------------------------------------------------------ labels


def withheld_reason(item: Any) -> str:
    """Why this item must not reach gold, or ``""``."""
    from axiom.extensions.builtins.library import labels

    if getattr(item, "deleted_at", None) is not None:
        return "deleted"
    if (getattr(item, "ec", None) or {}).get("verdict") == "held":
        return "held for export-control review"
    refusal = labels.index_refusal(item)
    return refusal[1] if refusal else ""


def labels_for(session: Any, item: Any) -> dict[str, Any]:
    """The access labels the deposit carries. Anything that cannot be read is the closed value."""
    from axiom.extensions.builtins.library import access, labels

    confirmed = labels.confirmed(item)
    out: dict[str, Any] = {
        "access_tier": confirmed.classification.value if confirmed is not None else _conformance().UNLABELLED,
        "audience": "restricted", "owner": item.owner or "", "readers": [],
    }
    try:
        from axiom.governance.access import sharing as acts
        from axiom.governance.access.roles import GROUP_PREFIX, SITE

        obj = access.item_object(item, access.user_folders(session, item.site))
        with acts.store.session_scope() as s:
            general = acts.settings_for(obj, s).general
            grants = acts.store.grants_on(s, [obj.key])
        out["audience"] = "site" if general == SITE else "restricted"
        out["readers"] = sorted({g.subject for g in grants
                                 if g.expires_at is None and not g.subject.startswith(GROUP_PREFIX)})
    except Exception as exc:  # noqa: BLE001 - unreadable access is restricted to the owner
        log.warning("access for %s could not be read; its table is restricted to its owner: %s", item.id, exc)
    return out


# ----------------------------------------------------------------------- deposit


def _now() -> datetime:
    return datetime.now(UTC)


def _extraction(session: Any, item: Any) -> dict[str, Any] | None:
    """How the item's current delimited extraction read it (delimiter, header, the stated units' params)."""
    from axiom.extensions.builtins.library.db_models import LibraryExtraction

    row = (
        session.query(LibraryExtraction)
        .filter(LibraryExtraction.item_id == item.id, LibraryExtraction.current.is_(True),
                LibraryExtraction.extractor == EXTRACTOR, LibraryExtraction.member == "")
        .first()
    )
    if row is None:
        return None
    result = dict(row.result or {})
    meta = dict(result.get("metadata") or {})
    tables = result.get("tables") or [{}]
    units = dict((tables[0] or {}).get("units") or {})
    labels = dict((tables[0] or {}).get("labels") or {})
    return {"delimiter": str(meta.get("delimiter") or ","), "has_header": bool(meta.get("header", True)),
            "params": {**{f"unit.{k}": v for k, v in units.items()}, **{f"label.{k}": v for k, v in labels.items()}},
            "extractor": f"{row.extractor}@{row.version}"}


def _version_number(session: Any, item: Any) -> int:
    from axiom.extensions.builtins.library.db_models import LibraryVersion

    version = (
        session.query(LibraryVersion)
        .filter(LibraryVersion.item_id == item.id, LibraryVersion.sha256 == item.sha256)
        .order_by(LibraryVersion.number.desc())
        .first()
    )
    return int(version.number) if version else 1


def deposit_in(session: Any, item: Any, *, how: dict[str, Any] | None = None) -> str:
    """Write the item's bronze record (and bytes): ``"allow"``, ``"withdrawn"`` or ``""`` (not a table)."""
    from axiom.extensions.builtins.data_platform.bronze.sinks import FilesystemBronzeSink
    from axiom.extensions.builtins.data_platform.contracts import FetchedItem
    from axiom.extensions.builtins.library.pipeline import _content_path
    from axiom.rag.ingest_router import Disposition, RouteDecision

    cf = _conformance()
    how = how or _extraction(session, item)
    if how is None:
        return ""
    reason = withheld_reason(item)
    if reason:
        withdraw(item.id, reason)
        return "withdrawn"
    path = _content_path(item)
    content = Path(path).read_bytes()
    sink = FilesystemBronzeSink(root=bronze_root())
    sink.write_content(content=content, content_hash=item.sha256)
    fetched = FetchedItem(
        source_name=cf.SOURCE, item_id=item.id, display_name=item.file_name, content=b"",
        content_type=getattr(item, "media_type", None) or "text/csv", size=len(content),
        modified_at=getattr(item, "updated_at", None), etag=item.sha256,
        source_path=f"library/{item.site}/{item.id}/{item.file_name}",
        extra={
            "schema_ref": cf.SCHEMA_REF, "site": item.site, "title": item.title or "",
            "version_number": _version_number(session, item), "filed_by": item.owner or "",
            "filed_at": item.created_at.isoformat() if item.created_at else None,
            "delimiter": how["delimiter"], "has_header": how["has_header"], "params": dict(how.get("params") or {}),
            "extractor": how.get("extractor") or EXTRACTOR,
        },
    )
    sink.write_record(
        item=fetched, decision=RouteDecision(Disposition.ALLOW, None, "a filed table", None), tier=None,
        content_hash=item.sha256, fetched_at=_now(), access_labels=labels_for(session, item),
    )
    return "allow"


def withdraw(item_id: str, reason: str) -> None:
    """Supersede the item's deposit with a record that is not ``allow``: conform removes its rows."""
    from axiom.extensions.builtins.data_platform.bronze.sinks import safe_item_id

    cf = _conformance()
    now = _now()
    base = bronze_root() / cf.SOURCE / "_records"
    if not base.is_dir():
        return  # nothing of this library's was ever deposited here
    day = base / now.date().isoformat()
    day.mkdir(parents=True, exist_ok=True)
    (day / f"{safe_item_id(item_id)}.json").write_text(json.dumps({
        "source_name": cf.SOURCE, "item_id": item_id, "disposition": "exclude", "reason": reason,
        "content_sha256": None, "fetched_at": now.isoformat(), "extra": {"schema_ref": cf.SCHEMA_REF},
    }, indent=2, sort_keys=True))


def conform(item_id: str) -> dict[str, Any] | None:
    """Ask the data platform to conform this one item now. ``None`` when this node has no medallion."""
    try:
        return _conformance().conform_now(bronze_root(), only_item=item_id)
    except Exception as exc:  # noqa: BLE001 - the deposit stands; the scheduled pass conforms it
        log.info("filed table %s deposited, not conformed yet: %s", item_id, type(exc).__name__)
        return None


def refresh(item_id: str) -> None:
    """Re-deposit an item's labels (or withdraw it) after its access, label, hold or state changed."""
    from axiom.extensions.builtins.library.db_models import LibraryItem
    from axiom.extensions.builtins.library.store import session_scope

    try:
        with session_scope() as session:
            item = session.get(LibraryItem, item_id)
            if item is None:
                withdraw(item_id, "purged")
                done = "withdrawn"
            else:
                done = deposit_in(session, item)
        if done:
            conform(item_id)
    except Exception as exc:  # noqa: BLE001 - never fails the act that changed the item
        log.warning("filed table %s was not refreshed: %s", item_id, exc)


def remove(item_id: str, reason: str = "deleted") -> None:
    """A deleted or purged item's table leaves gold."""
    try:
        withdraw(item_id, reason)
        conform(item_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("filed table %s was not withdrawn: %s", item_id, exc)


# ------------------------------------------------------------------------- route


def route(ctx: Any) -> Any:
    """The ``dataset`` route every install has: deposit a delimited file's table for the data path."""
    from axiom.extensions.builtins.library.db_models import LibraryItem
    from axiom.extensions.builtins.library.extract.routes import RouteOutcome
    from axiom.extensions.builtins.library.store import session_scope

    if ctx.member or ctx.extractor != EXTRACTOR or not ctx.tables:
        return None  # an archive member or another reader's table: not this route's
    meta = ctx.result.metadata or {}
    table = ctx.tables[0]
    how = {"delimiter": str(meta.get("delimiter") or ","), "has_header": bool(meta.get("header", True)),
           "params": {**{f"unit.{k}": v for k, v in dict(table.units or {}).items()},
                      **{f"label.{k}": v for k, v in dict(getattr(table, "labels", None) or {}).items()}},
           "extractor": f"{ctx.extractor}@{ctx.extractor_version}"}
    item_id = ctx.item["id"]
    with session_scope() as session:
        item = session.get(LibraryItem, item_id)
        if item is None:
            return RouteOutcome("failed", target="gold", detail="the item is gone")
        done = deposit_in(session, item, how=how)
        reason = withheld_reason(item)
    if done == "withdrawn":
        conform(item_id)
        return RouteOutcome("held", target="gold", detail=f"not deposited: {reason}",
                            remedy="It is deposited when that changes.")
    stats = conform(item_id)
    ref = f"{REF_PREFIX}{item_id}"
    if stats is None:
        return RouteOutcome("held", target="gold",
                            detail="deposited in bronze; this node's medallion did not conform it now, and the "
                                   "next conform pass does",
                            remedy="Run the data platform's conform pass, or check the node's database.")
    if stats.get("refused"):
        detail = (stats.get("refusals") or {}).get(item_id) or "over the served-table limit"
        return RouteOutcome("held", target="gold", detail=detail,
                            remedy="File a smaller table (fewer rows or columns) to have it served.")
    if stats.get("errors") or stats.get("content_missing"):
        return RouteOutcome("failed", target="gold", detail="; ".join(stats.get("errors") or ["bytes missing"])[:500],
                            remedy="The deposit is kept in bronze; the next conform pass retries.")
    return RouteOutcome("done", target="gold",
                        detail=f"{table.row_count:,} rows deposited, conformed and served from gold as {ref} "
                               f"({stats.get('seconds', 0):.2f} s)",
                        link={"kind": "filed-table", "label": table.name, "ref": ref})


__all__ = ["REF_PREFIX", "ROUTE_NAME", "bronze_root", "conform", "deposit_in", "labels_for", "refresh", "remove",
           "route", "withdraw", "withheld_reason"]
