# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The library's table normalizer: a filed delimited file as typed columns and rows (conform code).

Called by the data platform's filed-table conform pass
(``data_platform.conformance.filed_tables``) with the deposit's bytes and its
bronze record; it is the one place a filed table's cells are typed, its units
attached and its uncertainty columns paired, on the way into silver.

- **Types** are read from every row, not a sample.
- **Units** are only ever stated: by the header (``name [unit]``) or by the filer
  at upload (``unit.<column>``, or one ``units`` value ``a=kW; b=s``). Nothing is
  inferred from a column's name.
- **Uncertainty** is paired by convention: ``x`` with ``x_sigma`` / ``x_unc`` /
  ``x_uncertainty`` / ``x_err`` / ``x_stderr`` / ``u_x`` / ``sigma_x`` / ``unc_x`` (a
  magnitude), or ``x_low`` and ``x_high`` (an interval).
- **Size**: over :data:`MAX_ROWS` rows or :data:`MAX_CELLS` cells the table is
  refused with the limit stated; the file stays filed, listed and downloadable.
"""

from __future__ import annotations

import csv
import math
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.library.extract.core.tabular import _cell_type, _merge

#: A table with more rows or cells than this is not served.
MAX_ROWS = 50_000
MAX_CELLS = 1_000_000

_SIGMA_SUFFIXES = ("_sigma", "_unc", "_uncertainty", "_err", "_stderr")
_SIGMA_PREFIXES = ("u_", "sigma_", "unc_")
_NUMERIC = ("int", "float")
_HEADER_UNIT = re.compile(r"^(?P<name>.*?\S)\s*\[(?P<unit>[^\[\]]{1,32})\]\s*$")
class TooLarge(ValueError):
    def __init__(self, rows: int, columns: int) -> None:
        self.rows, self.columns = rows, columns
        super().__init__(
            f"{rows:,} rows x {columns} columns is over the served-table limit "
            f"({MAX_ROWS:,} rows, {MAX_CELLS:,} cells); the file is kept, listed and downloadable, "
            "and is not served as a table"
        )


@dataclass
class Conformed:
    name: str
    columns: list[dict[str, Any]]
    rows: list[list[Any]] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)


# ------------------------------------------------------------------------ conform


def slug(name: str) -> str:
    s = re.sub(r"[^0-9a-zA-Z]+", "_", name).strip("_").lower()
    return s or "column"


def stated_units(params: dict[str, Any] | None) -> dict[str, str]:
    """Units the filer stated at upload: ``unit.<column>`` values, or one ``units`` value ``a=kW; b=s``."""
    out: dict[str, str] = {}
    for k, v in (params or {}).items():
        if str(k).startswith("unit.") and isinstance(v, str) and v.strip():
            out[str(k)[5:].strip()] = v.strip()
    joined = (params or {}).get("units")
    if isinstance(joined, str):
        for part in re.split(r"[;\n]", joined):
            col, sep, unit = part.partition("=")
            if sep and col.strip() and unit.strip():
                out[col.strip()] = unit.strip()
    return out


def stated_labels(params: dict[str, Any] | None) -> dict[str, str]:
    """Display names the filer stated at upload: ``label.<column>`` values, or one ``labels`` value
    ``a=Load; b=Change``. A label is how a column is shown; the column keeps its name and id."""
    out: dict[str, str] = {}
    for k, v in (params or {}).items():
        if str(k).startswith("label.") and isinstance(v, str) and v.strip():
            out[str(k)[6:].strip()] = v.strip()
    joined = (params or {}).get("labels")
    if isinstance(joined, str):
        for part in re.split(r"[;\n]", joined):
            col, sep, label = part.partition("=")
            if sep and col.strip() and label.strip():
                out[col.strip()] = label.strip()
    return out


def _cast(value: str, kind: str) -> Any:
    v = (value or "").strip()
    if v == "":
        return None
    if kind == "int":
        try:
            return int(v)
        except ValueError:
            return None
    if kind == "float":
        try:
            f = float(v)
        except ValueError:
            return None
        return f if math.isfinite(f) else None
    if kind == "bool":
        return v.lower() == "true"
    return v


def conform_rows(header: list[str], raw: list[list[str]], *, units: dict[str, str] | None = None,
                 name: str = "", labels: dict[str, str] | None = None) -> Conformed:
    """Typed columns and cast rows from a header and string cells."""
    stated = {str(k): str(v) for k, v in (units or {}).items() if str(v).strip()}
    named = {str(k): str(v) for k, v in (labels or {}).items() if str(v).strip()}
    columns: list[dict[str, Any]] = []
    seen: dict[str, int] = {}
    for i, h in enumerate(header):
        label = (h or "").strip() or f"column {i + 1}"
        m = _HEADER_UNIT.match(label)
        base = slug(m.group("name") if m else label)
        seen[base] = seen.get(base, 0) + 1
        cid = base if seen[base] == 1 else f"{base}_{seen[base]}"
        col: dict[str, Any] = {"id": cid, "name": label}
        unit = stated.get(label) or stated.get(cid) or (m.group("unit").strip() if m else "")
        if unit:
            col["unit"] = unit
        shown = named.get(label) or named.get(cid)
        if shown:
            col["label"] = shown
        columns.append(col)
    n = len(columns)
    types = ["empty"] * n
    for r in raw:
        for i in range(min(n, len(r))):
            types[i] = _merge(types[i], _cell_type(r[i]))
    for col, t in zip(columns, types, strict=True):
        col["type"] = "str" if t == "empty" else t
    rows = [[_cast(r[i] if i < len(r) else "", columns[i]["type"]) for i in range(n)] for r in raw]
    _pair_uncertainty(columns)
    return Conformed(name=name, columns=columns, rows=rows)


def _pair_uncertainty(columns: list[dict[str, Any]]) -> None:
    """``x`` with ``x_sigma`` / ``x_unc`` / ``u_x`` (a magnitude), or ``x_low`` and ``x_high`` (an interval)."""
    numeric = {c["id"]: c for c in columns if c["type"] in _NUMERIC}
    for cid, col in numeric.items():
        if "uncertainty_of" in col:
            continue
        candidates = [cid + s for s in _SIGMA_SUFFIXES] + [p + cid for p in _SIGMA_PREFIXES]
        sigma = next((numeric[c] for c in candidates if c in numeric and c != cid), None)
        low, high = numeric.get(cid + "_low"), numeric.get(cid + "_high")
        if sigma is not None:
            col["uncertainty"] = {"sigma": sigma["name"]}
            parts = [sigma]
        elif low is not None and high is not None:
            col["uncertainty"] = {"low": low["name"], "high": high["name"]}
            parts = [low, high]
        else:
            continue
        for part in parts:
            part["uncertainty_of"] = col["name"]
            if col.get("unit") and not part.get("unit"):
                part["unit"] = col["unit"]  # an uncertainty is in its quantity's unit


def conform_file(path: Path, *, delimiter: str = ",", has_header: bool = True,
                 units: dict[str, str] | None = None, name: str = "",
                 labels: dict[str, str] | None = None) -> Conformed:
    """The whole delimited file as a served table. Raises :class:`TooLarge` over the limit."""
    with path.open("r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.reader(f, delimiter=delimiter)
        first = next(reader, None)
        if first is None:
            return Conformed(name=name, columns=[])
        header = first if has_header else [f"column {i + 1}" for i in range(len(first))]
        raw: list[list[str]] = [] if has_header else [first]
        width = max(1, len(header))
        over = False
        count = len(raw)
        for row in reader:
            if not any(cell.strip() for cell in row):
                continue  # a blank line is not a row
            count += 1
            if count > MAX_ROWS or count * width > MAX_CELLS:
                over = True
                continue  # keep counting, so the refusal states the true size
            raw.append(row)
    if over:
        raise TooLarge(count, len(header))
    return conform_rows(header, raw, units=units, name=name, labels=labels)




def normalize(path: Path, record: dict[str, Any]) -> dict[str, Any]:
    """The conform pass's normalizer: ``{"status", "name", "columns", "rows", "row_count", "detail"}``."""
    extra = dict(record.get("extra") or {})
    params = dict(extra.get("params") or {})
    name = Path(str(record.get("display_name") or "table")).stem
    made = f"{extra.get('extractor') or 'core.extract.delimited'}"
    try:
        table = conform_file(path, delimiter=str(params.get("delimiter") or extra.get("delimiter") or ","),
                             has_header=bool(extra.get("has_header", True)), units=stated_units(params), name=name,
                             labels=stated_labels(params))
    except TooLarge as exc:
        return {"status": "refused", "name": name, "columns": [], "rows": [], "row_count": exc.rows,
                "detail": str(exc), "normalizer": made}
    return {"status": "served", "name": table.name, "columns": table.columns, "rows": table.rows,
            "row_count": table.row_count, "detail": "", "normalizer": made}


__all__ = ["MAX_CELLS", "MAX_ROWS", "Conformed", "TooLarge", "conform_file", "conform_rows", "normalize",
           "slug", "stated_labels", "stated_units"]
