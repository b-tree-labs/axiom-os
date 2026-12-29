# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``connector reload`` for readings instruments: apply a changed trigger attachment (RDG-013).

A trigger is attached by editing an instrument's ``[[connector.params.triggers]]`` and
running ``connector reload``, not by a verb. This checks the attachments, asks the copy
holding the instrument to apply them (``<state>/readings/reload/<name>``, which the
holder reads within a second), and waits briefly for its answer, so the row says whether
the change is running, pending, or waits for capture to start.

Only triggers are applied: a changed source, channel map, sensitivity or size applies at
the next start, and the row says so.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from . import state as rs
from .triggers import TriggerCatalog

#: How long reload waits for the holder to say it applied the change.
ACK_WAIT_S = 3.0


def _command() -> str:
    from .naming import command

    return command()


def reload_instruments(
    state_dir: Path,
    name: str | None = None,
    *,
    wait_s: float = ACK_WAIT_S,
    catalog: TriggerCatalog | None = None,
) -> list[dict[str, Any]]:
    """One row per instrument reloaded (``[]`` if ``name`` is not one): ``connector``,
    ``kind``, ``health``, ``detail``, ``triggers``, ``errors``, ``applied`` (``running`` |
    ``pending`` | ``not-running``)."""
    from .connector import ConnectorNotFound, NotAReadingsConnector, list_connectors, load
    from .runner import check_attachments
    from .sources import InvalidSourceConfig
    from .status import instrument_status
    from .triggers import catalog as default_catalog

    sd = Path(state_dir)
    if name:
        try:
            connectors = [load(name, state_dir=sd)]
        except (ConnectorNotFound, NotAReadingsConnector):
            return []
        except InvalidSourceConfig as exc:
            return [_row(name, "failed", f"{exc}. Fix: {exc.fix}", [], [str(exc)], "not-running")]
    else:
        connectors = list_connectors(state_dir=sd)
    found = catalog if catalog is not None else default_catalog(refresh=True)

    asked: dict[str, tuple[str, int]] = {}
    checked: dict[str, list[str]] = {}
    for connector in connectors:
        checked[connector.name] = check_attachments(connector.triggers, found)
        holder = _holder(connector.name, sd)
        request = rs.request_reload(connector.name, sd)
        if holder is not None:
            asked[connector.name] = (request, holder)

    acks = _wait_for_acks(sd, asked, wait_s)
    rows = []
    for connector in connectors:
        attached = [str(t.get("name")) for t in connector.triggers if t.get("name")]
        held = connector.name in asked
        ack = acks.get(connector.name)
        errors = list(ack["errors"]) if ack else checked[connector.name]
        if held and ack and ack.get("applied") is False:
            applied = "running"
            kept = ", ".join(ack["running"]) or "none"
            detail = (
                f"not applied: the running capture (pid {asked[connector.name][1]}) keeps its "
                f"previous triggers ({kept})"
            )
        elif held and ack:
            applied = "running"
            detail = (
                f"applied to the running capture (pid {asked[connector.name][1]}): "
                f"{', '.join(ack['running']) or 'no triggers'}"
            )
        elif held:
            applied = "pending"
            detail = (
                "asked the running capture to apply them; it has not answered yet "
                f"(`{_command()} status {connector.name}` shows when it has)"
            )
        else:
            applied = "not-running"
            detail = (
                f"checked; they apply when capture starts: `{_command()} start {connector.name}`"
            )
        if errors:
            health = "degraded" if held else "failed"
            detail += "; " + "; ".join(errors)
        else:
            health = instrument_status(connector, state_dir=sd)["health"]
        if ack and ack.get("note"):
            detail += f"; {ack['note']}"
        rows.append(_row(connector.name, health, detail, attached, errors, applied))
    return rows


def _row(
    name: str, health: str, detail: str, triggers: list[str], errors: list[str], applied: str
) -> dict[str, Any]:
    return {
        "connector": name,
        "kind": "readings",
        "health": health,
        "detail": detail,
        "triggers": triggers,
        "errors": errors,
        "applied": applied,
    }


def _holder(name: str, state_dir: Path) -> int | None:
    """The pid of the live copy holding ``name`` and saying so, or ``None``."""
    holder = rs.claim_holder(name, state_dir)
    live = rs.read_live(name, state_dir) or {}
    if not holder or not holder["alive"] or holder["pid"] != live.get("pid"):
        return None
    if live.get("state") in ("stopped", "failed", "waiting"):
        return None
    return int(holder["pid"]) if holder["pid"] is not None else None


def _wait_for_acks(
    state_dir: Path, asked: dict[str, tuple[str, int]], wait_s: float
) -> dict[str, dict[str, Any]]:
    deadline = time.monotonic() + max(0.0, wait_s)
    acks: dict[str, dict[str, Any]] = {}
    while True:
        for name, (request, _pid) in asked.items():
            if name in acks:
                continue
            ack = (rs.read_live(name, state_dir) or {}).get("reload") or {}
            if ack.get("request") == request:
                acks[name] = ack
        if len(acks) == len(asked) or time.monotonic() >= deadline:
            return acks
        time.sleep(0.1)


__all__ = ["ACK_WAIT_S", "reload_instruments"]
