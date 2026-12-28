# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``workloads.list``: the workloads offered to this node and what became of each. Reads only."""

from __future__ import annotations

from typing import Any

from axiom.extensions.builtins.agents.a2a.vocabulary import TaskState
from axiom.infra.skills import SkillContext, SkillResult

DEFAULT_LIMIT = 50


def status_of(entry: Any) -> str:
    """How a workload reads to a person: a waiting one by its reason, any other by its state."""
    w = entry.workload
    if w.state is TaskState.SUBMITTED:
        return w.reason or "submitted"
    return w.state.value


def row(entry: Any) -> dict[str, Any]:
    w = entry.workload
    return {
        "id": w.id,
        "kind": w.kind,
        "status": status_of(entry),
        "state": w.state.value,
        "reason": w.reason,
        "offerer": entry.offerer,
        "pool": entry.pool,
        "origin": w.origin,
        "target": entry.target_id,
        "run_id": w.run_id,
        "deadline": w.deadline.isoformat() if w.deadline else None,
        "recorded_at": entry.recorded_at.isoformat(),
    }


def run(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    from . import open_store

    state = None
    if params.get("state"):
        try:
            state = TaskState(str(params["state"]))
        except ValueError:
            return SkillResult(
                ok=False,
                errors=[
                    f"{params['state']!r} is not a workload state; the states are "
                    + ", ".join(s.value for s in TaskState)
                ],
            )
    try:
        limit = max(int(params.get("limit") or DEFAULT_LIMIT), 1)
    except (TypeError, ValueError):
        return SkillResult(ok=False, errors=["limit is a whole number"])
    try:
        entries = open_store().list(state=state, target_id=str(params["target"]) if params.get("target") else None)
    except Exception as exc:  # noqa: BLE001 - a store that cannot be read is an answer, not a crash
        return SkillResult(ok=False, errors=[f"the workload store could not be read: {type(exc).__name__}: {exc}"])
    rows = [row(e) for e in reversed(entries)][:limit]
    if rows:
        from axiom.infra.cli_format import Column, table

        headers = ["id", "status", "kind", "offered by", "target", "reason"]
        cells = [
            [
                r["id"],
                r["status"],
                r["kind"],
                r["offerer"] or "-",
                r["target"] or "not placed",
                r["reason"] if r["state"] in ("rejected", "failed", "canceled") else "",
            ]
            for r in rows
        ]
        columns = [Column(header=h, wrap=i == len(headers) - 1) for i, h in enumerate(headers)]
        lines = [f"{len(rows)} workload(s):", *table(cells, columns, headers=True)]
    else:
        lines = ["No workloads match."]
    return SkillResult(ok=True, value={"count": len(rows), "workloads": rows, "text": "\n".join(lines)})


__all__ = ["DEFAULT_LIMIT", "row", "run", "status_of"]
