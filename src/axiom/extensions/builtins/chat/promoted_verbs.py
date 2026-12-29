# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A site's promoted kit verbs, as chat tools and "/" commands: the one place they are built.

A verb a site promoted (``kit-promote``, approved with ``kit-approve``) is a deterministic question
over a gold object. Chat offers each one the reader may run as a tool of its own name, on every
node: a bound install (``bound_tools``), a node answering its own reads (``tools.get_all_tools``),
and the command catalog (``command_catalog``) all read :func:`promoted_verb_tools`. There is no
second copy.

Which verbs a reader sees is decided where it always was, by the ``data.kit_verbs`` skill: a
credential bound to a site lists that site's verbs only, an operator's (no site) lists every
site's, and a bound install asks its node, which applies the same hold to the binding's key
(``kit_promotion._held`` and ``_forwarded``). Running one goes through ``data.kit_verb`` the same
way. Nothing here names a site to read or opens a database.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger(__name__)

#: Where a promoted-verb tool came from on a node that is not bound (``ToolDef.source``).
TOOL_SOURCE_KIT_VERB = "kit-verb"

#: How long one reader's list is kept: a verb approved now is offered within this.
CACHE_SECONDS = 30.0

_JSON_TYPES = {"int": "integer", "integer": "integer", "float": "number", "number": "number",
               "bool": "boolean", "boolean": "boolean"}
_FORMATS = {"date": "date", "datetime": "date-time", "date-time": "date-time", "timestamp": "date-time"}


@dataclass(frozen=True)
class PromotedVerb:
    """One promoted verb the reader may run, and the tool name chat offers it under."""

    tool: str
    verb: str
    site: str
    description: str
    params: dict[str, Any] = field(default_factory=dict)
    menu: dict[str, Any] = field(default_factory=dict)

    @property
    def target(self) -> str:
        return f"{self.site}/{self.verb}"

    def schema(self) -> dict[str, Any]:
        return params_schema(self.params)

    def tool_def(self, source: str):
        from axiom.infra.orchestrator.actions import ActionCategory

        from .tools import ToolDef

        about = self.description.strip() or f"The promoted verb {self.verb}."
        return ToolDef(
            name=self.tool,
            description=f"{about} A promoted kit verb of {self.site}; it runs on the node and returns rows.",
            category=ActionCategory.READ,
            parameters=self.schema(),
            source=source,
        )


def params_schema(declared: Any) -> dict[str, Any]:
    """A verb's declared ``[params]`` as a JSON schema object: type, date formats, description."""
    properties: dict[str, Any] = {}
    for pname, pspec in (declared or {}).items() if isinstance(declared, dict) else ():
        pspec = pspec if isinstance(pspec, dict) else {}
        kind = str(pspec.get("type") or "").lower()
        prop: dict[str, Any] = {"type": _JSON_TYPES.get(kind, "string")}
        if kind in _FORMATS:
            prop["format"] = _FORMATS[kind]
        if pspec.get("default") is not None:
            prop["default"] = pspec["default"]
        about = str(pspec.get("description") or "").strip()
        if pspec.get("default") is not None:
            about = f"{about} Default {pspec['default']}.".strip()
        if about:
            prop["description"] = about
        properties[str(pname)] = prop
    return {"type": "object", "properties": properties}


def tool_name_for_verb(verb: str) -> str:
    """A promoted verb's tool name: its own name, made safe for a function-calling API."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", str(verb))[:64]


# ---- listing --------------------------------------------------------------------------------

_CACHE: dict[tuple[Any, ...], tuple[float, tuple[list[PromotedVerb], str]]] = {}
_LOCK = threading.Lock()


def reset_cache() -> None:
    """Forget every reader's list (a test, or a promotion an operator wants offered now)."""
    with _LOCK:
        _CACHE.clear()


_DATA_REGISTRY = None


def _registry():
    """The data-kit skills, in a registry of their own, bound once per process."""
    global _DATA_REGISTRY
    if _DATA_REGISTRY is None:
        from axiom.extensions.builtins.data_platform.skills import bind
        from axiom.infra.skills import SkillRegistry

        registry = SkillRegistry()
        bind(registry)
        _DATA_REGISTRY = registry
    return _DATA_REGISTRY


def _ask(capability: str, params: dict[str, Any]) -> dict[str, Any]:
    """Run a data-kit skill through chat's own skill path (``tools._execute_skill_tool``): the
    person the turn acts for, the chaining wrapper, the same result shape as any chat tool."""
    from axiom.infra.capability_projection import capability_to_surface_name

    from .tools import _execute_skill_tool

    return _execute_skill_tool(capability_to_surface_name(capability), params, registry=_registry())


def _listed_rows() -> tuple[list[dict[str, Any]], str]:
    """``(rows, error)`` from ``data.kit_verbs`` for this request's credential."""
    result = _ask("data.kit_verbs", {})
    if not result.get("ok"):
        errors = result.get("errors") or ([result["error"]] if result.get("error") else [])
        return [], "; ".join(map(str, errors)) or "the kit verbs could not be listed"
    value = result.get("value")
    rows = value.get("verbs") if isinstance(value, dict) else None
    return [r for r in rows or [] if isinstance(r, dict) and r.get("name")], ""


def _reader_key() -> tuple[Any, ...]:
    from axiom.infra import site_authority

    try:
        from axiom.extensions.builtins.data_platform.read_target import resolve_read_target

        target = resolve_read_target()
        where = (target.where, target.site, target.face_url)
    except Exception:  # noqa: BLE001 - an unreadable binding is no binding
        where = ("", "", "")
    return (site_authority.caller_site(), site_authority.caller_reads_every_site(), where)


def promoted_verbs() -> tuple[list[PromotedVerb], str]:
    """``(verbs, error)``: the promoted verbs this request's reader may run. Never raises.

    A verb's tool name is its own; when two sites the reader sees promote the same name (an
    operator sees every site), each is offered as ``<site>__<verb>`` so neither shadows the other.
    """
    key = _reader_key()
    now = time.monotonic()
    with _LOCK:
        hit = _CACHE.get(key)
        if hit is not None and now - hit[0] < CACHE_SECONDS:
            return list(hit[1][0]), hit[1][1]
    try:
        rows, error = _listed_rows()
    except Exception as exc:  # noqa: BLE001 - a tool list never fails a turn
        log.debug("chat: promoted verbs unavailable: %s", exc)
        rows, error = [], f"the kit verbs could not be listed: {exc}"
    names: dict[str, int] = {}
    for row in rows:
        names[str(row["name"])] = names.get(str(row["name"]), 0) + 1
    verbs = []
    for row in rows:
        verb, site = str(row["name"]), str(row.get("site") or "")
        shared = names[verb] > 1
        verbs.append(PromotedVerb(
            tool=tool_name_for_verb(f"{site}__{verb}" if shared else verb),
            verb=verb,
            site=site,
            description=str(row.get("description") or ""),
            params=dict(row.get("params") or {}),
            menu=dict(row.get("menu") or {}) if isinstance(row.get("menu"), dict) else {},
        ))
    with _LOCK:
        _CACHE[key] = (now, (verbs, error))
    return list(verbs), error


def promoted_verb_tools(source: str) -> dict[str, tuple[Any, PromotedVerb]]:
    """``{tool name: (ToolDef, PromotedVerb)}`` for the reader's promoted verbs.

    The one function the bound chat, the unbound chat and the command catalog read.
    """
    verbs, _error = promoted_verbs()
    return {v.tool: (v.tool_def(source), v) for v in verbs}


def listing_error() -> str:
    """Why the reader's verbs could not be listed, or empty (for the log and ``/tools``)."""
    return promoted_verbs()[1]


# ---- running --------------------------------------------------------------------------------


def run(verb: PromotedVerb, params: dict[str, Any] | None) -> dict[str, Any]:
    """Run one promoted verb with its declared parameters, held to the reader's credential."""
    result = _ask("data.kit_verb", {"name": verb.verb, "site": verb.site, "params": dict(params or {})})
    if "error" in result and "ok" not in result:
        return {"ok": False, "value": None, "errors": [f"{verb.target}: {result['error']}"], "actions_taken": []}
    return {"ok": bool(result.get("ok")), "value": result.get("value"), "errors": list(result.get("errors") or []),
            "actions_taken": [*(result.get("actions_taken") or []), f"ran {verb.target}"]}


def execute(name: str, params: dict[str, Any] | None, source: str = TOOL_SOURCE_KIT_VERB) -> dict[str, Any] | None:
    """Run the promoted verb offered as ``name``, or None when no such tool is offered."""
    found = promoted_verb_tools(source).get(name)
    if found is None:
        return None
    return run(found[1], params)


__all__ = [
    "CACHE_SECONDS",
    "TOOL_SOURCE_KIT_VERB",
    "PromotedVerb",
    "execute",
    "listing_error",
    "params_schema",
    "promoted_verb_tools",
    "promoted_verbs",
    "reset_cache",
    "run",
    "tool_name_for_verb",
]
