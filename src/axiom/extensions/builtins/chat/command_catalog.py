# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The chat command catalog: what a reader may run from the "/" menu, prefilled, and running it.

spec-chat-command-catalog-and-predicted-cards.md, "Command catalog", "Parameter prefill" and Phase 3
dispatch. ``GET /api/v1/chat/commands`` (``api.register_routes``) serves :func:`build_catalog`; a
web message ``/name args`` is run by :func:`dispatch`, deterministically, with no model choosing
the tool.

The list is generated, never hand-written, from two sources:

* every skill in the chat's full registry (``tools._skill_registry``) that declares the
  ``agent_tool`` or ``mcp`` surface and is a read, whose ``allowed_principals`` admit the reader
  (ADR-114; an undeclared skill gets the projector's owner-scoped default, ``@*:local``);
* the reader's promoted kit verbs, from ``promoted_verbs.promoted_verb_tools``, the same function
  that puts them in the chat's tool table, held to the reader's credential by ``data.kit_verbs``.

A short name is the platform's when it has one: a contributed command (a kit verb, an extension's
skill) that collides with a platform command or skill is listed only namespaced, and a name two
contributors share runs nothing and names the choices (``axiom.infra.command_menu.listed_names``,
the rule ``axi ext lint`` and ``kit-check`` warn by). :func:`check_command_names` is the node check
that lists every collision here.

Each entry is then put to GUARD by :func:`axiom.infra.authority.evaluate_tool_call` (the same rule
set, no receipt) and listed only on a permit. A refused entry is omitted, never shown disabled.
Running one goes through the full decision (``tool_gateway.dispatch_tool`` and its authority hook,
which writes the receipt): listing is a hint, not a grant.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

from axiom.infra.command_menu import (
    MENU_SURFACES,
    NAMESPACE_SEP,
    TIER_CONTRIBUTED,
    TIER_PLATFORM,
    TIER_RESERVED,
    namespace_of,
    namespaced,
)

log = logging.getLogger(__name__)

#: The surfaces a skill must declare one of to be listed.
CATALOG_SURFACES = MENU_SURFACES
#: A command message: ``/name`` then its arguments. ``/etc/hosts ...`` is not one (a second slash).
_COMMAND = re.compile(r"^/([A-Za-z][\w.:-]*)(?:\s+(.*))?$", re.DOTALL)
_DATE_NAMES = frozenset({"day", "date"})
_START_NAMES = frozenset({"start", "since"})
_END_NAMES = frozenset({"end", "until"})
_WINDOW_NAMES = frozenset({"window", "duration"})
_TYPES = {"integer": int, "number": float}


def _now() -> datetime:
    """The node clock (a test pins it)."""
    return datetime.now(UTC)


@dataclass
class Command:
    """One catalog entry and how it runs."""

    name: str
    title: str
    group: str
    kind: str
    target: str
    tool: str
    risk: str
    schema: dict[str, Any]
    examples: list[dict[str, Any]]
    run: Callable[[dict[str, Any]], dict[str, Any]] = field(repr=False)
    #: Who the command belongs to (``command_menu.TIER_*``) and its owner id (a skill's capability,
    #: ``<site>:<verb>``, ``chat.<name>``), which decide the name it is listed under.
    tier: int = TIER_CONTRIBUTED
    owner: str = ""
    #: The short name it wanted; ``name`` is what it is listed under (the alias when this viewer
    #: was granted it, else the canonical name).
    short: str = ""
    #: ``/<namespace>:<name>`` (a platform command's own short name): always runs, and is what a
    #: result records.
    canonical: str = ""

    @property
    def namespace(self) -> str:
        return namespace_of(self.owner or self.name.lstrip("/"))

    @property
    def param_names(self) -> list[str]:
        return list((self.schema.get("properties") or {}).keys())

    def template(self) -> str:
        return " ".join([self.name, *(f"{{{{{p}}}}}" for p in self.param_names)])


# ---- context and prefill --------------------------------------------------------------------


def site_zone() -> tuple[str, str]:
    """``(IANA zone, where it came from)``: ``AXIOM_SITE_TZ``, the ``site.timezone`` setting, else UTC."""
    from axiom.extensions.builtins.data_platform.site_names import SITE_TZ_ENV, site_timezone

    zone = site_timezone()
    if os.environ.get(SITE_TZ_ENV, "").strip() == zone:
        return zone, SITE_TZ_ENV
    return zone, ("site.timezone" if zone != "UTC" else "default")


def request_context(view: dict[str, Any] | None = None) -> dict[str, Any]:
    """What prefill reads: the node clock in the site's zone and the screen (never trusted for authz)."""
    zone, source = site_zone()
    now = _now().astimezone(ZoneInfo(zone))
    view = view if isinstance(view, dict) else {}
    day = str(view.get("day") or "") or now.date().isoformat()
    return {
        "now": now.isoformat(timespec="seconds"),
        "timezone": zone,
        "timezone_source": source,
        "day": day,
        "day_source": "view" if view.get("day") else "now",
        "_now": now,
        "_view": view,
    }


def prefill(schema: dict[str, Any], context: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    """``(defaults, default_sources)`` for a parameter schema: deterministic, names and days only.

    The spec's resolver table, Phase 1 rows (the screen, the site's today, the schema default);
    last-used values and conversation entities arrive with ``gold.reader_recent_params`` (SC-2.3).
    """
    now: datetime = context["_now"]
    view: dict[str, Any] = context.get("_view") or {}
    window = view.get("window") if isinstance(view.get("window"), dict) else {}
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    defaults: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for name, prop in (schema.get("properties") or {}).items():
        prop = prop if isinstance(prop, dict) else {}
        fmt = str(prop.get("format") or "")
        lowered = name.lower()
        value: Any = None
        source = ""
        if fmt == "date" or (lowered in _DATE_NAMES and fmt != "date-time"):
            value, source = context["day"], context["day_source"]
        elif fmt == "date-time" or lowered in _START_NAMES | _END_NAMES:
            if lowered in _END_NAMES:
                value, source = (window.get("end"), "view") if window.get("end") else (
                    now.isoformat(timespec="seconds"), "now")
            elif lowered in _START_NAMES:
                value, source = (window.get("start"), "view") if window.get("start") else (
                    start_of_day.isoformat(timespec="seconds"), "now")
            else:
                value, source = now.isoformat(timespec="seconds"), "now"
        elif lowered in _WINDOW_NAMES:
            value, source = (view.get("window_label"), "view") if view.get("window_label") else (
                prop.get("default") or "1h", "schema")
        elif lowered == "site" and view.get("site"):
            value, source = view["site"], "view"
        elif prop.get("default") is not None:
            value, source = prop["default"], "schema"
        if value not in (None, ""):
            defaults[name] = value
            sources[name] = source
    return defaults, sources


# ---- the entries ----------------------------------------------------------------------------


def _admitted(principal: str, patterns: tuple[str, ...] | None) -> bool:
    from axiom.extensions.builtins.mcp.identity_gate import DEFAULT_PATTERNS, principal_admitted

    return bool(principal) and principal_admitted(principal, tuple(patterns or DEFAULT_PATTERNS))


def _skill_schema(spec: Any) -> dict[str, Any]:
    from axiom.infra.capability_projection import inputs_to_json_schema

    declared = spec.input_schema() if callable(spec.input_schema) else spec.input_schema
    return dict(declared) if isinstance(declared, dict) else inputs_to_json_schema(spec.inputs or {})


def _skill_candidates(principal: str | None) -> list[tuple[str, Command]]:
    """``(short name, entry)`` for each listed read skill (every one when ``principal`` is None).
    Raises when the registry cannot load."""
    from axiom.infra.capability_projection import capability_to_surface_name
    from axiom.infra.command_menu import is_platform_code, listed_in_menu, presentation

    from .tools import _execute_skill_tool, _skill_registry

    registry = _skill_registry()
    found: list[tuple[str, Command]] = []
    for capability, spec in sorted(registry.specs().items()):
        if not listed_in_menu(spec):
            continue
        if principal is not None and not _admitted(principal, spec.allowed_principals):
            continue
        namespace, _, short = capability.partition(".")
        tool = capability_to_surface_name(capability)
        title, group, examples = presentation(
            getattr(spec, "menu", None), description=spec.description or capability,
            default_group=namespace.replace("_", " ").capitalize())
        found.append((short or capability, Command(
            name=capability, title=title, group=group, kind="skill", target=capability, tool=tool,
            risk="read", schema=_skill_schema(spec), examples=examples,
            run=lambda params, _tool=tool, _reg=registry: _execute_skill_tool(_tool, params, registry=_reg),
            tier=TIER_PLATFORM if is_platform_code(spec.fn) else TIER_CONTRIBUTED, owner=capability,
        )))
    return found


def _kit_candidates() -> list[tuple[str, Command]]:
    from axiom.infra.command_menu import presentation

    from .promoted_verbs import TOOL_SOURCE_KIT_VERB, promoted_verb_tools, run

    found: list[tuple[str, Command]] = []
    for tool, (_def, verb) in sorted(promoted_verb_tools(TOOL_SOURCE_KIT_VERB).items()):
        title, group, examples = presentation(verb.menu, description=verb.description or verb.verb,
                                              default_group=verb.site)
        found.append((verb.verb, Command(
            name=f"{verb.site}:{verb.verb}", title=title, group=group, kind="kit_verb",
            target=verb.target, tool=tool, risk="read", schema=verb.schema(), examples=examples,
            run=lambda params, _verb=verb: run(_verb, params),
            tier=TIER_CONTRIBUTED, owner=f"{verb.site}{NAMESPACE_SEP}{verb.verb}",
        )))
    return found


def _registry_candidates(surface: str) -> list[tuple[str, Command]]:
    """The terminal's own slash commands (``command_registry.REGISTRY``) that declare this surface.

    One registry for every surface (PRD S1): a command opts in to the web by declaring it, and is
    then listed, completed and run there from the same declaration. Reads only, never an
    admin-only command (a web reader is not the node's admin).
    """
    from axiom.infra.command_menu import first_sentence

    from .builtin_commands import ensure_loaded
    from .command_registry import REGISTRY

    ensure_loaded()
    found: list[tuple[str, Command]] = []
    for command in REGISTRY.commands():
        if surface not in command.surfaces or command.risk != "read":
            continue
        found.append((command.name.lstrip("/"), Command(
            name=f"chat.{command.name.lstrip('/')}", title=first_sentence(command.summary),
            group=command.group, kind="chat", target=command.name,
            tool=f"chat__{command.name.lstrip('/').replace('-', '_')}", risk="read",
            schema={"type": "object", "properties": {}}, examples=[],
            run=lambda params, _name=command.name: _run_registry(_name, params, surface),
            tier=TIER_RESERVED, owner=f"chat.{command.name.lstrip('/')}",
        )))
    return found


def _run_registry(name: str, params: dict[str, Any], surface: str) -> dict[str, Any]:
    from .command_registry import NOT_FOUND, REGISTRY, CommandContext
    from .follow_ups import follow_ups_of

    line = " ".join([name, str(params.get("_args") or "")]).strip()
    out = REGISTRY.dispatch(line, CommandContext(agent=None, store=None, surface=surface, line=line))
    if out is NOT_FOUND or not isinstance(out, str):
        return {"ok": False, "value": None, "errors": [f"{name} gave nothing to show here"]}
    return {"ok": True, "value": {"text": str(out).strip()},
            "follow_ups": [f.to_dict() for f in follow_ups_of(out)]}


def signed_in(principal: str) -> bool:
    """Whether ``principal`` is a verified handle: an anonymous visitor has none, and is offered nothing."""
    return bool(principal) and principal.startswith("@") and principal != "@anonymous"


def _guard_decision(tool: str, principal: str, surface: str) -> Any:
    """GUARD's decision for a call of ``tool`` (no receipt), or None when it cannot judge."""
    from axiom.infra.authority import evaluate_tool_call

    try:
        return evaluate_tool_call(tool, principal, surface=surface, ext_origin="chat")
    except Exception as exc:  # noqa: BLE001 - an entry GUARD cannot judge is neither listed nor offered
        log.debug("catalog: GUARD could not judge %s for %s: %s", tool, principal, exc)
        return None


def _named(candidates: list[tuple[str, Command]]) -> list[Command]:
    """Each entry under the name ``command_menu.listed_names`` gives it (the platform keeps its own)."""
    from axiom.infra.command_menu import listed_names

    names = listed_names([(short, c.owner or c.name, c.tier) for short, c in candidates])
    out: list[Command] = []
    for (short, command), name in zip(candidates, names, strict=True):
        command.short = short
        command.name = "/" + name
        command.canonical = "/" + (short if command.tier == TIER_RESERVED else namespaced(command.owner or short))
        out.append(command)
    return sorted(out, key=lambda c: (c.group.lower(), c.name))


def _judged(principal: str, surface: str) -> tuple[list[Command], list[tuple[Command, Any]]]:
    """``(runnable, refused)``: what this reader may run here, and what GUARD would refuse them.

    Both come from the same candidates (the reader's own site's verbs, the skills whose identity gate
    admits them, the registry commands that declare this surface), so a refused entry is one that
    exists for this reader here and nothing else: never another site's verb.
    """
    from axiom.governance.verdict import Decision

    if not signed_in(principal):
        return [], []
    candidates = [*_registry_candidates(surface), *_kit_candidates(), *_skill_candidates(principal)]
    permitted: list[tuple[str, Command]] = []
    refused: list[tuple[str, Command]] = []
    decisions: dict[int, Any] = {}
    for short, command in candidates:
        decision = _guard_decision(command.tool, principal, surface)
        if decision is Decision.PERMIT:
            permitted.append((short, command))
        elif decision is not None and decision is not Decision.RATE_LIMIT:  # a pause, not a refusal
            refused.append((short, command))
            decisions[id(command)] = decision
    return _named(permitted), [(c, decisions[id(c)]) for c in _named(refused)]


def commands_for(principal: str, *, surface: str = "web") -> list[Command]:
    """The commands ``principal`` may run here, named. Raises when the catalog cannot be built.

    A name is the short form (``data.latest`` -> ``/latest``, a verb's own name). The platform keeps
    its short names: a contributed entry that collides with a platform command or skill is listed
    namespaced (``/<extension>:<name>``, ``/<site>:<verb>``), and entries of the same rank sharing
    a name are all listed namespaced (``command_menu.listed_names``). An anonymous visitor gets none.
    """
    return _judged(principal, surface)[0]


# ---- what can I do here ---------------------------------------------------------------------

#: What an anonymous visitor is told, in place of a list.
SIGN_IN = "Sign in to this site to see the commands you can run here."
_WHY = {"PROPOSE_TO_HUMAN": "needs a person's approval", "STEP_UP_REQUIRED": "needs a stronger sign-in",
        "EXPIRED_CAPABILITY": "your credential for it has expired"}


def _site_admin() -> dict[str, str] | None:
    """The site admin a person is told to ask (the same answer a flag's explanation gives, SW-A18)."""
    try:
        from axiom.extensions.builtins.features.skills._loop import site_admin_contact

        return site_admin_contact()
    except Exception:  # noqa: BLE001 - nobody named: the reader is told who administers the node
        return None


def how_to_request(name: str) -> str:
    """How a person asks for a command they may not run, in plain words.

    Running a command is decided by GUARD's rules, and nothing on a node files a request to change
    those rules (the access-request store answers Library items, logs and roles, each in its own
    home), so the person is told who to ask: the site admin the directory names, else the node's
    administrator.
    """
    admin = _site_admin()
    if admin and admin.get("name"):
        return f"Ask {admin['name']}, who administers this site, to give you {name}."
    return f"Ask whoever administers this node to give you {name}."


def _example_line(command: Command) -> str:
    example = command.examples[0] if command.examples else None
    params = (example or {}).get("params") or {}
    return " ".join([command.name, *(f"{k}={v}" for k, v in params.items())]) if example else ""


def access_listing(principal: str, *, surface: str = "web") -> dict[str, Any]:
    """What this person may run here, grouped as the menu groups them, and what needs access.

    A command this person may not run is named with its one line and how to ask for it, never its
    parameters or anything it returns. An anonymous visitor is told to sign in.
    """
    if not signed_in(principal):
        return {"signed_in": False, "runnable": [], "requestable": [], "text": SIGN_IN}
    runnable, refused = _judged(principal, surface)
    groups: dict[str, list[dict[str, str]]] = {}
    for command in runnable:
        groups.setdefault(command.group, []).append(
            {"name": command.name, "title": command.title, "example": _example_line(command)})
    requestable = [{"name": c.name, "title": c.title,
                    "why": _WHY.get(getattr(d, "name", ""), "not open to you"),
                    "request": how_to_request(c.name)} for c, d in refused]
    lines = ["What you can run here:"] if runnable else ["There is nothing you can run here yet."]
    for group, members in groups.items():
        lines.append(group)
        for m in members:
            lines.append(f"  {m['name']}  {m['title']}" + (f"  (e.g. {m['example']})" if m["example"] else ""))
    if requestable:
        lines.extend(["", f"These need access ({len(requestable)}):"])
        lines.extend(f"  {r['name']}  {r['title']}: {r['why']}. {r['request']}" for r in requestable)
    return {"signed_in": True, "runnable": [{"group": g, "commands": m} for g, m in groups.items()],
            "requestable": requestable, "text": "\n".join(lines)}


def _footer(principal: str, surface: str) -> dict[str, Any]:
    """The menu's footer: how many more commands need access, or how to sign in."""
    if not signed_in(principal):
        return {"more_need_access": 0, "footer": SIGN_IN}
    n = len(_judged(principal, surface)[1])
    return {"more_need_access": n, "footer": f"{n} more need access — /commands" if n else ""}


def build_catalog(principal: str, *, view: dict[str, Any] | None = None, surface: str = "web") -> dict[str, Any]:
    """The served catalog (the spec's ``GET /api/v1/chat/commands`` body)."""
    context = request_context(view)
    entries = []
    for command in commands_for(principal, surface=surface):
        defaults, sources = prefill(command.schema, context)
        examples = command.examples or [{"title": command.title, "params": dict(defaults)}]
        entries.append({
            "name": command.name,
            "canonical": command.canonical,
            "namespace": command.namespace,
            "alias": command.name if command.name != command.canonical else "",
            "title": command.title,
            "group": command.group,
            "kind": command.kind,
            "target": command.target,
            "risk": command.risk,
            "params_schema": command.schema,
            "examples": examples,
            "template": command.template(),
            "defaults": defaults,
            "default_sources": sources,
        })
    return {
        "generated_at": _now().astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "context": {k: v for k, v in context.items() if not k.startswith("_")},
        "commands": entries,
        "access": _footer(principal, surface),
    }


# ---- dispatch -------------------------------------------------------------------------------


def parse(text: str) -> tuple[str, str] | None:
    """``(name, arguments)`` when ``text`` is a command message, else None (it goes to the model)."""
    match = _COMMAND.match(str(text or "").strip())
    if match is None:
        return None
    return match.group(1), (match.group(2) or "").strip()


def _arguments(command: Command, raw: str) -> tuple[dict[str, Any], str]:
    """``(params, problem)``: ``name=value`` tokens by name, bare tokens in declared order."""
    try:
        tokens = shlex.split(raw)
    except ValueError as exc:
        return {}, f"could not read the arguments: {exc}"
    names = command.param_names
    params: dict[str, Any] = {}
    positional = iter(names)
    for token in tokens:
        key, eq, value = token.partition("=")
        if eq and key in names:
            params[key] = value
            continue
        if eq and re.fullmatch(r"[A-Za-z_]\w*", key):
            return {}, f"{command.name} has no parameter {key}; it takes {', '.join(names) or 'none'}"
        slot = next((n for n in positional if n not in params), None)
        if slot is None:
            return {}, f"{command.name} takes {len(names)} argument(s): {', '.join(names) or 'none'}"
        params[slot] = token
    props = command.schema.get("properties") or {}
    for key, value in list(params.items()):
        kind = (props.get(key) or {}).get("type")
        try:
            if kind in _TYPES:
                params[key] = _TYPES[kind](value)
            elif kind == "boolean":
                params[key] = str(value).lower() in {"1", "true", "yes", "on"}
        except ValueError:
            return {}, f"{key} must be a {kind}, not {value!r}"
    return params, ""


def render(value: Any) -> str:
    """A command's result as text: rows one per line, anything else as JSON."""
    rows = value.get("rows") if isinstance(value, dict) else None
    if isinstance(rows, list):
        if not rows:
            return "no rows"
        lines = ["  ".join(f"{k}={v}" for k, v in row.items()) if isinstance(row, dict) else str(row)
                 for row in rows[:200]]
        if len(rows) > 200:
            lines.append(f"... {len(rows) - 200} more rows")
        return "\n".join(lines)
    return json.dumps(value, indent=2, default=str)


def _listing(name: str, principal: str, surface: str) -> dict[str, Any]:
    """``/commands``, and ``/help`` with the same list at its top."""
    listing = access_listing(principal, surface=surface)
    text = listing["text"]
    if name == "help" and listing["signed_in"]:
        text += "\n\nType a command and its arguments, or ask a question in your own words."
    return {"command": f"/{name}", "kind": "chat", "target": name, "ok": True,
            "value": {k: v for k, v in listing.items() if k != "text"}, "errors": [], "text": text}


def passes_to_turn(text: str) -> bool:
    """Whether a ``/name`` message belongs to the chat turn rather than to this catalog.

    Decided by what the command registry says the command is: a registry command that changes the
    conversation or the session (any risk but ``read``: ``/send-anyway``, ``/local-only``, a held
    question's buttons) has its own chat handler, which the turn runs, where the conversation is.
    The catalog runs only reads. A name the registry does not hold, or a read, stays here.
    """
    parsed = parse(text)
    if parsed is None:
        return False
    from .builtin_commands import ensure_loaded
    from .command_registry import REGISTRY

    ensure_loaded()
    command = REGISTRY.get("/" + parsed[0])
    return command is not None and command.risk != "read"


def dispatch(text: str, principal: str, *, surface: str = "web") -> dict[str, Any] | None:
    """Run a command message, or None when ``text`` is not one (or belongs to the turn). Never asks a model.

    The command is looked up in this reader's own catalog, so an unknown command and one the
    reader may not run get the same answer. Running it goes through ``dispatch_tool``, whose
    authority hook makes GUARD's decision and writes the receipt.
    """
    parsed = parse(text)
    if parsed is None or passes_to_turn(text):
        return None
    name, raw = parsed
    try:
        if name in ("help", "commands"):
            return _listing(name, principal, surface)
        commands = commands_for(principal, surface=surface)
    except Exception as exc:  # noqa: BLE001 - said as the result, never a 500
        return {"command": f"/{name}", "kind": "", "target": "", "ok": False, "value": None,
                "errors": [f"the commands could not be listed: {exc}"], "text": ""}
    wanted = f"/{name}".lower()
    command = next((c for c in commands if wanted in (c.name.lower(), c.canonical.lower())), None)
    if command is None:
        choices = sorted(c.canonical for c in commands if c.short.lower() == name.lower())
        if choices:  # a shared or a platform name: run nothing, name the forms to choose
            message = (f"/{name} is more than one command here, so nothing ran; choose one: {', '.join(choices)}"
                       if len(choices) > 1 else f"/{name} is a platform command name; the one you may run is {choices[0]}")
            return {"command": f"/{name}", "kind": "", "target": "", "ok": False, "value": None,
                    "errors": [message], "text": message, "choices": choices}
        message = f"/{name} is not a command you can run here; type /help to see the ones you can"
        return {"command": f"/{name}", "kind": "", "target": "", "ok": False, "value": None,
                "errors": [message], "text": message}
    params, problem = ({"_args": raw}, "") if command.kind == "chat" else _arguments(command, raw)
    # The canonical name is what a result (and so the transcript and any audit of it) records,
    # never the alias the reader typed.
    base = {"command": command.canonical, "kind": command.kind, "target": command.target, "params": params}
    if problem:
        return {**base, "ok": False, "value": None, "errors": [problem], "text": problem}
    from axiom.infra.authority import record_tool_refusal, register_authority_hook
    from axiom.infra.hooks import ApprovalRequired, HookDenied
    from axiom.infra.tool_gateway import dispatch_tool

    register_authority_hook()
    try:
        result = dispatch_tool(tool_name=command.tool, args=params, principal=principal,
                               dispatcher=lambda _name, args: command.run(args),
                               ext_origin="chat", surface=surface)
    except HookDenied as denial:
        record_tool_refusal(tool_name=command.tool, principal=principal, reason=denial.reason,
                            hook_source=denial.hook_source, args=params)
        message = f"{command.name} was refused: {denial.reason}"
        return {**base, "ok": False, "value": None, "errors": [message], "text": message}
    except ApprovalRequired as approval:
        message = f"{command.name} needs a person's approval: {approval.reason}"
        return {**base, "ok": False, "value": None, "errors": [message], "text": message}
    ok = bool(result.get("ok", "error" not in result))
    errors = [str(e) for e in (result.get("errors") or ([result["error"]] if "error" in result else []))]
    value = result.get("value")
    if command.kind == "chat":
        base["params"] = {}
        text_out = str((value or {}).get("text") or "") if ok else "; ".join(errors)
    else:
        text_out = render(value) if ok else "; ".join(errors)
    return {**base, "ok": ok, "value": value, "errors": errors, "text": text_out,
            "follow_ups": list(result.get("follow_ups") or [])}


# ---- the node check -------------------------------------------------------------------------


def node_collisions(surface: str = "web") -> list[dict[str, Any]]:
    """Every command name on this node more than one owner wants (``command_menu.collisions``).

    Every candidate, not one reader's: the registry's commands for ``surface``, the promoted verbs
    this node's credential sees and every listed skill. Raises when the registry cannot load.
    """
    from axiom.infra.command_menu import collisions

    candidates = [*_registry_candidates(surface), *_kit_candidates(), *_skill_candidates(None)]
    return collisions([(short, c.owner or c.name, c.tier) for short, c in candidates])


def check_command_names() -> Any:
    """The ``doctor`` check: OK, or a warning listing each shared command name and who owns it."""
    from axiom.cli.doctor import CheckResult, CheckStatus

    try:
        found = node_collisions()
    except Exception as exc:  # noqa: BLE001 - a check that cannot run says so
        return CheckResult(CheckStatus.SKIPPED, f"the command catalog could not be read: {exc}")
    if not found:
        return CheckResult(CheckStatus.OK, "every chat command has a name of its own",
                           detail={"collisions": []})
    lines = []
    for c in found:
        keeps = f"{c['keeps']} keeps {c['name']}" if c["keeps"] else f"nobody keeps {c['name']}"
        others = ", ".join(f"{owner} as {listed}" for owner, listed in c["owners"].items()
                           if owner != c["keeps"])
        lines.append(f"{c['name']}: {keeps}; listed {others}")
        lines.extend(f"    {owner}: {fix}" for owner, fix in c["fixes"].items())
        if c["prefer"]:
            lines.append(f"    or choose which one holds {c['name']} (the other keeps its namespaced name):")
            lines.extend(f"      {command}" for command in c["prefer"].values())
    return CheckResult(
        CheckStatus.WARNING,
        f"{len(found)} chat command name collision(s): " + ", ".join(c["name"] for c in found),
        fix_hint="each canonical name (/<namespace>:<name>) still runs; to give a command its short "
                 "name back, rename the contributed one:\n  " + "\n  ".join(lines),
        detail={"collisions": found},
    )


# ---- ghost text -----------------------------------------------------------------------------


#: The longest command line ghost text completes, in characters. The engine reads a draft as one
#: line, from its first character: it completes only a draft that starts with "/" and has no line
#: break, and a command line is short. 500 is the length the route accepted before it took a longer
#: draft, so every line that was answered then is answered the same now.
GHOST_LINE_MAX = 500

#: What the node keeps of a longer draft: its last ``GHOST_LINE_MAX + 1`` characters. One more than
#: the longest line, so a draft that was cut still reads as too long to complete, whoever cut it:
#: a web app sends no more than this (appkit's ``SUGGEST_TAIL_CHARS``), and the node cuts what an
#: older one sends. The rest of the draft is never read.
GHOST_TAIL_CHARS = GHOST_LINE_MAX + 1


#: The longest draft either verb accepts, in characters; a longer one is refused with a 413 that
#: never repeats it. The web app sends only the ``GHOST_TAIL_CHARS`` tail, so this cap exists to
#: bound abuse, not normal use: anything within it is accepted and trimmed to the tail.
GHOST_DRAFT_MAX_CHARS = 100_000

#: The largest ``POST`` body read, in bytes: the cap's worth of any text as JSON (at most six bytes
#: a character, escaped) plus room for the conversation and the view. The serve app sets no
#: request-body limit of its own, so the route holds this one and reads no further.
GHOST_BODY_MAX_BYTES = 6 * GHOST_DRAFT_MAX_CHARS + 64 * 1024


def ghost_tail(draft: str) -> str:
    """The part of ``draft`` ghost text reads: all of it, or its last ``GHOST_TAIL_CHARS``."""
    return draft if len(draft) <= GHOST_TAIL_CHARS else draft[-GHOST_TAIL_CHARS:]


def ghost(prefix: str, principal: str, *, follow_ups: list[dict[str, str]] | None = None,
          view: dict[str, Any] | None = None, surface: str = "web") -> dict[str, Any]:
    """The web composer's ghost text for ``prefix``, from the terminal's engine (``completion.suggest``)
    over this reader's own catalog: a command name, the next argument's prefilled value, or, for an
    empty prompt, the follow-up the last result named. Never prose.

    The route caps a draft at ``GHOST_DRAFT_MAX_CHARS``. Only ``ghost_tail`` of it is kept, and one longer than
    ``GHOST_LINE_MAX`` is answered with nothing before the catalog is built: it is not a command
    line being typed. The draft is never logged."""
    from types import SimpleNamespace

    from .completion import suggest
    from .follow_ups import FollowUp

    prefix = ghost_tail(prefix)
    if len(prefix) > GHOST_LINE_MAX:
        return {"prefix": prefix, "ghost": "", "completion": "", "source": "", "suggestions": []}
    context = request_context(view)
    catalog: dict[str, tuple[str, list[Any]]] = {}
    # A typed namespace completes canonical names; otherwise each command by the name it is listed
    # under, labelled with its namespace, and matched on the name part (``completion._tier``).
    by_canonical = NAMESPACE_SEP in prefix.split(" ", 1)[0]
    for command in commands_for(principal, surface=surface):
        defaults, _sources = prefill(command.schema, context)
        label = f"{command.title} ({command.namespace})" if command.namespace else command.title
        key = command.canonical if by_canonical else command.name
        catalog[key] = (label, [defaults.get(p, "") for p in command.param_names])
    offered = tuple(FollowUp(str(f.get("command") or ""), str(f.get("why") or ""))
                    for f in follow_ups or () if isinstance(f, dict) and f.get("command"))
    found = suggest(prefix, SimpleNamespace(_last_follow_ups=offered), surface, catalog=catalog)
    remainder, source = "", ""
    if found:
        remainder = found[0].remainder(prefix)
        source = found[0].kind if remainder else ""
    return {
        "prefix": prefix,
        "ghost": remainder,
        "completion": prefix + remainder if remainder else "",
        "source": source,
        "suggestions": [{"value": s.value, "description": s.description, "kind": s.kind,
                         "replace": s.replace} for s in found[:8]],
    }


__all__ = [
    "CATALOG_SURFACES",
    "GHOST_BODY_MAX_BYTES",
    "GHOST_DRAFT_MAX_CHARS",
    "GHOST_LINE_MAX",
    "GHOST_TAIL_CHARS",
    "SIGN_IN",
    "Command",
    "access_listing",
    "build_catalog",
    "check_command_names",
    "commands_for",
    "dispatch",
    "ghost",
    "ghost_tail",
    "how_to_request",
    "node_collisions",
    "parse",
    "passes_to_turn",
    "prefill",
    "render",
    "request_context",
    "signed_in",
    "site_zone",
]
