# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The readings family's answers to ``connector status`` and ``connector reload`` (RDG-013, RDG-016).

``rows`` lists every readings instrument with every other connector; ``reload`` applies
each instrument's trigger attachments (``reload.py``).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .status import all_status


def _detail(row: dict[str, Any]) -> str:
    parts = [f"{row['kind']} {row['state']}"]
    if row["state"] == "running":
        rate = f"{row['rate_hz']:g} Hz, " if row.get("rate_hz") else ""
        parts.append(f"{rate}{row['records']} records, {row['reconnects']} reconnects")
    if row.get("error") and row["state"] != "running":
        parts.append(str(row["error"]))
    if row.get("note"):
        parts.append(str(row["note"]))
    return "; ".join(parts)


def rows(state_dir: Path) -> list[dict[str, Any]]:
    """One row per declared readings instrument: connector, kind, health (ADR-220 §3), detail."""
    return [
        {
            "connector": row["name"],
            "kind": "readings",
            "source_kind": row["kind"],
            "health": row["health"],
            "detail": _detail(row),
            "credential_ref": row["credential_ref"],
        }
        for row in all_status(state_dir=Path(state_dir))
    ]


def reload(state_dir: Path, name: str | None = None) -> list[dict[str, Any]]:
    """The instruments ``connector reload [<name>]`` applies; ``[]`` if ``name`` is not one."""
    from .reload import reload_instruments

    return reload_instruments(Path(state_dir), name)


__all__ = ["reload", "rows"]
