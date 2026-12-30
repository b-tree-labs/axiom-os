# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``workloads.show``: one workload, its admission decision and its receipt chain. Reads only."""

from __future__ import annotations

from typing import Any

from axiom.extensions.builtins.workloads.envelope import needs_to_document
from axiom.extensions.builtins.workloads.receipts import verify_chain
from axiom.extensions.builtins.workloads.store import workload_to_document
from axiom.infra.skills import SkillContext, SkillResult

from .list import status_of


def _refused(code: str, why: str, fix: str) -> SkillResult:
    return SkillResult(ok=False, errors=[f"{why} {fix}"], unmet=[{"id": code, "why": why, "fix": fix}])


def run(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    from . import open_store

    workload_id = str(params.get("id") or "").strip()
    if not workload_id:
        return _refused("workload_id_missing", "No workload id was given.", "Pass id; workloads.list shows the ids.")
    try:
        store = open_store()
        entry = store.get(workload_id)
        chain = store.receipts(workload_id) if entry is not None else []
    except Exception as exc:  # noqa: BLE001 - a store that cannot be read is an answer, not a crash
        return SkillResult(ok=False, errors=[f"the workload store could not be read: {type(exc).__name__}: {exc}"])
    if entry is None:
        return _refused(
            "workload_not_found",
            f"No workload {workload_id} is recorded on this node.",
            "Check the id; workloads.list shows the ones recorded here.",
        )
    w = entry.workload
    admission = entry.admission.to_dict() if entry.admission is not None else None
    broken = verify_chain(chain)
    lines = [
        f"{w.id}: {w.kind}, {status_of(entry)}" + (f" ({w.reason})" if w.reason else ""),
        f"  offered by {entry.offerer or w.origin} from {w.origin}, owner {w.owner}",
        f"  target: {entry.target_id or 'not placed'}; run: {w.run_id or 'none'}",
    ]
    if admission is not None:
        lines.append(f"  admission: {admission['chosen']}")
        lines += [
            f"    {e['question']}: {e['answer']}" + (f" ({e['code']})" if e.get("code") else "")
            for e in admission["evidence"]
        ]
        lines += [f"    {u['id']}: {u['why']} Fix: {u['fix']}" for u in admission["unmet"]]
    lines.append("  history: " + ", ".join(f"{r.state}{' (' + r.reason + ')' if r.reason else ''}" for r in chain))
    lines.append("  the receipt chain " + ("is unbroken" if not broken else f"is broken: {broken}"))
    return SkillResult(
        ok=True,
        value={
            "workload": workload_to_document(w),
            "status": status_of(entry),
            "needs": needs_to_document(entry.needs),
            "offerer": entry.offerer,
            "pool": entry.pool,
            "target": entry.target_id,
            "admission": admission,
            "receipts": [r.to_dict() for r in chain],
            "chain_verified": not broken,
            "chain_problem": broken,
            "text": "\n".join(lines),
        },
    )


__all__ = ["run"]
