# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The ``log_source`` seam: what was happening around a moment (ADR-292 D1, D3).

A source is an adapter with ``query(window, filters, reader)`` returning rows. The platform asks
each source the reader may see for a bounded window, shows what comes back and keeps none of it:
there is no cache, no index and no copy here. The only copy is an excerpt a person pins to an
entry (``attest.pin``).

One access check applies to every row (:func:`admit`):

- a row that carries labels (its own, or the ones its source declares) goes through the same
  door check as a log record: site scope, classification ceiling, export control;
- a row that cannot be labelled is shown only to the roles the source names, which default to the
  site's operators.

Clocks: a row from another machine names its clock and is marked unaligned until the timeline of
ADR-266 supplies an offset for it. The row's own time is never changed; an offset is shown beside
it as ``at_aligned``.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from axiom.governance import doors as g

log = logging.getLogger("axiom.log.sources")

#: The roles that see a source that names none: the site's operators.
DEFAULT_ROLES: tuple[str, ...] = ("operator",)
#: A window is asked for at most this long, however wide a caller asks.
MAX_WINDOW = timedelta(hours=24)
#: At most this many rows are returned.
LIMIT = 500
_COUNTED = frozenset({g.Reason.CLASSIFICATION, g.Reason.EXPORT_CONTROL})

#: The one check for a row's labels. Not a registered door: it serves no record of any log, it
#: judges a row that came from a source, with the same rule the doors use.
ROW_DOOR = g.Door(id="log.source_row", extension="log", surface="timeline", serves="source_row",
                  transports=("cli",), skill="attest.around", shape="listing", scope_param=None)  # fmt: skip


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.end < self.start:
            raise ValueError("a window ends after it starts")

    def to_dict(self) -> dict[str, str]:
        return {"start": self.start.isoformat(), "end": self.end.isoformat()}


@dataclass(frozen=True)
class Row:
    """One row a source returns. ``clock`` names the machine's clock when it is not this node's."""

    source: str
    at: datetime
    line: str
    actor: str | None = None
    link: str | None = None
    ref: Mapping[str, Any] | None = None
    labels: Mapping[str, Any] | None = None
    clock: str | None = None
    site: str | None = None


@dataclass
class Reader:
    """Who is asking: the log's caller (rights, sites, roles) and the site being read."""

    caller: Any
    site: str | None = None
    state_dir: Any = None

    @property
    def handle(self) -> str | None:
        return getattr(self.caller, "handle", None)


class LogSource(Protocol):
    name: str

    def query(self, window: Window, filters: Mapping[str, Any], reader: Reader) -> Iterable[Row]: ...


def reader_from_ctx(ctx: Any, *, site: str | None = None) -> Reader:
    from axiom.extensions.builtins.attest import doors

    caller = doors.caller_from_ctx(ctx)
    return Reader(caller=caller, site=site, state_dir=getattr(ctx, "state_dir", None))


# -- the registry ---------------------------------------------------------------------------

_sources: dict[str, Any] = {}
_lock = threading.Lock()
_offsets: Callable[[str], timedelta | None] | None = None


def register(source: Any) -> None:
    with _lock:
        _sources[str(source.name)] = source


def unregister(name: str) -> None:
    with _lock:
        _sources.pop(name, None)


def clear() -> None:
    with _lock:
        _sources.clear()


def snapshot() -> dict[str, Any]:
    with _lock:
        return dict(_sources)


def restore(held: Mapping[str, Any]) -> None:
    with _lock:
        _sources.clear()
        _sources.update(held)


def set_clock_offsets(provider: Callable[[str], timedelta | None] | None) -> None:
    """The timeline's offset for a named clock (ADR-266); None until it supplies one."""
    global _offsets
    _offsets = provider


def ensure_loaded() -> None:
    """Register the built-in adapters and every ``log_source`` an installed extension declares.
    A source that fails to load is logged and left out; it never stops the others."""
    import importlib

    from . import adapters

    for builtin in (adapters.PlatformEvents(), adapters.AuditChain()):
        with _lock:
            _sources.setdefault(builtin.name, builtin)
    try:
        from axiom.extensions.discovery import discover_extensions

        declared = [d for ext in discover_extensions() for d in ext.log_sources]
    except Exception:  # noqa: BLE001
        log.warning("log sources: extensions could not be listed", exc_info=True)
        return
    for d in declared:
        with _lock:
            if d.name in _sources:
                continue
        try:
            module, _, attr = d.entry.partition(":")
            made = getattr(importlib.import_module(module), attr)
            adapter = made() if callable(made) and not hasattr(made, "query") else made
            if d.roles:
                adapter.roles = tuple(d.roles)
            adapter.name = getattr(adapter, "name", None) or d.name
            register(adapter)
        except Exception:  # noqa: BLE001
            log.warning("log source %s could not be loaded", d.name, exc_info=True)


# -- the one check -------------------------------------------------------------------------


def _holds_role(reader: Reader, roles: Iterable[str]) -> bool:
    from axiom.extensions.builtins.attest import roles as role_table

    wanted = set(roles)
    handle, state = reader.handle, reader.state_dir
    if not handle or state is None:
        return False
    gate = tuple(getattr(reader.caller, "gate_roles", ()) or ())
    sites = [reader.site] if reader.site else sorted(getattr(reader.caller, "sites", None) or [])
    return any(wanted & set(role_table.roles_for(handle, s, state_dir=state, gate_roles=gate))
               for s in sites)  # fmt: skip


def admit(reader: Reader, source: Any, row: Row) -> tuple[bool, bool]:
    """``(shown, counted)`` for one row. ``counted`` says the reader may know a row was hidden."""
    labels = row.labels or getattr(source, "labels", None)
    if labels:
        decision = g.check(ROW_DOOR, reader.caller, g.Target(site=row.site or reader.site, labels=labels))
        return decision.allowed, decision.reason in _COUNTED
    return _holds_role(reader, getattr(source, "roles", None) or DEFAULT_ROLES), False


def source_visible(reader: Reader, source: Any) -> bool:
    """A source is listed to the reader when its unlabelled rows or its labelled rows could be
    theirs; one they hold no role for, and that declares no labels, is not mentioned at all."""
    if getattr(source, "labels", None):
        return True
    return _holds_role(reader, getattr(source, "roles", None) or DEFAULT_ROLES)


# -- asking ---------------------------------------------------------------------------------


def _aware(when: datetime) -> datetime:
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _shown(row: Row, clock: str | None = None) -> dict[str, Any]:
    at = _aware(row.at)
    clock = row.clock or clock
    out: dict[str, Any] = {"source": row.source, "at": at.isoformat(), "line": row.line,
                           "actor": row.actor, "link": row.link,
                           "ref": dict(row.ref) if row.ref else None,
                           "labels": dict(row.labels) if row.labels else None,
                           "clock": clock, "aligned": True}  # fmt: skip
    if clock:
        offset = _offsets(clock) if _offsets else None
        out["aligned"] = offset is not None
        if offset is not None:
            out["at_aligned"] = (at + offset).isoformat()
    return out


def around(reader: Reader, window: Window, *, filters: Mapping[str, Any] | None = None,
           limit: int = 200, only: Iterable[str] | None = None) -> dict[str, Any]:  # fmt: skip
    """Rows from every source the reader may see for ``window``, oldest first, at most ``limit``.
    Nothing is stored. A source that fails is ``unavailable``; the others still answer."""
    if window.end - window.start > MAX_WINDOW:
        raise ValueError(f"a window is at most {MAX_WINDOW}")
    limit = max(1, min(int(limit), LIMIT))
    wanted = set(only) if only else None
    rows: list[dict[str, Any]] = []
    status: list[dict[str, Any]] = []
    hidden = 0
    for name, source in sorted(snapshot().items()):
        if (wanted is not None and name not in wanted) or not source_visible(reader, source):
            continue
        shown = hid = 0
        try:
            got = list(source.query(window, dict(filters or {}), reader))
        except Exception:  # noqa: BLE001 - one source down never hides the rest
            log.warning("log source %s is unavailable", name, exc_info=True)
            status.append({"name": name, "status": "unavailable", "shown": 0, "hidden": 0})
            continue
        for r in got:
            if not (window.start <= _aware(r.at) <= window.end):
                continue
            ok, counted = admit(reader, source, r)
            if ok:
                rows.append(_shown(r, getattr(source, "clock", None)))
                shown += 1
            elif counted:
                hid += 1
        hidden += hid
        status.append({"name": name, "status": "ok", "shown": shown, "hidden": hid})
    rows.sort(key=lambda r: r["at"])
    return {"window": window.to_dict(), "rows": rows[:limit], "truncated": len(rows) > limit,
            "hidden": hidden, "sources": status, "stored": False}  # fmt: skip


__all__ = ["DEFAULT_ROLES", "LIMIT", "Reader", "Row", "Window", "admit", "around", "clear",
           "ensure_loaded", "reader_from_ctx", "register", "restore", "set_clock_offsets",
           "snapshot", "source_visible", "unregister"]
