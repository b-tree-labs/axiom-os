# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Filed tables, read from gold: ``data.table`` and ``data.tables`` answer ``library:<item id>``.

A table somebody filed is deposited in bronze, conformed into silver
(:mod:`.conformance.filed_tables`) and published as ``gold.filed_tables`` (one
row per table: its typed columns with units and uncertainty pairing, its
version) and ``gold.filed_table_rows``. This module reads those two gold
objects and nothing else, and answers in the envelope every gold read uses
(``data``, ``units``, ``uncertainty``, ``provenance``).

Access is a predicate over the labels each gold row carries, the same way
every gold verb scopes a read (:func:`access_clause`):

- ``site``: the caller's site, when the credential is bound to one;
- ``access_tier``: the item's confirmed export-control label, within the
  caller's clearance; an item with no confirmed label is ``unlabelled`` and is
  read only while labels are not enforced;
- ``audience``: ``site`` (everyone at the site) or ``restricted`` (the owner and
  the readers named when the labels were last carried in).

A table the caller may not read is absent: the refusal names nothing about it.
An item that is held, deleted or awaiting a label has no gold rows at all.
"""

from __future__ import annotations

import json
import math
from typing import Any

PREFIX = "library:"
FILED_TABLES = "gold.filed_tables"
FILED_TABLE_ROWS = "gold.filed_table_rows"
#: Rows one read returns: by default, and at most.
READ_LIMIT_DEFAULT = 200
READ_LIMIT_MAX = 5_000
#: Rows a retrieval text carries in full before it summarises.
UNLABELLED = "unlabelled"
#: The flag that turns the document label gates on (ADR-210).
LABELS_FLAG = "library_labels"

_NUMERIC = ("int", "float")
_OPS = ("=", "!=", ">", ">=", "<", "<=", "in", "not_in", "between", "is_null", "not_null", "contains")


class NotServed(LookupError):
    """No filed table by this reference for this reader. The message reveals nothing more."""


class BadRequest(ValueError):
    """The read named something the table does not have; the message says what it has."""


def is_ref(value: Any) -> bool:
    return isinstance(value, str) and value.strip().lower().startswith(PREFIX)


def item_id_of(ref: str) -> str:
    text = str(ref or "").strip()
    return text[len(PREFIX):].strip() if text.lower().startswith(PREFIX) else text


def labels_enforced() -> bool:
    try:
        from axiom.extensions.builtins.flags.service import FlagService, env_override

        pinned = env_override(LABELS_FLAG)
        if pinned is not None:
            return pinned == "on"
        return bool(FlagService().is_enabled(LABELS_FLAG))
    except Exception:  # noqa: BLE001 - an unreadable flag store leaves the gate where its default puts it
        return False


def tiers_for(principal: str | None) -> tuple[str, ...]:
    """The access tiers this reader's clearance permits. Fails closed with the clearance resolver."""
    from axiom.governance import classification as gc

    clearance = gc.clearance_for(principal)
    out = [c.value for c in gc.Classification if gc.permits(clearance, c)]
    if not labels_enforced():
        out.append(UNLABELLED)
    return tuple(out)


#: The site of a principal whose handle names none (the library's default site).
DEFAULT_SITE = "default"


def site_of(principal: str, site_scope: str | None) -> str:
    """The one site a reader reads filed tables of: the credential's, else the handle's own."""
    if site_scope:
        return site_scope
    _, sep, context = str(principal or "").partition(":")
    return context.strip() if sep and context.strip() else DEFAULT_SITE


def access_clause(principal: str, site_scope: str | None, tiers: tuple[str, ...]) -> tuple[str, list[Any]]:
    """The predicate every read of the two gold objects ANDs on, from the labels the rows carry.

    A filed table is always keyed by site, so the site predicate is never left out: a reader
    with no bound site reads the site their own handle names, and no other.
    """
    sql = "site = %s AND access_tier = ANY(%s) AND (audience = 'site' OR owner = %s OR readers ? %s)"
    return sql, [site_of(principal, site_scope), list(tiers), principal, principal]


def _cast(value: str, kind: str) -> Any:
    v = (value or "").strip()
    if v == "":
        return None
    try:
        if kind == "int":
            return int(v)
        if kind == "float":
            f = float(v)
            return f if math.isfinite(f) else None
    except ValueError:
        return None
    if kind == "bool":
        return v.lower() == "true"
    return v


def _resolve(columns: list[dict[str, Any]], name: Any) -> dict[str, Any]:
    text = str(name).strip()
    for c in columns:
        if text in (c["name"], c["id"]):
            return c
    low = text.lower()
    for c in columns:
        if low in (c["name"].lower(), c["id"]):
            return c
    raise BadRequest(f"no column {text!r}; the table has: {', '.join(c['name'] for c in columns)}")


def _parse_where(entry: Any) -> dict[str, Any]:
    if isinstance(entry, dict):
        return entry
    parts = str(entry).split(None, 2)
    if len(parts) < 2:
        raise BadRequest(f"where {entry!r}: expected 'column op value'")
    raw = parts[2] if len(parts) > 2 else ""
    if parts[1] in ("in", "not_in", "between"):
        return {"column": parts[0], "op": parts[1], "value": [v.strip() for v in raw.split(",")]}
    return {"column": parts[0], "op": parts[1], "value": raw.strip().strip("'\"")}


def _like(value: Any, kind: str) -> Any:
    if isinstance(value, str) and kind in _NUMERIC + ("bool",):
        return _cast(value, kind)
    return value


def _matches(cell: Any, op: str, value: Any, kind: str) -> bool:
    if op == "is_null":
        return cell is None
    if op == "not_null":
        return cell is not None
    if cell is None:
        return False
    if op in ("in", "not_in"):
        hit = cell in [_like(v, kind) for v in (value if isinstance(value, (list, tuple)) else [value])]
        return hit if op == "in" else not hit
    if op == "between":
        lo, hi = (_like(v, kind) for v in value)
        return lo <= cell <= hi
    if op == "contains":
        return str(value).lower() in str(cell).lower()
    v = _like(value, kind)
    try:
        return {"=": cell == v, "!=": cell != v, ">": cell > v, ">=": cell >= v, "<": cell < v, "<=": cell <= v}[op]
    except TypeError:
        return False




def _absent(ref: str) -> NotServed:
    return NotServed(f"no filed table {ref!r} that you can read")


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    text = value.isoformat() if hasattr(value, "isoformat") else str(value)
    return text.replace("+00:00", "Z")


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _many(params: dict[str, Any], key: str) -> list[Any] | None:
    v = params.get(key)
    if v is None or v == "":
        return None
    if isinstance(v, str):
        return [v] if key == "where" else [p.strip() for p in v.split(",") if p.strip()]
    return list(v)


_TABLE_COLS = ("item_id, name, title, file_name, row_count, filed_by, filed_at, conformed_at, version_number, "
               "content_sha256, status, detail, columns, normalizer")


def _info(row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        "ref": f"{PREFIX}{row[0]}", "item_id": row[0], "name": row[1], "title": row[2] or row[1],
        "file_name": row[3], "row_count": int(row[4] or 0), "filed_by": row[5], "filed_at": _iso(row[6]),
        "conformed_at": _iso(row[7]), "version": {"number": row[8], "sha256": row[9]},
    }


def read(cur: Any, ref: str, params: dict[str, Any] | None = None, *, principal: str,
         site_scope: str | None = None, tiers: tuple[str, ...] | None = None) -> dict[str, Any]:
    """One window of a filed table, from gold, in the data door's envelope."""
    params = params or {}
    item_id = item_id_of(ref)
    shown = f"{PREFIX}{item_id}"
    if not (principal or "").strip() or principal == "@anonymous":
        raise NotServed("sign in, or present an API key, to read a filed table")
    clause, args = access_clause(principal, site_scope, tiers if tiers is not None else tiers_for(principal))
    cur.execute(f"SELECT {_TABLE_COLS} FROM {FILED_TABLES} WHERE item_id = %s AND {clause}",  # noqa: S608 - fixed text
                [item_id, *args])
    row = cur.fetchone()
    if row is None:
        raise _absent(shown)
    if row[10] != "served":
        raise NotServed(f"{shown} is not served: {row[11]}")
    info, cols, made = _info(row), [dict(c) for c in _json(row[12])], row[13]
    cur.execute(f"SELECT cells FROM {FILED_TABLE_ROWS} WHERE item_id = %s AND {clause} ORDER BY row_no",  # noqa: S608
                [item_id, *args])
    rows = [_json(r[0]) for r in cur.fetchall()]

    index = {c["name"]: i for i, c in enumerate(cols)}
    for raw in _many(params, "where") or ():
        w = _parse_where(raw)
        col, op = _resolve(cols, w.get("column")), str(w.get("op") or "=")
        op = "=" if op == "==" else op
        if op not in _OPS:
            raise BadRequest(f"where: no operator {op!r}; use one of {', '.join(_OPS)}")
        i = index[col["name"]]
        rows = [r for r in rows if _matches(r[i], op, w.get("value"), col["type"])]
    for entry in reversed(_many(params, "sort") or []):
        name, _, direction = str(entry).partition(":")
        i = index[_resolve(cols, name)["name"]]
        present = sorted((r for r in rows if r[i] is not None), key=lambda r, i=i: r[i],
                         reverse=direction.lower() == "desc")
        rows = present + [r for r in rows if r[i] is None]  # absent values last, both ways
    matched = len(rows)
    wanted = _many(params, "columns")
    picked = [_resolve(cols, c) for c in wanted] if wanted else list(cols)
    names = [c["name"] for c in picked]
    for c in list(picked):  # a quantity travels with its uncertainty
        for part in (c.get("uncertainty") or {}).values():
            if part not in names:
                names.append(part)
                picked.append(_resolve(cols, part))
    try:
        offset = max(0, int(params.get("offset") or 0))
        size = max(1, min(int(params.get("limit") or READ_LIMIT_DEFAULT), READ_LIMIT_MAX))
    except (TypeError, ValueError):
        raise BadRequest("limit and offset are whole numbers") from None
    window = rows[offset: offset + size]
    out_rows = [{c["name"]: r[index[c["name"]]] for c in picked} for r in window]
    next_offset = offset + len(window) if offset + len(window) < matched else None
    notes = []
    if next_offset is not None:
        notes.append(f"rows {offset + 1} to {offset + len(window)} of {matched:,}; ask again with "
                     f"offset={next_offset} for more (at most {READ_LIMIT_MAX:,} a read)")
    return {
        "data": {"table": info, "columns": picked, "rows": out_rows, "matched": matched, "offset": offset,
                 "next_offset": next_offset},
        "units": {c["name"]: c["unit"] for c in picked if c.get("unit")},
        "uncertainty": _uncertainty(picked, out_rows),
        "provenance": {
            "source": shown, "tier": "gold", "objects": [FILED_TABLES, FILED_TABLE_ROWS],
            "method": f"filed table, conformed whole from its bronze deposit by {made or 'the table normalizer'}; "
                      "values as filed",
            "rows": info["row_count"], "filed_by": info["filed_by"], "filed_at": info["filed_at"],
            "version": info["version"], **({"notes": notes} if notes else {}),
        },
    }


def catalog(cur: Any, *, principal: str, site_scope: str | None = None,
            tiers: tuple[str, ...] | None = None) -> list[dict[str, Any]]:
    """The filed tables this reader may read, newest first."""
    if not (principal or "").strip() or principal == "@anonymous":
        return []
    clause, args = access_clause(principal, site_scope, tiers if tiers is not None else tiers_for(principal))
    cur.execute(f"SELECT {_TABLE_COLS} FROM {FILED_TABLES} WHERE status = 'served' AND {clause} "  # noqa: S608
                "ORDER BY filed_at DESC NULLS LAST, item_id", args)
    out = []
    for row in cur.fetchall():
        cols = _json(row[12])
        out.append({**_info(row), "columns": [
            {k: c[k] for k in ("name", "label", "type", "unit", "uncertainty", "uncertainty_of") if k in c} for c in cols]})
    return out


def table_for_index(cur: Any, item_id: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[list[Any]]] | None:
    """``(table, columns, rows)`` of one served table for the retrieval index, or None when gold has none.

    The index is built once for every reader and carries the item's own labels on its
    chunks, so this read applies no reader's predicate; it is the indexer's, never a caller's.
    """
    cur.execute(f"SELECT {_TABLE_COLS} FROM {FILED_TABLES} WHERE item_id = %s AND status = 'served'",  # noqa: S608
                [item_id])
    row = cur.fetchone()
    if row is None:
        return None
    cur.execute(f"SELECT cells FROM {FILED_TABLE_ROWS} WHERE item_id = %s ORDER BY row_no", [item_id])  # noqa: S608
    return _info(row), [dict(c) for c in _json(row[12])], [_json(r[0]) for r in cur.fetchall()]


def open_for_index(item_id: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[list[Any]]] | None:
    """:func:`table_for_index` over a read-only connection to this node's medallion; None when
    there is no medallion here or gold has no such table."""
    try:
        import psycopg2

        from ._dsn import resolve_dsn

        conn = psycopg2.connect(resolve_dsn(), connect_timeout=5)
    except Exception:  # noqa: BLE001 - no medallion on this node
        return None
    try:
        conn.set_session(readonly=True, autocommit=True)
        with conn.cursor() as cur:
            return table_for_index(cur, item_id)
    except Exception:  # noqa: BLE001 - nothing conformed here yet
        return None
    finally:
        conn.close()


def _uncertainty(columns: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """What the filed uncertainty columns say about these rows: absence transmitted, never zero.

    Each row's magnitude is the filer's, with no declared sources (magnitude only). Rows are
    not combined here: how they correlate is not known from the file.
    """
    out: dict[str, Any] = {}
    for c in columns:
        pair = c.get("uncertainty")
        if not pair:
            continue
        valued = [r for r in rows if r.get(c["name"]) is not None]
        quantified = sum(1 for r in valued if all(r.get(p) is not None for p in pair.values()))
        out[c["name"]] = {
            **pair, "quantified": quantified, "unquantified": len(valued) - quantified,
            "complete": quantified == len(valued), "claimable": quantified > 0,
            **({"unit": c["unit"]} if c.get("unit") else {}),
        }
    if not out:
        return {"claimable": False, "kind": "nothing-reported", "columns": {},
                "note": "the table has no uncertainty column, so none is claimed"}
    return {
        "claimable": any(v["claimable"] for v in out.values()), "kind": "magnitude-only", "structured": False,
        "columns": out,
        "note": "each row's uncertainty is the magnitude filed beside its value; its sources and how rows "
                "correlate were not declared, so rows must not be combined as independent",
    }




def describe(columns: list[dict[str, Any]]) -> str:
    """``name (unit)`` for each column, for a sentence."""
    return ", ".join(c["name"] + (f" ({c['unit']})" if c.get("unit") else "") for c in columns)


def render_text(env: dict[str, Any], *, rows: int = 20) -> str:
    """The window as lines a terminal and a model both read: what it is, then the first rows."""
    data = env.get("data") or {}
    table = data.get("table") or {}
    cols = data.get("columns") or []
    shown = (data.get("rows") or [])[:rows]
    head = (f"{table.get('title') or table.get('name')} ({table.get('ref')}): {data.get('matched', 0):,} of "
            f"{table.get('row_count', 0):,} rows match; showing {len(shown)} of the {len(data.get('rows') or [])} "
            f"returned. Filed by {table.get('filed_by')}.")
    names = [c["name"] + (f" [{c['unit']}]" if c.get("unit") else "") for c in cols]
    lines = [head, " | ".join(names)]
    for r in shown:
        lines.append(" | ".join("" if r.get(c["name"]) is None else str(r.get(c["name"])) for c in cols))
    return "\n".join(lines)


__all__ = [
    "FILED_TABLES", "FILED_TABLE_ROWS", "PREFIX", "READ_LIMIT_DEFAULT", "READ_LIMIT_MAX", "BadRequest", "NotServed",
    "access_clause", "catalog", "describe", "is_ref", "item_id_of", "open_for_index", "read", "render_text", "table_for_index",
    "tiers_for",
]
