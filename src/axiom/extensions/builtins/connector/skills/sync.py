# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``connector.sync`` skill: run or report the sync of memory-store connections.

ADR-056 thin wrapper: ``axi connector sync run`` and ``axi connector sync status`` call this.
The work is in ``memory_store_sync`` (the runner) and ``memory_store`` (the providers).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom.extensions.builtins.connector import memory_store_schedule as schedule
from axiom.extensions.builtins.connector.memory_store import (
    MemoryStoreConnection,
    build_provider,
    default_connections,
)
from axiom.extensions.builtins.connector.memory_store_sync import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_BUDGET_SECONDS,
    SyncRunner,
    SyncSpec,
)
from axiom.infra.skills import SkillContext, SkillResult


def _state_dir(ctx: SkillContext, params: dict[str, Any]):
    from pathlib import Path

    if params.get("state_dir"):
        return Path(params["state_dir"])
    return Path(ctx.state_dir) / "connectors" / "memory-store"


def _connections(params: dict[str, Any]) -> list[MemoryStoreConnection]:
    wanted = params.get("harness") or []
    rooted: dict[str, list[str]] = {}
    if params.get("root"):
        for h in wanted:
            rooted[h] = list(params["root"])
    conns = default_connections(rooted=rooted, home=params.get("home"))
    if wanted:
        conns = [c for c in conns if c.harness in wanted]
    return conns


def _principal(params: dict[str, Any]) -> str:
    if params.get("principal"):
        return params["principal"]
    from axiom.memory.session_capture import resolve_principal_id

    return resolve_principal_id(None)


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Params: ``action`` (``run``, ``status``, ``enable`` or ``disable``), ``harness`` (list; default: the three
    home-folder stores), ``root`` (project folders for rules-file tools), ``every`` (minutes
    between scheduled runs, for ``enable``), ``budget`` (seconds a run may take), plus injection points for tests: ``runner``, ``providers``, ``principal``,
    ``state_dir``."""
    action = params.get("action") or "status"
    if action not in ("run", "status", "enable", "disable", "tick"):
        return SkillResult(
            ok=False,
            errors=[f"unknown sync action {action!r}: use run, status, enable or disable"],
        )
    if action in ("enable", "disable"):
        return _schedule(action, params)
    if action == "tick":
        # What the platform scheduler calls every few minutes: run when the interval has passed.
        outcome: dict[str, Any] = {}

        def _run() -> None:
            result = run({**params, "action": "run"}, ctx)
            outcome.update(ok=result.ok, errors=list(result.errors), results=(result.value or {}).get("results"))

        value = schedule.tick(run=_run, state_dir=params.get("state_dir"))
        return SkillResult(ok=outcome.get("ok", True), value={**value, **outcome}, errors=outcome.get("errors", []))

    principal = _principal(params)
    try:
        if params.get("providers") is not None:
            specs = [SyncSpec(n, p, principal) for n, p in params["providers"].items()]
        else:
            specs = [
                SyncSpec(c.harness, build_provider(c, principal), principal) for c in _connections(params)
            ]
    except ValueError as exc:
        return SkillResult(ok=False, errors=[str(exc)])

    runner = params.get("runner") or SyncRunner(
        state_dir=_state_dir(ctx, params),
        composition_factory=_default_composition,
        budget_seconds=float(params.get("budget") or DEFAULT_BUDGET_SECONDS),
        batch_size=DEFAULT_BATCH_SIZE,
    )
    interval = float(params.get("interval") or _configured_interval(params))

    if action == "run":
        results = runner.run_all(specs, dry_run=bool(params.get("dry_run")))
        rows = [r.as_record() | {"connection": r.connection} for r in results]
        failed = [r for r in results if r.outcome == "failed"]
        return SkillResult(
            ok=not failed,
            value={"sync": "run", "results": rows, "dry_run": bool(params.get("dry_run"))},
            errors=[f"{r.connection}: {r.error}" for r in failed],
        )

    statuses = [runner.status(s, interval=interval) for s in specs]
    rows = [
        {
            "connection": st.connection,
            "state": st.state.value,
            "reason": st.reason,
            "backlog": st.backlog,
            "last_success_at": st.last_success_at,
            "last_run": st.last_run,
        }
        for st in statuses
    ]
    return SkillResult(
        ok=True,
        value={"sync": "status", "connections": rows, "schedule": schedule.check(
            state_dir=params.get("state_dir") and Path(params["state_dir"]) or None
        )},
    )


def _configured_interval(params: dict[str, Any]) -> float:
    cfg = schedule.load_config(params.get("state_dir"))
    return float(cfg.get("interval_minutes") or schedule.DEFAULT_INTERVAL_MINUTES) * 60


def _schedule(action: str, params: dict[str, Any]) -> SkillResult:
    try:
        if action == "enable":
            value = schedule.enable(
                interval_minutes=int(params.get("every") or schedule.DEFAULT_INTERVAL_MINUTES),
                state_dir=params.get("state_dir"),
            )
        else:
            value = schedule.disable(state_dir=params.get("state_dir"))
    except ValueError as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    return SkillResult(ok=True, value={"sync": "schedule", **value})


def _default_composition():
    from axiom.extensions.builtins.memory.cli import _build_default_composition

    return _build_default_composition()
