# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``axiom.node_events``: what happens TO a node, as timeline events (ADR-20261204-1902 D8).

Axiom's own family, and the standing proof that timeline events are generic: the same record,
contract and registry a consumer's operating modes use, fed by ledgers Axiom already keeps. No
store is invented and nothing is shown that a ledger does not record.

**The source** (D2) is a derived source, not a gold view. A view would need a database migration,
and these ledgers are files on the node (plus the release decision ledger, which is a database table
with a file twin), so the reader here answers the gold-view contract directly
(:data:`COLUMNS` meets :data:`.timeline_events.CONTRACT`) and :func:`builtin_reader` hands it to
the events verb. A site that later publishes a view for the same family changes the family's
``source``, not this module.

**What is read, and what each record becomes** (role mapping: ``axiom_event_families.toml``):

=============================================  =============================  ==========
record                                         kind                           role
=============================================  =============================  ==========
``<update root>/update-log.jsonl`` updated     ``update_applied``             transition
  rolled_back, rolled_back_at_cutover          ``update_rolled_back``         fault
  rejected_before_switch, install_failed,
  insufficient_space, python_too_old           ``update_not_applied``         notable
  unchanged                                    (ordinary: left out)
  any other status                             ``update_<status>``            notable
``<state>/switches/slot/*.json`` switched      ``slot_switched``              transition
  rolled_back                                  ``slot_rolled_back``           fault
  refused                                      ``slot_refused``               notable
``<state>/availability/boots.jsonl`` boot      ``restart_planned`` (explained transition
  after a clean stop                           ``node_boot`` (not)            notable
  after an unclean stop                        ``restart_after_unclean_stop`` fault
  clean_stop                                   ``service_stopped_planned``    transition
                                               ``service_stopped``            notable
``<state>/node/windows.json``                  ``maintenance_window``         notable
release decision ledger, decision ``revert``   ``main_reverted``              fault
=============================================  =============================  ==========

**A restart a deploy caused is not a fault.** A boot or a clean stop is *planned* when a deploy
(an update applied or rolled back, a slot switched or rolled back) was recorded from
:data:`BEFORE_DEPLOY` before it to :data:`AFTER_DEPLOY` after it, or when a maintenance window was
open at that moment; a deploy is named first. Only a boot after a clean stop can be planned: a boot
the ledger says followed no clean stop stays a fault even inside a window, because that evidence is
not explained away by a window that happened to be open (the window is noted in ``during``).

**Precedence** (D2, no overlap within one scope, as the one-band-at-a-time rule of the first
consumer). Rows are placed in order of role (fault, transition, notable), then earlier start, then
id. A point event keeps its instant, and when two share one stamp the lower is moved on by
:data:`CUT` (its recorded stamp kept in ``recorded_at``). A span (a window) yields to everything
already placed: it is cut around it, so a restart inside a window is a rule on the window's band
and the window continues after it; a window that overlaps an earlier one shows only the rest.
Pieces of one window share ``window_id`` and carry ``#n`` ids.

**Not events**, because no ledger records them as one: "the node was serving normally" (no uptime
interval is kept: the boot ledger's ``start`` lines carry no time), a service restart by name
(the same reason), a CI run that went green, a scheduled job that ran, and node vitals (history
is in memory only). A CI run that was red is an event only when RIVET reverted it.

**Scope.** Every event is scoped to this node's site (``AXIOM_SITE``); a node that does not know
its site, or a read for another site, answers nothing.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

log = logging.getLogger("axi.charts.node_events")

FAMILY_ID = "axiom.node_events"
SOURCE = "axiom.node_events"
#: Where the update root is found; the same variable the node status reads.
UPDATE_ROOT_ENV = "AXIOM_UPDATE_ROOT"

#: A planned restart: from this long before a deploy was recorded (the service may stop just before
#: its record lands) to this long after (the service restarts onto the new release).
BEFORE_DEPLOY = timedelta(minutes=2)
AFTER_DEPLOY = timedelta(minutes=15)
#: The room a point event takes on the band, and how far a lower one is moved when stamps tie.
CUT = timedelta(milliseconds=1)

#: The view's columns, as a gold view would publish them (checked against the contract).
COLUMNS: dict[str, str] = {
    "event_id": "text", "site": "text", "start_at": "timestamp with time zone",
    "end_at": "timestamp with time zone", "open": "boolean", "kind": "text", "feed": "text",
    "channels": "jsonb", "group_id": "text", "label": "text", "confidence": "double precision",
    "basis": "text", "attributes": "jsonb",
}

KINDS = (
    "update_applied", "update_rolled_back", "update_not_applied", "slot_switched", "slot_rolled_back",
    "slot_refused", "restart_planned", "restart_after_unclean_stop", "node_boot", "service_stopped_planned",
    "service_stopped", "maintenance_window", "main_reverted",
)

_UPDATE_KIND = {
    "updated": "update_applied", "rolled_back": "update_rolled_back", "rolled_back_at_cutover": "update_rolled_back",
    "rejected_before_switch": "update_not_applied", "install_failed": "update_not_applied",
    "insufficient_space": "update_not_applied", "python_too_old": "update_not_applied",
}
_ORDINARY_UPDATE = ("unchanged",)
_SLOT_KIND = {"switched": "slot_switched", "rolled_back": "slot_rolled_back", "refused": "slot_refused"}
#: Kinds that changed what the node runs: a restart close to one is theirs.
_DEPLOY_KINDS = ("update_applied", "update_rolled_back", "slot_switched", "slot_rolled_back")
_RANK = {"fault": 0, "transition": 1, "notable": 2, "steady": 3, "off": 4}
_INF = datetime.max.replace(tzinfo=UTC)


# ---------------------------------------------------------------------------
# Reading the ledgers.
# ---------------------------------------------------------------------------


def _aware(value: Any, where: str) -> datetime | None:
    """A recorded stamp as an instant in UTC, or None (logged) if it has no offset or is unreadable."""
    try:
        t = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    except ValueError:
        log.warning("%s: unreadable time %r, left out", where, value)
        return None
    if t.tzinfo is None:
        log.warning("%s: time %r has no offset, left out rather than guessed", where, value)
        return None
    return t.astimezone(UTC)


def _lines(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue  # a torn last line is not a record
        if isinstance(row, dict):
            out.append(row)
    return out


def _row(site: str, event_id: str, kind: str, start: datetime, end: datetime | None = None, *, open_: bool = False,
         label: str | None = None, basis: str | None = None, **attributes: Any) -> dict[str, Any]:
    return {"event_id": event_id, "site": site, "start_at": start, "end_at": end, "open": open_, "kind": kind,
            "feed": None, "channels": None, "group_id": None, "label": label, "confidence": None,
            "basis": basis, "attributes": attributes}


def _update_rows(site: str, root: Path) -> list[dict[str, Any]]:
    out = []
    for entry in _lines(root / "update-log.jsonl"):
        status = str(entry.get("status") or "")
        if not status or status in _ORDINARY_UPDATE:
            continue
        when = _aware(entry.get("at"), "update-log.jsonl")
        if when is None:
            continue
        kind = _UPDATE_KIND.get(status, f"update_{status}")
        frm, to = entry.get("from_version"), entry.get("to_version")
        words = {"update_applied": f"Updated {frm} to {to}", "update_rolled_back": f"Update to {to} rolled back"}
        out.append(_row(site, f"update:{when.isoformat()}:{to}", kind, when, label=words.get(kind),
                        basis=f"update log: {status}" + (f", {entry['detail']}" if entry.get("detail") else ""),
                        status=status, from_version=frm, to_version=to, detail=entry.get("detail") or ""))
    return out


def _switch_rows(site: str, state_dir: Path) -> list[dict[str, Any]]:
    from axiom.infra.switchplan.ledger import FileLedger

    out = []
    for rec in FileLedger(state_dir / "switches" / "slot").records():
        if rec.kind != "slot":
            continue
        outcome = str((rec.state or {}).get("outcome") or "")
        if not outcome:
            continue  # in flight: nothing has happened yet that the ledger can state
        stamp = next((e.get("at") for e in reversed(rec.events or []) if e.get("step") == f"outcome:{outcome}"),
                     None) or rec.updated_at
        when = _aware(stamp, f"switch record {rec.id}")
        if when is None:
            continue
        kind = _SLOT_KIND.get(outcome, f"slot_{outcome}")
        out.append(_row(site, f"switch:{rec.id}", kind, when, basis=f"switch record: {outcome}",
                        label=f"{rec.subject}: {rec.state.get('from', '')} to {rec.state.get('to', '')}".strip(": "),
                        record=rec.id, role=rec.subject, outcome=outcome, from_slot=rec.state.get("from"),
                        to_slot=rec.state.get("to"), smoke=rec.state.get("smoke")))
    return out


def _boot_entries(site: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """``(boots, clean stops)`` as raw rows: their kind is decided once the deploys and windows are known."""
    from axiom.infra import boot_evidence

    boots, stops = [], []
    for entry in _lines(boot_evidence.ledger_path()):
        if entry.get("event") == "boot" and entry.get("at"):
            when = _aware(entry["at"], "boot ledger")
            if when is not None:
                boots.append({"at": when, "clean": entry.get("clean_shutdown")})
        elif entry.get("event") == "clean_stop" and entry.get("at"):
            when = _aware(entry["at"], "boot ledger")
            if when is not None:
                stops.append({"at": when})
    return boots, stops


def _windows(state_dir: Path) -> list[dict[str, Any]]:
    from axiom.extensions.builtins.node import windows

    now = datetime.now(UTC).timestamp()
    out = []
    for w in windows.load(state_dir):
        if not w.opened:
            continue
        opened = datetime.fromtimestamp(w.opened, UTC)
        closed = datetime.fromtimestamp(w.closed, UTC) if w.closed else None
        if closed is not None and closed < opened:
            continue
        out.append({"w": w, "opened": opened, "closed": closed,
                    "state": "closed" if closed else ("overdue" if now > w.expected_end else "open")})
    return out


def _window_rows(site: str, wins: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for item in wins:
        w = item["w"]
        expected = datetime.fromtimestamp(w.expected_end, UTC).isoformat()
        basis = (f"node window record: opened by {w.owner}, expected end {expected}"
                 + ("" if item["closed"] else "; no close recorded, so it is still running"))
        out.append(_row(site, f"window:{w.window_id}", "maintenance_window", item["opened"], item["closed"],
                        open_=item["closed"] is None, label=f"Maintenance window: {w.note}" if w.note else None,
                        basis=basis, window_id=w.window_id, owner=w.owner, scope=list(w.scope), note=w.note,
                        state=item["state"], outcome=w.outcome, expected_end_at=expected, extended=len(w.history)))
    return out


def _decision_ledger(state_dir: Path) -> Any:
    """The release decision ledger: the node's database when it has one, else the file twin."""
    from axiom.extensions.builtins.release.lander.decision_db import DbDecisionLedger
    from axiom.extensions.builtins.release.lander.decisions import JsonlDecisionLedger

    class _Preferred:
        def records(self) -> list[Any]:
            try:
                return DbDecisionLedger().records()
            except Exception:  # noqa: BLE001 - no database here: the file store is the ledger
                return JsonlDecisionLedger(state_dir).records()

    return _Preferred()


def _revert_rows(site: str, state_dir: Path) -> list[dict[str, Any]]:
    try:
        records = _decision_ledger(state_dir).records()
    except Exception as exc:  # noqa: BLE001 - an unreadable ledger claims nothing
        log.warning("decision ledger not read: %s", exc)
        return []
    out = []
    for rec in records:
        if rec.decision != "revert":
            continue
        when = _aware(rec.decided_at, f"decision {rec.id}")
        if when is None:
            continue
        out.append(_row(site, f"revert:{rec.id}", "main_reverted", when, basis=rec.reason or "decision ledger: revert",
                        repo=rec.repo, pr=rec.pr, head_sha=rec.head_sha, author=rec.author, source_run=rec.source_run,
                        reason_code=rec.reason_code))
    return out


# ---------------------------------------------------------------------------
# Causes: a restart a deploy or a window explains is planned.
# ---------------------------------------------------------------------------


def _cause(t: datetime, deploys: Sequence[Mapping[str, Any]], wins: Sequence[Mapping[str, Any]]) -> tuple[str, str] | None:
    """``(cause, id)`` of what explains a restart at ``t``: a deploy first, else an open window."""
    for d in sorted(deploys, key=lambda r: r["start_at"]):
        if d["start_at"] - BEFORE_DEPLOY <= t <= d["start_at"] + AFTER_DEPLOY:
            return "deploy", d["event_id"]
    for item in wins:
        if item["opened"] <= t and (item["closed"] is None or t < item["closed"]):
            return "maintenance_window", f"window:{item['w'].window_id}"
    return None


def _restart_rows(site: str, deploys: Sequence[Mapping[str, Any]], wins: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    boots, stops = _boot_entries(site)
    out = []
    for stop in stops:
        cause = _cause(stop["at"], deploys, wins)
        stamp = stop["at"].isoformat()
        if cause:
            out.append(_row(site, f"stop:{stamp}", "service_stopped_planned", stop["at"],
                            basis=f"boot ledger: clean stop; explained by a {cause[0].replace('_', ' ')}",
                            cause=cause[0], cause_id=cause[1]))
        else:
            out.append(_row(site, f"stop:{stamp}", "service_stopped", stop["at"],
                            basis="boot ledger: clean stop; no deploy or window recorded near it"))
    for boot in boots:
        cause = _cause(boot["at"], deploys, wins)
        stamp = boot["at"].isoformat()
        if boot["clean"] is False:
            extra = {"during": cause[0]} if cause else {}
            out.append(_row(site, f"boot:{stamp}", "restart_after_unclean_stop", boot["at"],
                            basis="boot ledger: no clean stop was recorded before this boot", **extra))
        elif boot["clean"] is True and cause:
            out.append(_row(site, f"boot:{stamp}", "restart_planned", boot["at"],
                            basis=f"boot ledger: a clean stop came before it; explained by a "
                                  f"{cause[0].replace('_', ' ')}", cause=cause[0], cause_id=cause[1]))
        else:
            why = ("a clean stop came before it, and no deploy or window is recorded near it" if boot["clean"]
                   else "the first boot this ledger saw: nothing earlier to judge it by")
            out.append(_row(site, f"boot:{stamp}", "node_boot", boot["at"], basis=f"boot ledger: {why}"))
    return out


# ---------------------------------------------------------------------------
# Precedence: no overlap within one scope.
# ---------------------------------------------------------------------------


def _is_instant(r: Mapping[str, Any]) -> bool:
    return r["end_at"] is None and not r["open"]


def resolve(rows: Iterable[Mapping[str, Any]], roles: Mapping[str, str]) -> list[dict[str, Any]]:
    """Rows with no overlap within one scope, by the precedence in the module docstring."""
    def order(r: Mapping[str, Any]) -> tuple:
        return (_RANK.get(roles.get(r["kind"], "notable"), 2), r["start_at"], r["event_id"])

    rows = [dict(r, attributes=dict(r["attributes"])) for r in rows]
    taken: list[tuple[datetime, datetime]] = []
    out: list[dict[str, Any]] = []
    for r in sorted((r for r in rows if _is_instant(r)), key=order):
        t = r["start_at"]
        while any(s <= t < e for s, e in taken):
            t += CUT
        if t != r["start_at"]:
            r["attributes"]["recorded_at"] = r["start_at"].isoformat()
            r["start_at"] = t
        taken.append((t, t + CUT))
        out.append(r)
    for r in sorted((r for r in rows if not _is_instant(r)), key=order):
        whole = (r["start_at"], _INF if r["open"] else r["end_at"])
        pieces = [whole]
        for bs, be in sorted(taken):
            cut: list[tuple[datetime, datetime]] = []
            for ps, pe in pieces:
                if be <= ps or bs >= pe:
                    cut.append((ps, pe))
                    continue
                if ps < bs:
                    cut.append((ps, bs))
                if be < pe:
                    cut.append((be, pe))
            pieces = cut
        pieces = [(s, e) for s, e in pieces if s < e]
        taken.extend(pieces)
        for n, (s, e) in enumerate(pieces, 1):
            piece = dict(r, attributes=dict(r["attributes"]), start_at=s)
            piece["end_at"] = None if (r["open"] and e == _INF) else e
            piece["open"] = bool(r["open"] and e == _INF)
            if (s, e) != whole:
                piece["event_id"] = f"{r['event_id']}#{n}"
            out.append(piece)
    return sorted(out, key=lambda r: (r["start_at"], r["event_id"]))


def _touches(r: Mapping[str, Any], start: datetime, end: datetime) -> bool:
    if _is_instant(r):
        return start <= r["start_at"] < end
    return r["start_at"] < end and (r["open"] or r["end_at"] > start)


# ---------------------------------------------------------------------------
# The reader.
# ---------------------------------------------------------------------------


def read_node_events(site: str, start: datetime, end: datetime, principal: Any = "") -> list[dict[str, Any]]:
    """This node's events touching ``[start, end)`` for ``site``, in the contract's columns.

    Answers nothing for a site other than this node's own, and nothing when the node does not know
    its site: an event is never shown against a place it did not happen at.
    """
    from axiom.infra.paths import get_user_state_dir

    node_site = (os.environ.get("AXIOM_SITE") or "").strip()
    if not node_site or str(site) != node_site:
        return []
    state_dir = Path(get_user_state_dir())
    root = os.environ.get(UPDATE_ROOT_ENV)
    deploys = (_update_rows(node_site, Path(root)) if root else []) + _switch_rows(node_site, state_dir)
    wins = _windows(state_dir)
    rows = [*deploys, *_window_rows(node_site, wins), *_restart_rows(node_site, [d for d in deploys if d["kind"]
                                                                                  in _DEPLOY_KINDS], wins),
            *_revert_rows(node_site, state_dir)]
    from .event_families import core_families

    family = next(f for f in core_families() if f.id == FAMILY_ID)
    return [r for r in resolve(rows, family.roles) if _touches(r, start, end)]


Reader = Callable[[str, datetime, datetime, str], Iterable[Mapping[str, Any]]]

#: The sources Axiom answers itself, by the family's ``source``.
BUILTIN: dict[str, Reader] = {SOURCE: read_node_events}


def builtin_reader(source: str) -> Reader | None:
    return BUILTIN.get(str(source))


__all__ = ["AFTER_DEPLOY", "BEFORE_DEPLOY", "BUILTIN", "COLUMNS", "CUT", "FAMILY_ID", "KINDS", "SOURCE",
           "builtin_reader", "read_node_events", "resolve"]
