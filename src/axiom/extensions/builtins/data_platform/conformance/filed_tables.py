# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Conform FILED TABLES: a whole table a person filed, from its bronze deposit into silver.

A filed table is a deposit like any other whole file (:mod:`.deposits`): one
JSON record under ``<root>/<source>/_records/<day>/<item>.json`` and the bytes
content-addressed under ``<root>/_content``. It is not readings, though: it has
no clock and no channels, so it does not become ``silver.signals``. It becomes
one row of ``silver.filed_tables`` (what the table is: its typed columns with
their stated units and uncertainty pairing, its version, and the access labels
its item carried into bronze) and its rows in ``silver.filed_table_rows``.

Gold publishes both (``gold.filed_tables``, ``gold.filed_table_rows``): a
table of tables plus rows, not one relation per file. The gold views only
select, filter and join; every row carries its table's ``site``,
``access_tier``, ``audience``, ``owner`` and ``readers``, so a reader's access
is a predicate over gold (:mod:`..filed_tables`).

The pass is idempotent and is the only writer:

- the newest record of an item wins (as for every deposit);
- a record that is not ``allow`` (the item was deleted, purged, held, or lost
  its label) removes the item's silver rows, so gold has none;
- unchanged bytes under an unchanged normalizer are not re-read; changed labels
  alone are re-stamped without re-reading the file;
- new bytes (a new version) replace the table whole.

How a file becomes typed columns is the normalizer's (the extension that owns
the format registers it, as deposit normalizers are); the walk, the stamping and
the replace are here.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .deposits import content_path_for, latest_records

log = logging.getLogger(__name__)

#: The bronze source a library's filed tables are deposited under.
SOURCE = "library"
#: What such a deposit is. A record under :data:`SOURCE` with another ref is not this pass's.
SCHEMA_REF = "library/filed-table-v1"
#: Bumped when the normalizer's output for the same bytes changes: every table is re-read once.
CONFORM_VERSION = "1"
#: The access tier of a table whose item has no confirmed label. Granted to nobody while labels are enforced.
UNLABELLED = "unlabelled"
#: The normalizer the base install uses: ``(path, record) -> {"status", "name", "columns", "rows", "detail"}``.
BUILTIN_NORMALIZER = "axiom.extensions.builtins.library.table_conform:normalize"
#: Rows per INSERT.
BATCH = 1000

Normalizer = Callable[[Path, dict[str, Any]], dict[str, Any]]

DDL = (
    "CREATE SCHEMA IF NOT EXISTS silver",
    "CREATE SCHEMA IF NOT EXISTS gold",
    """CREATE TABLE IF NOT EXISTS silver.filed_tables (
         item_id         text PRIMARY KEY,
         site            text NOT NULL,
         content_sha256  text NOT NULL,
         version_number  integer NOT NULL DEFAULT 1,
         name            text NOT NULL DEFAULT '',
         title           text NOT NULL DEFAULT '',
         file_name       text NOT NULL DEFAULT '',
         filed_by        text NOT NULL DEFAULT '',
         filed_at        timestamptz,
         status          text NOT NULL,
         detail          text NOT NULL DEFAULT '',
         columns         jsonb NOT NULL DEFAULT '[]'::jsonb,
         row_count       bigint NOT NULL DEFAULT 0,
         access_tier     text NOT NULL,
         audience        text NOT NULL,
         owner           text NOT NULL DEFAULT '',
         readers         jsonb NOT NULL DEFAULT '[]'::jsonb,
         labels_hash     text NOT NULL,
         params_hash     text NOT NULL,
         schema_ref      text NOT NULL,
         conform_version text NOT NULL,
         normalizer      text NOT NULL DEFAULT '',
         conformed_at    timestamptz NOT NULL DEFAULT now()
       )""",
    "CREATE INDEX IF NOT EXISTS filed_tables_site ON silver.filed_tables (site)",
    """CREATE TABLE IF NOT EXISTS silver.filed_table_rows (
         item_id text NOT NULL REFERENCES silver.filed_tables (item_id) ON DELETE CASCADE,
         row_no  integer NOT NULL,
         cells   jsonb NOT NULL,
         PRIMARY KEY (item_id, row_no)
       )""",
    "COMMENT ON TABLE silver.filed_tables IS "
    "'Filed tables conformed from their bronze deposits: typed columns, stated units, uncertainty pairing, "
    "version and the access labels the item carried. Served as gold.filed_tables.'",
    # Gold derives: select, filter, join. Nothing here changes what a value means.
    """CREATE OR REPLACE VIEW gold.filed_tables AS
         SELECT item_id, site, access_tier, audience, owner, readers, content_sha256, version_number,
                name, title, file_name, filed_by, filed_at, status, detail, columns, row_count,
                schema_ref, normalizer, conformed_at
           FROM silver.filed_tables""",
    """CREATE OR REPLACE VIEW gold.filed_table_rows AS
         SELECT r.item_id, r.row_no, r.cells, t.site, t.access_tier, t.audience, t.owner, t.readers
           FROM silver.filed_table_rows r
           JOIN silver.filed_tables t USING (item_id)
          WHERE t.status = 'served'""",
)


def ensure(cur: Any) -> None:
    """Make the silver tables and the gold views. Idempotent; the conform role's, never a reader's."""
    for statement in DDL:
        cur.execute(statement)


def resolve_normalizer(spec: str | Normalizer | None = None) -> Normalizer:
    if callable(spec):
        return spec
    module, _, attr = (spec or BUILTIN_NORMALIZER).partition(":")
    return getattr(importlib.import_module(module), attr)


def _hash(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, default=str).encode()).hexdigest()[:32]


def labels_of(record: dict[str, Any]) -> dict[str, Any]:
    """The access labels a deposit carries, with the closed defaults for anything missing."""
    raw = dict(record.get("access_labels") or {})
    readers = sorted({str(r) for r in (raw.get("readers") or []) if r})
    return {
        "access_tier": str(raw.get("access_tier") or UNLABELLED),
        # Anything but an explicit "site" is restricted to the people named.
        "audience": "site" if raw.get("audience") == "site" else "restricted",
        "owner": str(raw.get("owner") or ""),
        "readers": readers,
    }


def _is_ours(record: dict[str, Any]) -> bool:
    return str((record.get("extra") or {}).get("schema_ref") or "") == SCHEMA_REF


def conform(bronze_root: Path | str, cur: Any, *, normalizer: str | Normalizer | None = None,
            only_item: str | None = None, source: str = SOURCE) -> dict[str, Any]:
    """One pass over the filed-table deposits under ``bronze_root``. Returns the funnel.

    ``cur`` is a cursor on the medallion with the conform role; the caller commits.
    """
    root = Path(bronze_root).expanduser()
    stats: dict[str, Any] = {
        "bronze_root": str(root), "seen": 0, "conformed": 0, "relabelled": 0, "unchanged": 0, "withdrawn": 0,
        "refused": 0, "content_missing": [], "errors": [], "rows_out": 0, "seconds": 0.0,
    }
    started = time.monotonic()
    records = [r for r in latest_records(root / source) if _is_ours(r)]
    if only_item is not None:
        records = [r for r in records if str(r.get("item_id")) == only_item]
    if not records:
        return stats
    ensure(cur)
    fn: Normalizer | None = None
    for rec in records:
        stats["seen"] += 1
        item_id = str(rec.get("item_id"))
        cur.execute("SAVEPOINT filed_table")
        try:
            if str(rec.get("disposition", "allow")) != "allow":
                # ADR-128 E4: the conform pass writing the silver rows it conforms (or removing a withdrawn item's).
                cur.execute("DELETE FROM silver.filed_tables WHERE item_id = %s", (item_id,))
                stats["withdrawn"] += cur.rowcount or 0
                continue
            labels = labels_of(rec)
            extra = dict(rec.get("extra") or {})
            sha = str(rec.get("content_sha256") or "")
            labels_hash, params_hash = _hash(labels), _hash(extra.get("params") or {})
            cur.execute("SELECT content_sha256, conform_version, params_hash, labels_hash FROM silver.filed_tables "
                        "WHERE item_id = %s", (item_id,))
            have = cur.fetchone()
            if have is not None and tuple(have[:3]) == (sha, CONFORM_VERSION, params_hash):
                if have[3] == labels_hash:
                    stats["unchanged"] += 1
                else:
                    # ADR-128 E4: the conform pass writing the silver rows it conforms (or removing a withdrawn item's).
                    cur.execute(
                        "UPDATE silver.filed_tables SET access_tier = %s, audience = %s, owner = %s, readers = %s, "
                        "labels_hash = %s, title = %s WHERE item_id = %s",
                        (labels["access_tier"], labels["audience"], labels["owner"], json.dumps(labels["readers"]),
                         labels_hash, str(extra.get("title") or ""), item_id))
                    stats["relabelled"] += 1
                continue
            path = content_path_for(root, rec)
            if path is None or not path.is_file():
                stats["content_missing"].append(item_id)
                continue
            fn = fn or resolve_normalizer(normalizer)
            out = fn(path, rec)
            status = "served" if out.get("status") == "served" else "refused"
            rows = list(out.get("rows") or []) if status == "served" else []
            # ADR-128 E4: the conform pass writing the silver rows it conforms (or removing a withdrawn item's).
            cur.execute("DELETE FROM silver.filed_tables WHERE item_id = %s", (item_id,))
            cur.execute(
                "INSERT INTO silver.filed_tables (item_id, site, content_sha256, version_number, name, title, "
                "file_name, filed_by, filed_at, status, detail, columns, row_count, access_tier, audience, owner, "
                "readers, labels_hash, params_hash, schema_ref, conform_version, normalizer) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (item_id, str(extra.get("site") or ""), sha, int(extra.get("version_number") or 1),
                 str(out.get("name") or ""), str(extra.get("title") or ""), str(rec.get("display_name") or ""),
                 str(extra.get("filed_by") or ""), extra.get("filed_at") or None, status,
                 str(out.get("detail") or "")[:2000], json.dumps(out.get("columns") or []),
                 int(out.get("row_count") or len(rows)), labels["access_tier"], labels["audience"],
                 labels["owner"], json.dumps(labels["readers"]), labels_hash, params_hash, SCHEMA_REF,
                 CONFORM_VERSION, str(out.get("normalizer") or "")))
            for at in range(0, len(rows), BATCH):
                chunk = rows[at: at + BATCH]
                values = ",".join(["(%s,%s,%s)"] * len(chunk))
                args: list[Any] = []
                for i, row in enumerate(chunk):
                    args += [item_id, at + i, json.dumps(row, default=str)]
                # ADR-128 E4: the conform pass writing the silver rows it conforms (or removing a withdrawn item's).
                cur.execute(f"INSERT INTO silver.filed_table_rows (item_id, row_no, cells) VALUES {values}", args)  # noqa: S608 - placeholders only
            stats["conformed" if status == "served" else "refused"] += 1
            if status != "served":
                stats.setdefault("refusals", {})[item_id] = str(out.get("detail") or "")
            stats["rows_out"] += len(rows)
        except Exception as exc:  # noqa: BLE001 - one item's failure is that item's; the pass goes on
            log.warning("filed table %s did not conform: %s", item_id, exc)
            stats["errors"].append(f"{item_id}: {type(exc).__name__}: {exc}"[:300])
            cur.execute("ROLLBACK TO SAVEPOINT filed_table")
    stats["seconds"] = round(time.monotonic() - started, 4)
    return stats


def conform_now(bronze_root: Path | str, *, only_item: str | None = None, dsn: str | None = None,
                normalizer: str | Normalizer | None = None) -> dict[str, Any]:
    """Open the medallion, run one pass (or one item), commit. For the route that just deposited."""
    import psycopg2

    from .._dsn import resolve_dsn

    conn = psycopg2.connect(dsn or resolve_dsn(), connect_timeout=15)
    try:
        with conn, conn.cursor() as cur:
            return conform(bronze_root, cur, normalizer=normalizer, only_item=only_item)
    finally:
        conn.close()


__all__ = [
    "BUILTIN_NORMALIZER",
    "CONFORM_VERSION",
    "DDL",
    "SCHEMA_REF",
    "SOURCE",
    "UNLABELLED",
    "conform",
    "conform_now",
    "ensure",
    "labels_of",
    "resolve_normalizer",
]
