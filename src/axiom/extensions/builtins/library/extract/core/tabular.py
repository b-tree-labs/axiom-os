# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Delimited text and Parquet: columns, types, a bounded sample, the true row count, and series shape.

A delimited file is streamed, never loaded: a multi-gigabyte export is counted
and profiled in one pass with a bounded sample. When the first column is time
(or a monotonic number) and others are numeric, the result says it is a series
(``features.series``) and carries a chart representation, which is how a table
that is really a measurement becomes a chart preview.

The retrieval text is not the file's bytes: it is a description of the table
(columns, units, row count, the ``library:<item id>`` reference the data tool
reads) followed by rows as ``column: value`` pairs, in blocks that break only
between rows, so every indexed chunk names its columns. The whole table is
deposited for the data path (``table_deposit``) and typed by the conform pass (``table_conform``), not here.
"""

from __future__ import annotations

import csv
import io
import math
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any

from axiom.extensions.builtins.library.extract.contract import (
    ExtractionContext,
    ExtractionResult,
    ExtractorUnavailable,
    Table,
    TextSection,
)

SAMPLE_ROWS = 50
#: Rows written into the retrieval text; a longer table indexes these and a column summary.
RAG_ROWS = 200
#: Characters in one retrieval block (under the chunker's window, so a block is one chunk).
RAG_BLOCK_CHARS = 700
#: Distinct values tracked per column for the summary; past this it says "more than".
DISTINCT_MAX = 200
#: Points kept per series for the chart representation (evenly decimated).
CHART_POINTS = 2000


def _parse_time(value: str) -> datetime | None:
    v = value.strip()
    if not v or len(v) < 8 or not any(c in v for c in "-/:T"):
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00").replace("/", "-"))
    except ValueError:
        return None


def _num(value: str) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _cell_type(value: str) -> str:
    v = value.strip()
    if v == "":
        return "empty"
    try:
        int(v)
        return "int"
    except ValueError:
        pass
    if _num(v) is not None:
        return "float"
    if _parse_time(v) is not None:
        return "datetime"
    if v.lower() in ("true", "false"):
        return "bool"
    return "str"


_RANK = {"empty": 0, "bool": 1, "int": 2, "float": 3, "datetime": 4, "str": 5}


def _merge(a: str, b: str) -> str:
    if a == "empty":
        return b
    if b == "empty" or a == b:
        return a
    if {a, b} == {"int", "float"}:
        return "float"
    return "str"


def delimited(ctx: ExtractionContext) -> ExtractionResult:
    head = ctx.head_text or ""
    suffix = PurePosixPath(ctx.file_name.lower()).suffix
    try:
        dialect = csv.Sniffer().sniff(head[:16384], delimiters=",\t;|")
        delimiter = dialect.delimiter
    except csv.Error:
        delimiter = "\t" if suffix == ".tsv" else ","
    has_header = True
    try:
        has_header = csv.Sniffer().has_header(head[:16384])
    except csv.Error:
        pass
    with ctx.path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.reader(f, delimiter=delimiter)
        first = next(reader, None)
        if first is None:
            return ExtractionResult(summary="empty table", warnings=["the file has no rows"])
        columns = [c.strip() or f"column {i + 1}" for i, c in enumerate(first)] if has_header else [
            f"column {i + 1}" for i in range(len(first))
        ]
        sample: list[list[Any]] = [] if has_header else [first]
        lead: list[list[str]] = [] if has_header else [first]
        distinct: list[set[str] | None] = [set() for _ in columns]
        types = ["empty"] * len(columns)
        count = 0 if has_header else 1
        numeric_min: list[float | None] = [None] * len(columns)
        numeric_max: list[float | None] = [None] * len(columns)
        # Keep every k-th row for the chart; k doubles as the file grows, so the
        # kept set stays bounded without knowing the row count in advance.
        keep: list[list[str]] = []
        stride = 1
        last_report = 0
        for row in reader:
            count += 1
            if len(sample) < SAMPLE_ROWS:
                sample.append(row[: len(columns)] + [""] * max(0, len(columns) - len(row)))
            if len(lead) < RAG_ROWS:
                lead.append(row)
            for i, cell in enumerate(row[: len(columns)]):
                seen = distinct[i]
                if seen is not None and cell.strip():
                    seen.add(cell.strip())
                    if len(seen) > DISTINCT_MAX:
                        distinct[i] = None
                if count <= 5000:
                    types[i] = _merge(types[i], _cell_type(cell))
                n = _num(cell)
                if n is not None:
                    numeric_min[i] = n if numeric_min[i] is None else min(numeric_min[i], n)
                    numeric_max[i] = n if numeric_max[i] is None else max(numeric_max[i], n)
            if count % stride == 0:
                keep.append(row)
                if len(keep) >= CHART_POINTS * 2:
                    keep = keep[::2]
                    stride *= 2
            if count - last_report >= 200_000:
                last_report = count
                try:
                    ctx.report(f.buffer.tell() / max(1, ctx.size))  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass
    col_types = dict(zip(columns, types, strict=False))
    stats = {
        c: {"min": numeric_min[i], "max": numeric_max[i]}
        for i, c in enumerate(columns)
        if types[i] in ("int", "float") and numeric_min[i] is not None
    }
    units = _stated_units(columns, ctx.params)
    table = Table(name=PurePosixPath(ctx.file_name).stem, columns=columns, rows=sample, row_count=count,
                  types=col_types, units=units, labels=_stated_labels(columns, ctx.params))
    features: dict[str, Any] = {"columns": len(columns), "rows": count}
    preview = _series_preview(ctx.file_name, columns, types, keep)
    if preview is not None:
        features["series"] = True
    text = [TextSection(_retrieval_text(table.name, columns, types, units, lead, count, stats, distinct,
                                        getattr(ctx, "item_id", "") or ""))]
    return ExtractionResult(
        metadata={"delimiter": delimiter, "header": has_header, "columns": columns, "stats": stats},
        features=features,
        tables=[table],
        text=text,
        preview=preview,
        summary=f"Table, {count:,} rows x {len(columns)} columns" + (" (a series)" if preview else ""),
    )


def _stated_units(columns: list[str], params: dict[str, Any] | None) -> dict[str, str]:
    """Units the filer stated at upload, by column. Nothing is read off a column's name."""
    from axiom.extensions.builtins.library.table_conform import slug, stated_units

    stated = stated_units(params)
    out: dict[str, str] = {}
    for c in columns:
        unit = stated.get(c) or stated.get(slug(c))
        if unit:
            out[c] = unit
    return out


def _stated_labels(columns: list[str], params: dict[str, Any] | None) -> dict[str, str]:
    """Display names the filer stated at upload, by column."""
    from axiom.extensions.builtins.library.table_conform import slug, stated_labels

    stated = stated_labels(params)
    return {c: stated.get(c) or stated[slug(c)] for c in columns if stated.get(c) or stated.get(slug(c))}


def gold_retrieval_text(item_id: str) -> str | None:
    """The retrieval text of a filed table, built from its gold rows (ADR-079: the index is a
    projection of gold). ``None`` when gold has no such table on this node."""
    from axiom.extensions.builtins.data_platform import filed_tables

    got = filed_tables.open_for_index(item_id)
    if got is None:
        return None
    table, cols, rows = got

    def said(v: Any) -> str:
        if v is None:
            return ""
        return format(v, ".12g") if isinstance(v, float) else str(v)

    columns = [c["name"] for c in cols]
    types = [c.get("type") or "str" for c in cols]
    units = {c["name"]: c["unit"] for c in cols if c.get("unit")}
    stats: dict[str, Any] = {}
    distinct: list[set[str] | None] = []
    for i, c in enumerate(cols):
        values = [r[i] for r in rows if i < len(r) and r[i] is not None]
        if types[i] in ("int", "float") and values:
            stats[c["name"]] = {"min": min(values), "max": max(values)}
        seen = {said(v) for v in values}
        distinct.append(seen if len(seen) <= DISTINCT_MAX else None)
    lead = [[said(v) for v in r] for r in rows[:RAG_ROWS]]
    return _retrieval_text(str(table["name"]), columns, types, units, lead, len(rows), stats, distinct, item_id)


def _shown(cell: str) -> str:
    return " ".join(cell.split())[:200]


def _retrieval_text(name: str, columns: list[str], types: list[str], units: dict[str, str], rows: list[list[str]],
                    count: int, stats: dict[str, Any], distinct: list[set[str] | None], item_id: str) -> str:
    """The table as text a search can match and a model can read: every block names its columns.

    A description (what the table is, its columns and units, and the reference that reads or
    plots it), then the rows as ``column: value`` pairs in blocks that begin with the table's
    name and break only between rows (or, for a row wider than a block, between cells). A long
    table indexes its first :data:`RAG_ROWS` rows and a per-column summary, and says so.
    """
    from axiom.rag.chunker import BLOCK_BREAK

    ref = f"library:{item_id}" if item_id else ""
    named = [c + (f" ({units[c]})" if units.get(c) else "") for c in columns]
    capped = count > len(rows)
    head = [f"# Table: {name}", "",
            f"A filed table, {count:,} rows x {len(columns)} columns."
            + (f" This text holds the first {len(rows):,} of {count:,} rows and a summary of every column; "
               "the whole table is read through the data tool." if capped else "")]
    if ref:
        head.append(f"Read or plot it with the data tool: data.table with dataset \"{ref}\" "
                    "(columns, where, sort and limit select rows; a chart is drawn from what it returns).")
    blocks = ["\n".join(head)]
    # The column list, in blocks: a wide table's names do not fit one.
    line = "Columns: "
    for i, col in enumerate(named):
        piece = col + (", " if i < len(named) - 1 else ".")
        if len(line) + len(piece) > RAG_BLOCK_CHARS:
            blocks.append(line.rstrip())
            line = f"Columns of table {name} (continued): "
        line += piece
    if len(blocks) == 1 and len(blocks[0]) + len(line) < RAG_BLOCK_CHARS:
        blocks[0] += "\n" + line  # a narrow table's description and columns are one chunk
    else:
        blocks.append(line)
    label = f"Table {name}" + (f" ({ref})" if ref else "")

    def flush(first: int, last: int, lines: list[str]) -> None:
        if lines:
            span = f"row {first}" if first == last else f"rows {first} to {last}"
            blocks.append(f"{label}, {span} of {count:,}:\n" + "\n".join(lines))

    room = RAG_BLOCK_CHARS - len(label) - 40
    pending: list[str] = []
    start = 1
    used = 0
    for n, row in enumerate(rows, start=1):
        pairs = [f"{c}: {_shown(v)}" + (f" {units[c]}" if units.get(c) else "")
                 for c, v in zip(columns, row, strict=False) if v.strip()]
        lines, cur = [], f"row {n}: "
        for pair in pairs:
            if len(cur) + len(pair) + 2 > room and not cur.endswith(": "):
                lines.append(cur.rstrip("; "))
                cur = f"row {n} (continued): "
            cur += pair + "; "
        lines.append(cur.rstrip("; "))
        for line in lines:
            if pending and used + len(line) + 1 > room:
                flush(start, n if line is not lines[0] else n - 1, pending)
                pending, used, start = [], 0, n
            pending.append(line)
            used += len(line) + 1
    flush(start, len(rows), pending)
    summary = [f"Column summary of table {name}" + (f" ({ref})" if ref else "") + f", over all {count:,} rows:"]
    for i, c in enumerate(columns):
        if c in stats:
            unit = f" {units[c]}" if units.get(c) else ""
            summary.append(f"{c}: min {stats[c]['min']:g}{unit}, max {stats[c]['max']:g}{unit}")
        elif types[i] != "empty":
            seen = distinct[i]
            if seen is None:
                summary.append(f"{c}: more than {DISTINCT_MAX} distinct values")
            else:
                shown = ", ".join(sorted(seen)[:8]) + (", ..." if len(seen) > 8 else "")
                summary.append(f"{c}: {len(seen)} distinct value{'s' if len(seen) != 1 else ''} ({shown})"[:300])
    cur: list[str] = []
    for line in summary:
        if cur and sum(len(x) + 1 for x in cur) + len(line) > RAG_BLOCK_CHARS:
            blocks.append("\n".join(cur))
            cur = [f"Column summary of table {name} (continued):"]
        cur.append(line)
    blocks.append("\n".join(cur))
    return f"\n\n{BLOCK_BREAK}\n\n".join(blocks) + "\n"


def _series_preview(name: str, columns: list[str], types: list[str], rows: list[list[str]]) -> dict[str, Any] | None:
    if len(columns) < 2 or not rows:
        return None
    x_kind = types[0]
    if x_kind not in ("datetime", "int", "float"):
        return None
    ys = [i for i, t in enumerate(types[1:], start=1) if t in ("int", "float")][:8]
    if not ys:
        return None
    xs: list[Any] = []
    for r in rows:
        if not r:
            xs.append(None)
            continue
        if x_kind == "datetime":
            t = _parse_time(r[0])
            xs.append(t.isoformat() if t else None)
        else:
            xs.append(_num(r[0]))
    if x_kind != "datetime":
        clean = [x for x in xs if x is not None]
        if any(b < a for a, b in zip(clean, clean[1:], strict=False)):
            return None  # not a series axis
    series = []
    for i in ys:
        pts = [[x, _num(r[i]) if i < len(r) else None] for x, r in zip(xs, rows, strict=False) if x is not None]
        series.append({"name": columns[i], "kind": "line", "points": pts[:CHART_POINTS]})
    return {
        "type": "chart",
        "title": PurePosixPath(name).stem,
        "x": {"label": columns[0], "scale": "time" if x_kind == "datetime" else "linear"},
        "y": {"label": ", ".join(columns[i] for i in ys[:3]) + ("…" if len(ys) > 3 else ""), "scale": "linear"},
        "series": series,
    }


def parquet(ctx: ExtractionContext) -> ExtractionResult:
    try:
        import pyarrow.parquet as pq
    except ImportError as exc:
        raise ExtractorUnavailable("pyarrow is not installed (pip install pyarrow)") from exc
    pf = pq.ParquetFile(str(ctx.path))
    schema = pf.schema_arrow
    columns = [f.name for f in schema]
    types = {f.name: str(f.type) for f in schema}
    rows: list[list[Any]] = []
    if pf.metadata.num_row_groups:
        batch = next(pf.iter_batches(batch_size=SAMPLE_ROWS), None)
        if batch is not None:
            rows = [list(r.values()) for r in batch.to_pylist()]
    meta = {
        "columns": columns,
        "row_groups": pf.metadata.num_row_groups,
        "created_by": pf.metadata.created_by,
        "key_value_metadata": {
            k.decode(errors="replace"): v.decode(errors="replace")[:200]
            for k, v in (schema.metadata or {}).items()
            if not k.startswith(b"ARROW:")
        },
    }
    count = pf.metadata.num_rows
    return ExtractionResult(
        metadata=meta,
        features={"columns": len(columns), "rows": count},
        tables=[Table(name=PurePosixPath(ctx.file_name).stem, columns=columns, rows=rows, row_count=count, types=types)],
        summary=f"Parquet, {count:,} rows x {len(columns)} columns",
    )


def read_csv_text(data: str) -> list[list[str]]:
    """Small helper for tests and previewers."""
    return list(csv.reader(io.StringIO(data)))


__all__ = ["delimited", "parquet", "read_csv_text"]
