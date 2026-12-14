# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The ``status`` view: declaration, last verify and live session, joined per instrument (RDG-007).

Capture runs in another process, so the session half comes from the snapshot the claim
holder writes. A snapshot is believed only while its writer still holds the claim: one
left by a process that has exited reads as ``stopped``. Health follows ADR-220 §3; the
source's own description is ``redacted()``, so no output holds a credential.

An instrument is ``degraded`` while it is started and not delivering, while a trigger
has failed, and while its journal refuses records.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from . import state as rs
from .connector import ConnectorNotFound, ReadingsConnector, list_connectors, load
from .naming import cli_name
from .naming import command as _command
from .sources import ReadingsSourceError, source_kind

#: Session states that mean a started instrument is not delivering records.
_TROUBLED = ("reconnecting", "waiting")
#: States a snapshot may say without a live writer behind it.
_TERMINAL = ("stopped", "failed")


def _describe_source(connector: ReadingsConnector) -> dict[str, Any]:
    """The kind's own redacted description, built without resolving the credential."""
    try:
        return dict(
            source_kind(connector.source_kind).build(connector.source_params(), None).redacted()
        )
    except (ReadingsSourceError, LookupError, ValueError) as exc:
        return {"kind": connector.source_kind, "error": str(exc)}


def _attached(connector: ReadingsConnector) -> dict[str, Any]:
    """``{name: config}`` as the runner would build it; a table it cannot read maps to itself."""
    from .triggers import TriggerConfigError, split_attachment

    out: dict[str, Any] = {}
    for table in connector.triggers:
        try:
            name, config = split_attachment(table)
        except TriggerConfigError:
            name = str(table.get("name") or "?") if isinstance(table, Mapping) else "?"
            config = dict(table) if isinstance(table, Mapping) else {}
        out[name] = None if name in out else config
    return out


def _trigger_notes(
    name: str, triggers: list[dict[str, Any]], attached: dict[str, Any]
) -> list[str]:
    notes = [
        f"trigger {t['name']} failed: {t.get('last_error')}"
        + (f". Fix: {t['fix']}" if t.get("fix") else "")
        for t in triggers
        if t.get("state") == "failed"
    ]
    running = {t["name"]: t.get("config") for t in triggers}
    if running != attached:
        notes.append(
            f"the triggers in its file differ from the running ones: "
            f"`{cli_name()} connector reload {name}` applies them"
        )
    return notes


def instrument_status(
    connector: ReadingsConnector, *, state_dir: Path, now: float | None = None
) -> dict[str, Any]:
    """One row: kind, source, credential_ref, health, state, started, pid, records, rate_hz,
    last_record_age_s, reconnects, partial, repeats, unwritten, clock_offset_s, journal,
    error, fix, note, verify, standby, attached, triggers."""
    now = time.time() if now is None else now
    name = connector.name
    started = rs.is_started(name, state_dir)
    record = rs.read_verify_record(name, state_dir)
    live = rs.read_live(name, state_dir) or {}
    holder = rs.claim_holder(name, state_dir)
    believed = (
        bool(live) and holder is not None and holder["alive"] and holder["pid"] == live.get("pid")
    )
    if believed:
        state = str(live.get("state") or "connecting")
    elif live.get("state") in _TERMINAL:
        state = str(live["state"])
    else:
        state = "stopped"
    session = live if (believed or state in _TERMINAL) else {}
    last_record_at = session.get("last_record_at")
    standby = [
        {"copy_id": s.get("copy_id"), "pid": s.get("pid"), "buffered": s.get("buffered")}
        for s in rs.read_standby(name, state_dir)
    ]
    attached = _attached(connector)
    triggers = [t for t in (live.get("triggers") or []) if isinstance(t, dict)] if believed else []
    failed_trigger = any(t.get("state") == "failed" for t in triggers)
    journal = session.get("journal") or None
    refusing = bool(journal and journal.get("unwritten"))

    if record is None:
        health, note = "unmounted", f"not verified yet: `{_command()} verify {name}`"
    elif not record.ok:
        health, note = "failed", record.fix or "the last verify failed"
    elif (
        state in _TROUBLED
        or state == "failed"
        or (started and state == "stopped")
        or failed_trigger
        or refusing
    ):
        health, note = "degraded", ""
    else:
        health, note = "ready", ""
    if started and not believed:
        note = f"started, but nothing is capturing it: `{_command()} start {name}` brings it back"
    elif state == "waiting":
        note = "waiting for another copy to release it (an overlap switch)"
    elif state == "reconnecting" and session.get("fix"):
        note = str(session["fix"])
    if believed and refusing:
        note = "; ".join(
            n
            for n in [
                note,
                f"its journal is full and refuses records ({journal['unwritten']} so far): raise "
                f"max_journal_mb in its file and restart it",
            ]
            if n
        )
    if believed:
        note = "; ".join(n for n in [note, *_trigger_notes(name, triggers, attached)] if n)

    return {
        "name": name,
        "kind": connector.source_kind,
        "source": _describe_source(connector),
        "credential_ref": connector.credential_ref,
        "channel_map": connector.channel_map,
        "sensitivity": connector.sensitivity,
        "health": health,
        "state": state,
        "started": started,
        "pid": live.get("pid") if believed else None,
        "copy_id": live.get("copy_id") if believed else None,
        "records": int(session.get("records") or 0),
        "rate_hz": session.get("rate_hz"),
        "last_record_age_s": None
        if last_record_at is None
        else round(max(0.0, now - float(last_record_at)), 3),
        "reconnects": int(session.get("reconnects") or 0),
        "partial": int(session.get("partial") or 0),
        "repeats": int(session.get("repeats") or 0),
        "unwritten": int(session.get("unwritten") or 0),
        "clock_offset_s": session.get("clock_offset_s"),
        "journal": journal,
        "error": session.get("error"),
        "fix": session.get("fix"),
        "note": note,
        "verify": record.as_dict() if record else None,
        "standby": standby,
        "attached": list(attached),
        "triggers": triggers,
    }


def all_status(*, state_dir: Path, name: str | None = None) -> list[dict[str, Any]]:
    """Every declared instrument's row, or just ``name``'s (``ConnectorNotFound`` if undeclared)."""
    if name:
        return [instrument_status(load(name, state_dir=state_dir), state_dir=state_dir)]
    return [instrument_status(c, state_dir=state_dir) for c in list_connectors(state_dir=state_dir)]


__all__ = ["ConnectorNotFound", "all_status", "instrument_status"]
