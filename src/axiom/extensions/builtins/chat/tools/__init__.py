# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Tool registry for neut chat.

Each tool wraps an existing engine method and is classified as read-only
(auto-approved) or write (requires human confirmation). Tools are exposed
to the LLM as function definitions for tool-use.

The registry supports hot-reloading of extension tools from tools_ext/.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import importlib
import logging
import pkgutil
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC
from pathlib import Path
from typing import Any

from axiom.infra.orchestrator.actions import ActionCategory

logger = logging.getLogger(__name__)

_EXT_DIR = Path(__file__).resolve().parent.parent / "tools_ext"
_ext_cache: dict[str, float] = {}  # module_name -> last_mtime


@dataclass
class ToolDef:
    """Definition of a chat tool."""

    name: str
    description: str
    category: ActionCategory
    parameters: dict[str, Any] = field(default_factory=dict)
    handler: Callable[..., dict[str, Any]] | None = field(default=None, repr=False)
    #: Which source ``get_all_tools`` took this from (``TOOL_SOURCE_*``), stamped there so a surface can say
    #: where a tool came from without re-running the scans. Blank for a ToolDef built outside that table.
    source: str = ""
    #: The tool changes something that only makes sense on a real site. In test mode (invented sample
    #: data) it always asks first, whatever was allowed before (see ``chat/real_site_actions.py``).
    real_site_only: bool = False
    #: The tier of what the tool returns (ADR-20261202-2240): ``public``, ``passthrough`` (its sources' labels) or
    #: ``export_controlled``. Blank: the rules in ``axiom.llm.tool_tiers`` decide, and an undeclared tool's
    #: result is unknown on an export-control node.
    returns_tier: str = ""


# ---------------------------------------------------------------------------
# Built-in tool definitions
# ---------------------------------------------------------------------------


def _build_tool_defs() -> dict[str, ToolDef]:
    """Build the built-in tool registry with definitions (handlers bound lazily)."""
    tools = {}

    # --- Read-only tools ---

    tools["query_docs"] = ToolDef(
        name="query_docs",
        description="Check publisher status of tracked documents.",
        category=ActionCategory.READ,
        parameters={
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "Optional source file path to query status for.",
                },
            },
        },
    )

    tools["signal_status"] = ToolDef(
        name="signal_status",
        description="Show inbox/processed/draft counts for the signal pipeline.",
        category=ActionCategory.READ,
        parameters={"type": "object", "properties": {}},
        returns_tier="passthrough",  # counts of the node's inbox (ADR-20261202-2240)
    )

    tools["list_providers"] = ToolDef(
        name="list_providers",
        description="List all registered publisher providers by category.",
        category=ActionCategory.READ,
        parameters={"type": "object", "properties": {}},
    )

    tools["doc_check_links"] = ToolDef(
        name="doc_check_links",
        description="Verify all cross-document links resolve.",
        category=ActionCategory.READ,
        parameters={"type": "object", "properties": {}},
    )

    tools["doc_diff"] = ToolDef(
        name="doc_diff",
        description="Show documents changed since last publish.",
        category=ActionCategory.READ,
        parameters={"type": "object", "properties": {}},
    )

    tools["discover_verbs"] = ToolDef(
        name="discover_verbs",
        description=(
            "Search the index of registered capabilities and extension-provided "
            "verbs, including ones NOT in your current tool list. Each match says "
            "whether it is loaded, available (and which namespace to add to the "
            "chat.tool_namespaces setting), or manifest-only."
        ),
        category=ActionCategory.READ,
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Words to match against verb names, namespaces and descriptions.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum matches to return (default 10).",
                },
            },
            "required": ["query"],
        },
    )

    tools["plane_status"] = ToolDef(
        name="plane_status",
        description=(
            "Report what this chat is connected to: for each plane (domain=retrieval, "
            "person=identity, session=memory, trace=logs) whether it is local, served "
            "or unconfigured, and its source with secrets redacted. Configuration only; "
            "no network access."
        ),
        category=ActionCategory.READ,
        parameters={"type": "object", "properties": {}},
    )

    # --- Write tools ---

    tools["signal_ingest"] = ToolDef(
        name="signal_ingest",
        description="Run extractors on inbox data to extract signals.",
        category=ActionCategory.WRITE,
        parameters={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "enum": ["gitlab", "voice", "freetext", "transcript", "all"],
                    "description": "Which source(s) to ingest.",
                },
            },
        },
        returns_tier="public",  # answers with a status (ADR-20261202-2240)
    )

    tools["doc_generate"] = ToolDef(
        name="doc_generate",
        description="Generate a .docx artifact from a markdown source file.",
        category=ActionCategory.WRITE,
        parameters={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Path to the markdown source file.",
                },
            },
            "required": ["source"],
        },
    )

    tools["doc_publish"] = ToolDef(
        name="doc_publish",
        description="Generate and publish a document to configured storage.",
        category=ActionCategory.WRITE,
        parameters={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "Path to the markdown source file.",
                },
                "storage": {
                    "type": "string",
                    "description": "Override storage provider (e.g., 'local', 'onedrive').",
                },
                "draft": {
                    "type": "boolean",
                    "description": "Publish as draft.",
                },
            },
            "required": ["source"],
        },
    )

    tools["write_file"] = ToolDef(
        name="write_file",
        description="Write content to a file. Creates parent directories if needed.",
        category=ActionCategory.WRITE,
        parameters={
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Absolute or project-relative path to write.",
                },
                "content": {
                    "type": "string",
                    "description": "The text content to write to the file.",
                },
            },
            "required": ["file_path", "content"],
        },
    )

    tools["write_inbox_note"] = ToolDef(
        name="write_inbox_note",
        description="Drop a text note into the sense inbox.",
        category=ActionCategory.WRITE,
        parameters={
            "type": "object",
            "properties": {
                "text": {
                    "type": "string",
                    "description": "The note text to save.",
                },
            },
            "required": ["text"],
        },
    )

    return tools


# Global built-in registry
BUILTIN_TOOLS: dict[str, ToolDef] = _build_tool_defs()

# Backward-compatible alias
TOOL_REGISTRY: dict[str, ToolDef] = BUILTIN_TOOLS


# ---------------------------------------------------------------------------
# Extension tool scanning
# ---------------------------------------------------------------------------


def _manifest_roots() -> list[Path]:
    """Extension roots to read manifests from — the installed set."""
    try:
        from axiom.extensions.discovery import discover_extensions

        return [e.root for e in discover_extensions() if e.enabled]
    except Exception as exc:  # noqa: BLE001
        logger.debug("manifest tools: discovery failed: %s", exc)
        return []


#: The surface every chat call is made on (``serving_guard`` maps it to the interactive class).
CHAT_SURFACE = "chat"

#: Who the current chat turn acts for: the conversation's principal, set by the turn loop around
#: each tool call (:func:`acting_as`). Empty outside a turn, which reads as this machine's user.
_ACTING_AS: contextvars.ContextVar[str] = contextvars.ContextVar("chat_acting_as", default="")


@contextlib.contextmanager
def acting_as(principal: str):
    """Run the tool calls inside as ``principal`` (an ``@name:context`` handle)."""
    token = _ACTING_AS.set(principal or "")
    try:
        yield
    finally:
        _ACTING_AS.reset(token)


def _chat_principal():
    """The principal a chat tool call runs as: the conversation's, else this machine's user.

    Never unassured-anonymous by omission. A context built without one read as the anonymous
    caller class (ADR-157), whose 0.2 requests a second refused a chart's second read.
    """
    from axiom.governance.simple import request_actor_handle
    from axiom.infra.principal import PrincipalContext, open_principal

    served, actor = request_actor_handle()
    if served:
        # A served turn acts for the person the request verified (the web turn binds it), and a
        # turn nobody signed in to acts for nobody: never this machine's operator, whose handle
        # names another site and whose reads are not the person's (#2685, #2676).
        actor = str(actor or "")
        if actor.startswith("@"):
            return PrincipalContext(handle=actor)
        return PrincipalContext(handle="@anonymous", posture="open", assured=False)
    handle = _ACTING_AS.get()
    if not handle.startswith("@"):
        # A web chat turn carries its signed-in person on the view scope: a draft chat writes is theirs.
        from ..view_drive import ACTIVE_SCOPE

        scope = ACTIVE_SCOPE.get()
        handle = str(getattr(getattr(scope, "session", None), "principal_id", "") or "")
    return PrincipalContext(handle=handle) if handle.startswith("@") else open_principal()


def _chat_skill_context(registry, *, log: logging.Logger):
    """A headless SkillContext for a chat call: the chat surface and the person it acts for."""
    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.skills import SkillContext

    return SkillContext(
        registry=registry,
        state_dir=get_user_state_dir(),
        logger=log,
        user_prompt=None,
        principal=(principal := _chat_principal()),
        actor=principal.handle if str(getattr(principal, "handle", "")).startswith("@") else None,
        surface=CHAT_SURFACE,
    )


def _default_skill_context():
    """A SkillContext for a manifest-declared skill invoked from chat.

    Each extension builds its own in its CLI, binding its own registry; there
    is no shared constructor. Chat cannot know which extension's registry a
    given skill wants, so it supplies the platform default plus the user
    state dir — enough for skills that read their own module-level context,
    which is the shape `list_inbox` and its neighbours use.
    """
    import logging as _logging

    from axiom.infra.skills import default_registry

    return _chat_skill_context(default_registry(), log=_logging.getLogger("axiom.chat.tools"))


def _bind_entry(entry: str) -> Callable[..., dict[str, Any]] | None:
    """Resolve ``module:function`` lazily, at call time.

    Binding at scan time would import every extension that declares a tool on
    every chat turn, which is slow and couples the registry to whether an
    unrelated extension's imports happen to work today.
    """
    module_path, _, func_name = entry.partition(":")
    if not module_path or not func_name:
        return None

    def _call(**kwargs: Any) -> dict[str, Any]:
        import importlib
        import inspect

        func = getattr(importlib.import_module(module_path), func_name)
        # Two calling conventions meet here. Chat calls a tool with keyword
        # arguments; an MCP handler takes one positional dict
        # (`telemetry_metrics(args)`). The manifest declaration is neutral
        # between them, so the bridge adapts rather than forcing either side
        # to change — otherwise every gold verb would bind cleanly and then
        # fail at call time with a TypeError about a missing `args`.
        try:
            signature = inspect.signature(func)
        except (TypeError, ValueError):
            return func(**kwargs)

        positional = [
            param
            for param in signature.parameters.values()
            if param.kind
            in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
            and param.default is param.empty
        ]
        accepts_kwargs = any(
            param.kind is param.VAR_KEYWORD for param in signature.parameters.values()
        )
        if len(positional) == 1 and not accepts_kwargs:
            # MCP convention: one positional dict, `telemetry_metrics(args)`.
            return func(kwargs)
        if len(positional) == 2 and not accepts_kwargs:
            # ADR-056 skill convention: `run(params, ctx) -> SkillResult`.
            # A skill is the platform's own shape for a verb's logic, so a
            # tool pointing at one is the ADR-conformant declaration rather
            # than a special case — the bridge has to speak it.
            result = func(kwargs, _default_skill_context())
            if not hasattr(result, "ok"):
                return result
            # A SkillResult carries its payload in `value` (ADR-056), not
            # `data`. Reading the wrong field returned a well-formed envelope
            # with the answer missing — a tool that looks like it worked and
            # tells the model nothing.
            return {
                "ok": getattr(result, "ok", True),
                "value": getattr(result, "value", None),
                "errors": list(getattr(result, "errors", []) or []),
            }
        return func(**kwargs)

    return _call


def _scan_manifest_tools(
    *, roots: Iterable[Path] | None = None, taken: set[str] | None = None
) -> dict[str, ToolDef]:
    """Tools an extension declared in its manifest, surfaced to chat.

    Extensions declare tools neutrally — ``[[extension.provides]] kind =
    "tool"`` — and MCP publishes them. Chat did not read that at all: it
    scanned its own ``tools_ext/`` plus an opt-in ``chat_tools_module`` that
    two of fifty-seven extensions declare. So the telemetry gold verbs
    reached every MCP harness and never reached Neut's own chat, which made
    the reference surface the weakest one.

    Only ``idempotent`` tools are surfaced automatically. Appearing in an
    agent's tool list is permission to call it, so anything with side effects
    still opts in explicitly.

    Never raises: an extension shipping an unparseable manifest must not stop
    chat from starting.
    """
    from axiom.infra.toml_compat import load_toml_cached

    found: dict[str, ToolDef] = {}
    reserved = set(taken or ())
    for root in roots if roots is not None else _manifest_roots():
        manifest = Path(root) / "axiom-extension.toml"
        if not manifest.is_file():
            continue
        try:
            data = load_toml_cached(manifest)
        except Exception as exc:  # noqa: BLE001
            logger.debug("manifest tools: %s unreadable: %s", manifest, exc)
            continue

        mcp_decls = {
            t.get("name"): t
            for t in ((data.get("extension", {}).get("mcp") or {}).get("tool") or [])
            if isinstance(t, dict)
        }
        for prov in (data.get("extension", {}).get("provides") or []):
            if prov.get("kind") != "tool" or not prov.get("idempotent"):
                continue
            name = prov.get("name", "")
            entry = prov.get("entry", "")
            if not name or name in reserved or name in found:
                continue
            if not _can_work_here(prov):
                logger.debug("manifest tools: %s not offered, a capability it needs is missing", name)
                continue
            handler = _bind_entry(entry)
            if handler is None:
                logger.debug("manifest tools: %s has no usable entry", name)
                continue
            found[name] = ToolDef(
                name=name,
                description=prov.get("description", ""),
                category=ActionCategory.READ,
                parameters=_declared_parameters(prov, mcp_decls.get(name)),
                handler=handler,
            )
    return found


def _can_work_here(prov: dict) -> bool:
    """Whether every capability a manifest tool names in ``requires`` is available (ADR-047).

    The check commands already use: a name is a registered capability, a contributed one included
    (``axiom.capabilities``); unknown names are skipped. Only names count here, since a mapping in
    ``requires`` is a call-time precondition (ADR-185), not a capability. Never raises.
    """
    names = [r for r in prov.get("requires") or () if isinstance(r, str)]
    if not names:
        return True
    try:
        from axiom.infra.cli_gating import is_available

        return is_available(names)
    except Exception as exc:  # noqa: BLE001 - a probe that fails says nothing either way
        logger.debug("manifest tools: requires %s not checked: %s", names, exc)
        return True


def _declared_parameters(prov: dict, mcp_decl: dict | None) -> dict:
    """The JSON Schema a manifest declares for a tool's arguments.

    AEOS names it ``input_schema`` on the tool (a ``pkg.mod:attr`` reference,
    or a table) and ``input_schema_module`` on its MCP entry. Chat read only a
    ``parameters`` key the standard does not define, so every manifest tool
    reached the model with no argument names, and a model that guessed one got
    it silently ignored: a week's telemetry question was answered for the
    default last day because ``window`` was not an argument the tool read.
    ``parameters`` is still honoured for manifests that used it.
    """
    from axiom.extensions.builtins.mcp.schema_inference import (
        SchemaResolutionError,
        coerce_input_schema,
        load_schema_target,
    )

    candidates = [prov.get("input_schema")]
    if mcp_decl:
        candidates += [mcp_decl.get("input_schema"), mcp_decl.get("input_schema_module")]
    for target in candidates:
        if not target:
            continue
        try:
            resolved = load_schema_target(target) if isinstance(target, str) else target
            return coerce_input_schema(resolved)
        except SchemaResolutionError as exc:
            logger.warning("manifest tools: %s input schema unusable: %s", prov.get("name"), exc)
    return prov.get("parameters", {}) or {}


def _scan_extensions() -> dict[str, ToolDef]:
    """Scan tools_ext/ for tool modules. Returns discovered extension tools."""
    ext_tools: dict[str, ToolDef] = {}
    if not _EXT_DIR.is_dir():
        return ext_tools

    for info in pkgutil.iter_modules([str(_EXT_DIR)]):
        mod_path = _EXT_DIR / f"{info.name}.py"
        if not mod_path.exists():
            continue

        mod_name = f"axiom.extensions.builtins.chat.tools_ext.{info.name}"

        try:
            mtime = mod_path.stat().st_mtime

            # Only reload if file changed
            if mod_name in _ext_cache and _ext_cache[mod_name] == mtime:
                mod = sys.modules.get(mod_name)
                if mod is None:
                    mod = _load_module_from_path(mod_name, mod_path)
            else:
                if mod_name in sys.modules:
                    mod = importlib.reload(sys.modules[mod_name])
                else:
                    mod = _load_module_from_path(mod_name, mod_path)
                _ext_cache[mod_name] = mtime

            for tool_def in getattr(mod, "TOOLS", []):
                ext_tools[tool_def.name] = tool_def

        except Exception as e:
            logger.warning("Failed to load extension %s: %s", info.name, e)
            continue

    return ext_tools


def _load_module_from_path(mod_name: str, mod_path: Path):
    """Load a module directly from its file path."""
    import importlib.util
    import types

    # Ensure parent packages exist in sys.modules
    parts = mod_name.rsplit(".", 1)
    if len(parts) == 2:
        parent_name = parts[0]
        if parent_name not in sys.modules:
            parent_pkg = types.ModuleType(parent_name)
            parent_pkg.__path__ = [str(mod_path.parent)]
            parent_pkg.__package__ = parent_name
            sys.modules[parent_name] = parent_pkg

    spec = importlib.util.spec_from_file_location(mod_name, str(mod_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {mod_name} from {mod_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------------------
# Registered capabilities as chat tools (AEOS §4.9 agent_tool projection)
# ---------------------------------------------------------------------------
# The bridge in skill_tools.py projects SkillRegistry capabilities into
# ToolDefs through the same projector the CLI and MCP surfaces use (ADR-072).
# It is wired here behind a scoped namespace list: an agent's tool list is a
# bounded projection of what it is authorized to call, never "all skills"
# (§4.9.4), so with no namespaces configured nothing is exposed.

SKILL_NAMESPACES_SETTING = "chat.tool_namespaces"


def _skill_namespaces() -> list[str]:
    """Capability namespaces exposed to the chat loop; empty by default."""
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        raw = SettingsStore().get(SKILL_NAMESPACES_SETTING, [])
    except Exception as e:
        logger.debug("Skill namespace setting unavailable: %s", e)
        raw = []
    if isinstance(raw, str):
        raw = [part.strip() for part in raw.split(",")]
    spaces = [str(ns).strip() for ns in (raw or []) if str(ns).strip()]
    # A delegated turn runs with the addressed agent's own capabilities, whatever this chat is
    # configured to show. Without this a delegate's toolset was drawn only from
    # `chat.tool_namespaces` (empty by default), so KEEP, asked to close a leak, was never
    # offered `vault.exposed` and called the one vault-prefixed tool left instead. The turn's
    # own filter (`agent._tools_in_namespace`) still bounds it to the agent's namespaces.
    for ns in _delegated_namespaces():
        if ns not in spaces:
            spaces.append(ns)
    return spaces


def _delegated_namespaces() -> list[str]:
    """The namespaces the running delegated turn's agent owns, or none. Never raises."""
    try:
        from ..view_drive import ACTIVE_SCOPE

        scope = ACTIVE_SCOPE.get()
    except Exception:  # noqa: BLE001 - no scope means no delegation
        return []
    owned = str(getattr(scope, "agent_namespace", "") or "")
    return [s.strip() for s in owned.split(",") if s.strip()]


#: Namespaces whose capabilities read this node's own database. From a
#: machine with no node they can only answer "no data", and a model reports
#: that as a fact about whatever the person asked.
NODE_DATA_NAMESPACES = ("data",)
LOCAL_DATA_TOOLS_SETTING = "chat.local_data_tools"  # auto | always | never


def _local_data_tools_setting() -> str:
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        value = str(SettingsStore().get(LOCAL_DATA_TOOLS_SETTING, "auto") or "auto")
    except Exception:  # noqa: BLE001 - no settings means the default
        return "auto"
    return value.strip().lower()


@functools.lru_cache(maxsize=8)
def _port_open(host: str, port: int) -> bool:
    """Asked once per process: the tool list is rebuilt every turn."""
    import socket

    try:
        with socket.create_connection((host, port), timeout=0.3):
            return True
    except OSError:
        return False


def _node_database_reachable() -> bool:
    """Whether this machine's platform database answers. Local TCP only."""
    from urllib.parse import urlparse

    from axiom.infra.db import platform_db_url

    url = urlparse(platform_db_url())
    host = url.hostname or "localhost"
    if host.startswith("/"):  # a unix socket path: present means a node
        return True
    return _port_open(host, url.port or 5432)


def _offer_node_data_tools() -> bool:
    setting = _local_data_tools_setting()
    if setting == "always":
        return True
    if setting == "never":
        return False
    return _node_database_reachable()


#: Registries already filled from discovered extensions in this process (by id).
_BOUND_REGISTRIES: set[int] = set()


def _skill_registry():
    """The process-wide SkillRegistry (the one CLI verbs and MCP dispatch use),
    filled once from every discovered extension.

    Nothing filled it before, so a skill an extension declared for ``agent_tool``
    reached MCP (which binds each extension itself) and never chat (#1672). It is
    bound with the MCP server's own loader, so both offer the same skills.
    """
    from axiom.infra.skills import default_registry

    registry = default_registry()
    if id(registry) not in _BOUND_REGISTRIES:
        _BOUND_REGISTRIES.add(id(registry))
        try:
            from axiom.extensions.builtins.mcp.aggregation import bind_extension_skills
            from axiom.extensions.discovery import discover_extensions

            bind_extension_skills(registry, discover_extensions())
        except Exception as e:  # noqa: BLE001 - chat keeps what is already bound
            logger.warning("chat: could not bind discovered extensions' skills: %s", e)
    return registry


def _skill_context(registry):
    """A headless SkillContext, anchored at the user state dir like MCP dispatch, on the chat
    surface and as the person the turn acts for."""
    return _chat_skill_context(registry, log=logger)


def _scan_skill_tools() -> dict[str, ToolDef]:
    """Project the configured namespaces' capabilities into chat ToolDefs."""
    namespaces = _skill_namespaces()
    if not namespaces:
        return {}
    try:
        registry = _skill_registry()
    except Exception as e:
        logger.debug("Skill registry unavailable: %s", e)
        return {}
    from ..skill_tools import skills_to_tool_definitions

    if any(ns in NODE_DATA_NAMESPACES for ns in namespaces) and not _offer_node_data_tools():
        logger.info(
            "chat: no node database here, so %s tools are not offered "
            "(set %s = always to offer them)",
            ", ".join(NODE_DATA_NAMESPACES),
            LOCAL_DATA_TOOLS_SETTING,
        )
        namespaces = [ns for ns in namespaces if ns not in NODE_DATA_NAMESPACES]
    tools: dict[str, ToolDef] = {}
    for namespace in namespaces:
        for tool_def in skills_to_tool_definitions(registry, namespace=namespace):
            tools[tool_def.name] = tool_def
    return tools


#: The setup verbs every chat offers, so "check my setup", "am I connected to the site?" and "is
#: there a newer version?" are answered by the verb that knows, not from the model's memory. They are
#: the one exception to "nothing is exposed until ``chat.tool_namespaces`` names it": a person asking
#: for help with their own install should not first have to configure chat. They live in a registry of
#: their own, so they never appear as available skill namespaces. The one that changes something
#: (``update.apply``) is a WRITE and goes through the approval gate. ``chat.setup_verbs = false``
#: withholds them all.
SETUP_NAMESPACES = ("doctor", "binding", "update")
SETUP_VERBS_SETTING = "chat.setup_verbs"
TOOL_SOURCE_SETUP = "setup"

_SETUP_REGISTRY = None


def _setup_verbs_on() -> bool:
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        value = SettingsStore().get(SETUP_VERBS_SETTING, True)
    except Exception:  # noqa: BLE001 - no settings means the default
        return True
    if isinstance(value, str):
        return value.strip().lower() not in {"0", "false", "no", "off"}
    return bool(value)


def _setup_registry():
    """A registry holding only the setup verbs. One missing extension costs only its verbs."""
    global _SETUP_REGISTRY
    if _SETUP_REGISTRY is None:
        from importlib import import_module

        from axiom.infra.skills import SkillRegistry

        registry = SkillRegistry()
        try:
            import_module("axiom.extensions.builtins.install_health.skills").bind(registry)
        except Exception as exc:  # noqa: BLE001 - chat still runs without its setup verbs
            logger.debug("setup verbs unavailable (%s)", exc)
        _SETUP_REGISTRY = registry
    return _SETUP_REGISTRY


def _setup_tools() -> dict[str, ToolDef]:
    """The setup verbs as chat tools, unless ``chat.setup_verbs`` is off."""
    if not _setup_verbs_on():
        return {}
    from ..skill_tools import skills_to_tool_definitions

    tools: dict[str, ToolDef] = {}
    registry = _setup_registry()
    for namespace in SETUP_NAMESPACES:
        for tool_def in skills_to_tool_definitions(registry, namespace=namespace):
            tool_def.source = TOOL_SOURCE_SETUP
            tools[tool_def.name] = tool_def
    return tools


def _execute_skill_tool(name: str, params: dict[str, Any], registry=None) -> dict[str, Any]:
    """Dispatch a projected capability through SkillRegistry.invoke.

    Same shape MCP dispatch returns, so a capability answers identically
    whichever surface called it.
    """
    from axiom.infra import skill_chain
    from axiom.infra.capability_projection import undeclared_params
    from axiom.infra.skill_declarations import APPROVAL_PARAM

    from ..skill_tools import tool_to_skill_name

    capability = tool_to_skill_name(name)
    try:
        registry = registry if registry is not None else _skill_registry()
        spec = registry.spec(capability)
        # The reserved chaining argument is bookkeeping, not a parameter.
        params, chain = skill_chain.split_chain_arg(params)
        # An argument the capability does not take is refused, never dropped.
        # Dropped, it runs anyway and answers a different question from the
        # one asked, and the answer looks entirely correct. The model is told
        # what it got wrong so the next call can be right.
        if spec is not None:
            checked = params
            if spec.effective_risk == "destructive":
                checked = {k: v for k, v in params.items() if k != APPROVAL_PARAM}
            stray = undeclared_params(spec, checked)
            if stray:
                named = ", ".join(repr(s) for s in stray)
                return {
                    "ok": False,
                    "value": None,
                    "errors": [f"{capability} does not take {named}"],
                    "actions_taken": [],
                }
        # Chat reaches the registry beneath the gateway (the decision was made
        # upstream), so the chaining wrapper is applied here directly: the same
        # preconditions, plan gate and envelope every other surface gets.
        ctx = _skill_context(registry)
        prepared = skill_chain.prepare(registry, capability, params, ctx, surface="chat", chain=chain)
        if prepared.refusal is not None:
            result = prepared.refusal
        else:
            run_params = params
            if prepared.claimed is not None:
                run_params = {k: v for k, v in params.items() if k != APPROVAL_PARAM}
            result = registry.invoke(capability, run_params, prepared.ctx)
            result = skill_chain.finish(registry, capability, result, prepared, surface="chat")
    except Exception as e:
        return {"error": f"Capability {capability} failed: {e}"}
    payload = {
        "ok": result.ok,
        "value": result.value,
        "errors": list(result.errors),
        "actions_taken": list(result.actions_taken),
    }
    # A capability that offers the page something (a draft card, dual drive) puts it in its value;
    # the turn keeps what it offered, and the web renderer sends each as a ui_command frame.
    from ..view_drive import ACTIVE_SCOPE, offered_commands

    scope = ACTIVE_SCOPE.get()
    for command in offered_commands(result.value if result.ok else None):
        if scope is not None:
            scope.ui_commands.append(command)
    envelope = result.chain_envelope()
    if envelope is not None:
        payload["chain"] = envelope
    return payload


TOOL_SOURCE_BUILTIN = "builtin"
TOOL_SOURCE_CHAT_EXT = "tools_ext"
TOOL_SOURCE_MANIFEST = "manifest"
TOOL_SOURCE_EXTENSION = "extension"
TOOL_SOURCE_SKILL = "skill"


def _stamp(tools: Iterable[ToolDef], source: str) -> None:
    for tool_def in tools:
        tool_def.source = source


def get_all_tools() -> dict[str, ToolDef]:
    """Return built-in + core extension + user extension + scoped capability tools.

    Called each turn. Capability tools never shadow an existing name.
    """
    all_tools = dict(BUILTIN_TOOLS)
    _stamp(all_tools.values(), TOOL_SOURCE_BUILTIN)
    chat_ext = _scan_extensions()
    _stamp(chat_ext.values(), TOOL_SOURCE_CHAT_EXT)
    all_tools.update(chat_ext)
    # Manifest-declared tools come after the built-ins and the tools_ext
    # scan, and never shadow either: an installed extension must not be able
    # to redefine `write_file` by naming it.
    try:
        declared = _scan_manifest_tools(taken=set(all_tools))
        _stamp(declared.values(), TOOL_SOURCE_MANIFEST)
        all_tools.update(declared)
    except Exception as exc:  # noqa: BLE001
        logger.debug("manifest tools: skipped (%s)", exc)
    # Scan user-space extensions (from .neut/extensions/ and ~/.neut/extensions/)
    try:
        from axiom.extensions.discovery import discover_and_load_chat_tools

        for tool_def in discover_and_load_chat_tools():
            tool_def.source = TOOL_SOURCE_EXTENSION
            all_tools[tool_def.name] = tool_def
    except Exception as e:
        logger.debug("User extension scan skipped: %s", e)
    for name, tool_def in _scan_skill_tools().items():
        if name in all_tools:
            logger.warning("Capability tool %s not exposed: name already taken", name)
            continue
        tool_def.source = TOOL_SOURCE_SKILL
        all_tools[name] = tool_def
    # The setup verbs (doctor, binding status, update) are offered whatever is configured.
    for name, tool_def in _setup_tools().items():
        if name not in all_tools:
            all_tools[name] = tool_def
    # Bound to a site node: the node's data reads and the site's promoted kit verbs, whatever
    # chat.tool_namespaces says. They are the only way this install reads a measurement, and
    # without them a data question is answered from the model's memory.
    for name, tool_def in _bound_tools().items():
        if name in all_tools and all_tools[name].source != TOOL_SOURCE_SKILL:
            logger.warning("Bound data tool %s not exposed: name already taken", name)
            continue
        all_tools[name] = tool_def
    # A node holding its own gold: the same served reads, answered here, whatever
    # chat.tool_namespaces says. Without them a chart question had no data to draw.
    for name, tool_def in _local_data_tools().items():
        if name not in all_tools:
            all_tools[name] = tool_def
    # Not bound: each promoted kit verb the reader may run, as a tool of its own name, the same
    # function a bound install uses. Without them an unbound node offered only the generic pair.
    for name, tool_def in _promoted_verb_tools().items():
        if name in all_tools:
            logger.warning("Promoted verb %s not exposed as a tool: name already taken", name)
            continue
        all_tools[name] = tool_def
    return all_tools


TOOL_SOURCE_NODE_DATA = "node-data"


def _local_data_tools() -> dict[str, ToolDef]:
    """The served data reads, answered by this node, when it holds the medallion and is not bound.

    The same read set a bound install asks its node for (``bound_tools.served_read_tools``), offered
    only where the existing checks say it can answer: this install holds the medallion (or runs on
    labelled sample data), and its database answers (``chat.local_data_tools``, default ``auto``).
    Never raises.
    """
    try:
        from axiom.extensions.builtins.data_platform.read_target import holds_medallion
        from axiom.infra.serving_mode import resolve_mode

        mode = resolve_mode()
        if mode.bound or not (mode.test_data or holds_medallion()):
            return {}
        if not _offer_node_data_tools():
            return {}
        from ..bound_tools import served_read_tools

        return {
            name: tool
            for name, (tool, _capability) in served_read_tools("", TOOL_SOURCE_NODE_DATA).items()
        }
    except Exception as e:  # noqa: BLE001 - a tool list never fails a turn
        logger.debug("node data tools unavailable: %s", e)
        return {}


def _promoted_verb_tools() -> dict[str, ToolDef]:
    """The reader's promoted kit verbs as tools on a node that is not bound. Never raises.

    Built by ``promoted_verbs.promoted_verb_tools`` (one function for every node); offered where
    this node's database answers (``chat.local_data_tools``), since the kit registry lives there,
    and held to the reader's credential by ``data.kit_verbs``.
    """
    try:
        from axiom.infra.serving_mode import resolve_mode

        if resolve_mode().bound or not _offer_node_data_tools():
            return {}
        from ..promoted_verbs import TOOL_SOURCE_KIT_VERB, promoted_verb_tools

        return {name: tool for name, (tool, _verb) in promoted_verb_tools(TOOL_SOURCE_KIT_VERB).items()}
    except Exception as e:  # noqa: BLE001 - a tool list never fails a turn
        logger.debug("promoted verb tools unavailable: %s", e)
        return {}


def _bound_tools() -> dict[str, ToolDef]:
    try:
        from ..bound_tools import bound_tools

        found = bound_tools()
    except Exception as e:  # noqa: BLE001 - a tool list never fails a turn
        logger.debug("bound data tools unavailable: %s", e)
        return {}
    return dict(found.tools) if found is not None else {}


# ---------------------------------------------------------------------------
# Tool definitions in OpenAI format
# ---------------------------------------------------------------------------


def get_tool_definitions(all_tools: dict[str, ToolDef] | None = None) -> list[dict[str, Any]]:
    """Return tool definitions in OpenAI function-calling format.

    ``all_tools`` lets a caller that already holds this turn's table (from
    :func:`get_all_tools`) project it without a second scan.
    """
    if all_tools is None:
        all_tools = get_all_tools()
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            },
        }
        for t in all_tools.values()
    ]


# ---------------------------------------------------------------------------
# Tool execution
# ---------------------------------------------------------------------------


def execute_tool(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Execute a tool by name and return the result, noting its tier for the route (ADR-20261202-2240 D4)."""
    result = _execute_tool(name, params)
    try:
        from axiom.llm import tool_tiers

        declared = None
        if tool_tiers.declared_tier(name) is None:  # only an unruled tool needs its ToolDef read
            declared = getattr(get_all_tools().get(name), "returns_tier", "") or None
        tool_tiers.note_result(name, result, declared=declared)
    except Exception:  # noqa: BLE001 - noting never breaks a tool call; labelled content stays labelled
        logger.warning("could not note tool %r's result tier for routing", name, exc_info=True)
    return result


def _execute_tool(name: str, params: dict[str, Any]) -> dict[str, Any]:
    """Execute a tool by name and return the result.

    Checks extension tools first, then falls back to built-in handlers.
    """
    # Check core extension tools (tools_ext/)
    ext_tools = _scan_extensions()
    if name in ext_tools:
        mod_name = None
        for info in pkgutil.iter_modules([str(_EXT_DIR)]):
            mod = sys.modules.get(f"axiom.extensions.builtins.chat.tools_ext.{info.name}")
            if mod and any(t.name == name for t in getattr(mod, "TOOLS", [])):
                mod_name = f"axiom.extensions.builtins.chat.tools_ext.{info.name}"
                break

        if mod_name and mod_name in sys.modules:
            mod = sys.modules[mod_name]
            handler = getattr(mod, "execute", None)
            if handler:
                try:
                    return handler(name, params)
                except Exception as e:
                    return {"error": f"Extension tool {name} failed: {e}"}

    # Check user-space extension tools
    try:
        from axiom.extensions.discovery import execute_extension_tool

        result = execute_extension_tool(name, params)
        if result is not None:
            return result
    except Exception as e:
        logger.debug("User extension execution skipped: %s", e)

    # The web app's ui_* tools: validated against the turn's view, then sent to the page
    from ..view_drive import execute as _execute_view
    from ..view_drive import is_ui_tool

    if is_ui_tool(name):
        return _execute_view(name, params)

    # The bound node's data tools: answered by the node through the binding
    if name in _bound_tools():
        from ..bound_tools import execute as _execute_bound

        result = _execute_bound(name, params)
        if result is not None:
            return result

    # Registered capabilities projected behind the configured namespaces, and the node's own
    # served data reads (offered without a namespace where this node holds its gold)
    if name in _scan_skill_tools() or name in _local_data_tools():
        return _execute_skill_tool(name, params)

    # The reader's promoted kit verbs, on a node that is not bound
    if name in _promoted_verb_tools():
        from ..promoted_verbs import execute as _execute_promoted

        result = _execute_promoted(name, params)
        if result is not None:
            return result

    # The setup verbs, offered to every chat
    if name in _setup_tools():
        return _execute_skill_tool(name, params, registry=_setup_registry())

    # Built-in tool handlers (lazy imports)
    if name == "query_docs":
        from axiom.extensions.builtins.publishing.engine import PublisherEngine

        engine = PublisherEngine()
        source = Path(params["file"]) if params.get("file") else None
        docs = engine.status(source)
        return {
            "documents": [
                {
                    "doc_id": d.doc_id,
                    "status": d.status,
                    "version": d.published.version
                    if d.published
                    else (d.active_draft.version if d.active_draft else ""),
                }
                for d in docs
            ]
        }

    elif name == "signal_status":
        from axiom.extensions.builtins.signals.cli import (
            DRAFTS_DIR,
            INBOX_PROCESSED,
            INBOX_RAW,
        )

        counts: dict[str, int] = {}
        if INBOX_RAW.exists():
            for child in INBOX_RAW.iterdir():
                if child.is_dir():
                    n = sum(1 for f in child.rglob("*") if f.is_file() and f.name != ".gitkeep")
                    if n:
                        counts[child.name] = n
                elif child.is_file() and child.name != ".gitkeep":
                    counts["root"] = counts.get("root", 0) + 1
        processed = 0
        if INBOX_PROCESSED.exists():
            processed = sum(
                1 for f in INBOX_PROCESSED.rglob("*") if f.is_file() and f.name != ".gitkeep"
            )
        drafts = 0
        if DRAFTS_DIR.exists():
            drafts = len(list(DRAFTS_DIR.glob("changelog_*.md")))
        return {"inbox_raw": counts, "processed": processed, "drafts": drafts}

    elif name == "list_providers":
        from axiom.extensions.builtins.publishing.engine import PublisherEngine

        engine = PublisherEngine()
        return engine.list_providers()

    elif name == "doc_check_links":
        from axiom.extensions.builtins.publishing.engine import PublisherEngine

        engine = PublisherEngine()
        return engine.check_links()

    elif name == "doc_diff":
        from axiom.extensions.builtins.publishing.engine import PublisherEngine

        engine = PublisherEngine()
        return {"changed": engine.diff()}

    elif name == "discover_verbs":
        from ..verb_index import DEFAULT_LIMIT, build_verb_index, describe, search_verbs

        query = str(params.get("query", "") or "").strip()
        if not query:
            return {"error": "discover_verbs needs a non-empty query."}
        try:
            limit = int(params.get("limit") or DEFAULT_LIMIT)
        except (TypeError, ValueError):
            limit = DEFAULT_LIMIT
        try:
            registry = _skill_registry()
        except Exception as e:
            logger.debug("Skill registry unavailable for verb discovery: %s", e)
            registry = None
        namespaces = _skill_namespaces()
        index = build_verb_index(registry=registry)
        return {
            "query": query,
            "matches": [describe(e, namespaces) for e in search_verbs(index, query, limit=limit)],
            "loaded_namespaces": list(namespaces),
        }

    elif name == "plane_status":
        from dataclasses import asdict

        from ..planes import plane_report

        return {"planes": [asdict(p) for p in plane_report()]}

    elif name == "doc_generate":
        from axiom.extensions.builtins.publishing.engine import PublisherEngine

        engine = PublisherEngine()
        source = Path(params["source"])
        output = engine.generate(source)
        return {"output": str(output), "exists": output.exists()}

    elif name == "doc_publish":
        from axiom.extensions.builtins.publishing.engine import PublisherEngine

        engine = PublisherEngine()
        source = Path(params["source"])
        record = engine.publish(
            source,
            storage_override=params.get("storage"),
            draft=params.get("draft", False),
        )
        if record:
            return record.to_dict()
        return {"error": "Publishing blocked by branch policy or dirty state."}

    elif name == "signal_ingest":
        import argparse as _argparse

        from axiom.extensions.builtins.signals.cli import cmd_ingest

        source = params.get("source", "all")
        ingest_args = _argparse.Namespace(
            source=source, file=None, reprocess_from=None, correct=False
        )
        try:
            cmd_ingest(ingest_args)
            return {"message": f"Ingestion complete for source={source}.", "source": source}
        except Exception as e:
            return {"error": f"Ingestion failed: {e}", "source": source}

    elif name == "write_file":
        file_path = Path(params["file_path"])
        if not file_path.is_absolute():
            from axiom import REPO_ROOT

            file_path = REPO_ROOT / file_path
        # Pre-image + action-ledger record when a chat turn is open (checkpoints.py); a refusal means
        # the file was NOT written.
        from .. import checkpoints

        extra = checkpoints.write_text(file_path, params["content"], tool="write_file")
        if "error" in extra:
            return extra
        return {
            "message": f"Wrote {len(params['content'])} chars to {file_path}",
            "path": str(file_path),
            **extra,
        }

    elif name == "write_inbox_note":
        from datetime import datetime

        from axiom.extensions.builtins.signals.cli import INBOX_RAW

        ts = datetime.now(UTC).strftime("%Y-%m-%d_%H%M%S")
        from .. import checkpoints

        dest = INBOX_RAW / f"note_{ts}.md"
        extra = checkpoints.write_text(
            dest, f"# Note — {ts}\n\n{params['text']}\n", tool="write_inbox_note"
        )
        if "error" in extra:
            return extra
        return {"message": f"Note saved as {dest.name}", "path": str(dest), **extra}

    # Tools an extension declared in its manifest. They are offered to the
    # model by get_all_tools(), so they must be callable here too: before this
    # branch existed every one of them — the platform's own `node_describe`
    # included — was offered, chosen, and answered "Unknown tool".
    manifest_tools = _scan_manifest_tools(taken=set(BUILTIN_TOOLS))
    declared = manifest_tools.get(name)
    if declared is not None and declared.handler is not None:
        try:
            return declared.handler(**(params or {}))
        except Exception as e:  # noqa: BLE001 - a tool failure is a result, not a crash
            return {"error": f"Tool {name} failed: {e}"}

    return {"error": unknown_tool_message(name, get_all_tools())}


def unknown_tool_message(name: str, offered: dict[str, ToolDef] | None = None) -> str:
    """The answer to a call for a tool nobody registered.

    Small local models invent plausible names. "Unknown tool: x" tells them
    nothing; naming the closest registered tools lets the next round recover
    without the user ever seeing the miss.
    """
    import difflib

    names = sorted(offered or {})
    close = difflib.get_close_matches(name, names, n=3, cutoff=0.5)
    hint = f" Did you mean: {', '.join(close)}?" if close else ""
    return (
        f"Unknown tool: {name}. It is not one of the tools offered in this "
        f"conversation; call only tools listed in your tool definitions.{hint}"
    )
