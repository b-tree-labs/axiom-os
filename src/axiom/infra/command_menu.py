# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""How a contributed command says it appears in the chat "/" menu. One convention, two sources.

A promoted data-kit verb declares it in an optional ``[menu]`` table of its TOML; an extension's
skill declares the same mapping as ``SkillSpec.menu``. Both are read here, so the menu, the
checks and the catalog never disagree about what a key means:

``label``
    The menu's title, one line. Default: the first sentence of the description.
``group``
    The heading the command is listed under, one line. Default: the source's own (the verb's
    site, the skill's namespace).
``example``
    One example, a one-line table ``{ title = "...", params = { name = value } }`` naming only
    parameters the command declares. It is the spec's ``CommandExample``
    (spec-chat-command-catalog-and-predicted-cards.md, "Examples").

Every key is optional and a command with no menu is listed with the defaults.

A menu decides how a command is shown, never who may run it. A command that a signed-in web
reader may run declares that in its own ``allowed_principals`` with :func:`web_reader_principals`,
and GUARD still decides each listing and each call.

Names. Every command is listed under its short name (a skill's part after the dot, a verb's own
name) unless another command has it too. The platform's commands always keep theirs: the chat
registry's commands and aliases, and the names pinned in ``reserved_commands.toml`` beside this
module (the one copy of that list). A contributed command that collides with one is listed only
under its namespaced form (``/<extension>:<name>``, ``/<site>:<name>``). Below those, a platform
skill keeps its short name over a contributed one; two commands of the same rank share none, so
both are listed namespaced and the short name runs nothing, unless an operator chose which one
holds it (the ``chat.commands.prefer.<name>`` setting; never for a platform name).
:func:`listed_names` is that rule, and the catalog, ``axi ext lint``, ``kit-check`` and the node
check all call it.

Every command's canonical name is its namespaced form (``/<namespace>:<name>``, the namespace
being the extension's name or the kit's tenant, never typed by the author), except a platform
command's, which is its own short name. The canonical name always runs and is what a result
records; the short name is an alias the catalog grants per viewer.
"""

from __future__ import annotations

import functools
import re
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

#: The keys a menu may carry.
MENU_KEYS = ("label", "group", "example")
LABEL_MAX = 60
GROUP_MAX = 40
#: What a fix line says to look at.
DOC_POINTER = "see the [menu] convention in the kit's AGENTS.md"
#: A skill is listed in the menu when it is a read declaring one of these surfaces.
MENU_SURFACES = frozenset({"agent_tool", "mcp"})
#: The data file holding the pinned reserved names.
RESERVED_FILE = Path(__file__).with_name("reserved_commands.toml")
#: Who a command belongs to, highest first: a platform command (reserved name), a platform skill,
#: a contributed command (a kit verb, an extension's skill).
TIER_RESERVED, TIER_PLATFORM, TIER_CONTRIBUTED = 0, 1, 2
#: Between a namespace and a command's own name (``/acme:latest``). One constant, so the
#: separator can change in one place.
NAMESPACE_SEP = ":"
#: Joins words within a command's own name (``acme-latest``, the rename the checks suggest).
WORD_SEP = "-"
#: ``<PREFER_SETTING>.<name> = "<namespace>:<name>"``: which contributor holds a shared short name.
PREFER_SETTING = "chat.commands.prefer"


def _one_line(value: Any, most: int) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\n" not in value and len(value) <= most


def menu_problems(menu: Any, declared_params: Iterable[str]) -> list[str]:
    """What is wrong with ``menu``, each saying which key and how to fix it; empty when valid."""
    if menu is None or menu == {}:
        return []
    if not isinstance(menu, Mapping):
        return [f"[menu] must be a table with {', '.join(MENU_KEYS)} ({DOC_POINTER})"]
    problems: list[str] = []
    for key in menu:
        if key not in MENU_KEYS:
            problems.append(f"menu.{key} is not a menu key; use {', '.join(MENU_KEYS)} ({DOC_POINTER})")
    if "label" in menu and not _one_line(menu["label"], LABEL_MAX):
        problems.append(f"menu.label must be one line of text, at most {LABEL_MAX} characters "
                        "(the title the menu shows)")
    if "group" in menu and not _one_line(menu["group"], GROUP_MAX):
        problems.append(f"menu.group must be one line of text, at most {GROUP_MAX} characters "
                        "(the heading the command is listed under)")
    if "example" in menu:
        example = menu["example"]
        if not isinstance(example, Mapping):
            problems.append('menu.example must be a table: example = { title = "...", params = { ... } }')
        else:
            if not _one_line(example.get("title"), LABEL_MAX):
                problems.append(f"menu.example.title must be one line of text, at most {LABEL_MAX} characters")
            params = example.get("params", {})
            if not isinstance(params, Mapping):
                problems.append("menu.example.params must be a table of parameter = value")
            else:
                known = set(declared_params)
                for name in params:
                    if name not in known:
                        problems.append(
                            f"menu.example.params names {name}, which is not a declared parameter "
                            f"({', '.join(sorted(known)) or 'none declared'}); declare it or drop it")
    return problems


def web_reader_principals() -> tuple[str, ...]:
    """The identity-gate patterns for a read any signed-in reader may run: the owner, and a gate session.

    A browser that signed in at the gate acts as ``@<name>:<context>`` (``session_handle``; the
    context is ``gate`` unless ``AXIOM_GATE_PRINCIPAL_CONTEXT`` names another), so the pattern is
    derived from that one derivation rather than written out. Declare it only on a read: what the
    reader may see is still held to their site by the read itself, and GUARD decides each call.
    """
    try:
        from axiom.extensions.builtins.http.authz_hook import session_handle

        context = session_handle("reader").split(":", 1)[1]
    except Exception:  # noqa: BLE001 - no http extension: the gate's default context
        context = "gate"
    return ("@*:local", f"@*:{context}")


def first_sentence(text: str) -> str:
    text = " ".join(str(text or "").split())
    match = re.match(r"(.+?[.!?])(\s|$)", text)
    return (match.group(1) if match else text).rstrip(".")


def presentation(menu: Mapping[str, Any] | None, *, description: str,
                 default_group: str) -> tuple[str, str, list[dict[str, Any]]]:
    """``(title, group, examples)`` for the catalog, from a valid menu and the defaults."""
    menu = menu if isinstance(menu, Mapping) else {}
    title = str(menu.get("label") or "").strip() or first_sentence(description)
    group = str(menu.get("group") or "").strip() or default_group
    examples: list[dict[str, Any]] = []
    example = menu.get("example")
    if isinstance(example, Mapping) and example.get("title"):
        examples.append({"title": str(example["title"]), "params": dict(example.get("params") or {})})
    return title, group, examples


# ---- names ------------------------------------------------------------------------------------


@functools.lru_cache(maxsize=1)
def pinned_reserved_names() -> frozenset[str]:
    """The names ``reserved_commands.toml`` pins, without the slash."""
    with RESERVED_FILE.open("rb") as fh:
        doc = tomllib.load(fh)
    return frozenset(str(n).strip().lstrip("/").lower() for n in doc.get("names", ()) if str(n).strip())


def reserved_command_names() -> frozenset[str]:
    """Every name only the platform may hold: the pinned ones and the chat registry's names and aliases."""
    names = set(pinned_reserved_names())
    try:
        from axiom.extensions.builtins.chat.builtin_commands import ensure_loaded
        from axiom.extensions.builtins.chat.command_registry import REGISTRY

        ensure_loaded()
        names.update(n.lstrip("/").lower() for n in REGISTRY.names())
    except Exception:  # noqa: BLE001 - no chat extension: the pinned names still hold
        pass
    return frozenset(names)


def reserved_name_problem(name: str) -> str:
    """What is wrong with a contributed command called ``name``, or empty when it may have it."""
    if str(name).strip().lstrip("/").lower() in reserved_command_names():
        return f"`{name}` is a platform command; choose another name"
    return ""


def is_platform_code(fn: Any) -> bool:
    """Whether a skill's function is the platform's own (shipped in ``axiom``), not a contributor's."""
    if isinstance(fn, str):
        module = fn.partition(":")[0]
    else:
        module = getattr(getattr(fn, "func", fn), "__module__", "") or ""
    return module.startswith("axiom.") and ".tests." not in f"{module}."


def listed_in_menu(spec: Any) -> bool:
    """Whether a skill is listed in the chat "/" menu: a read on the agent or MCP surface."""
    return spec.effective_risk == "read" and bool(MENU_SURFACES & set(spec.surfaces or ()))


def _split(owner: str) -> tuple[str, str]:
    """``(namespace, own name)`` of an owner id (``data.latest``, ``site-a:latest``)."""
    cut = min((i for i in (owner.find("."), owner.find(NAMESPACE_SEP)) if i >= 0), default=-1)
    return (owner[:cut], owner[cut + 1:]) if cut >= 0 else ("", owner)


def namespace_of(owner: str) -> str:
    """The namespace an owner id declares (the extension's name, the kit's tenant)."""
    return _split(owner)[0]


def namespaced(owner: str) -> str:
    """The namespaced form of an owner (``data.latest`` -> ``data:latest``; ``site:verb`` stays)."""
    ns, own = _split(owner)
    return f"{ns}{NAMESPACE_SEP}{own}" if ns else own


def suggested_name(owner: str) -> str:
    """The rename the checks suggest for a contributed command: ``<namespace>-<name>``."""
    ns, own = _split(owner)
    return f"{ns}{WORD_SEP}{own}" if ns else own


def rename_fix(short: str, owner: str, where: str) -> str:
    """The author-side fix line: ``rename `latest` to `acme-latest` in <where>``."""
    return f"rename `{short}` to `{suggested_name(owner)}` in {where}"


def _cli() -> str:
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name
    except Exception:  # noqa: BLE001
        return "axi"


def prefer_command(short: str, owner: str) -> str:
    """The exact command an operator runs to let ``owner`` hold ``short`` (the settings skill)."""
    return f"{_cli()} settings set {PREFER_SETTING}.{short} {namespaced(owner)}"


def preferred(short: str) -> str:
    """The namespaced form an operator chose to hold ``short``, or empty."""
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        value = SettingsStore().get(f"{PREFER_SETTING}.{short}")
    except Exception:  # noqa: BLE001 - no settings: nobody chose
        return ""
    return str(value or "").strip().lstrip("/")


def _keeper(short: str, members: Sequence[tuple[str, str, int]], reserved: frozenset[str]) -> str | None:
    """The owner that keeps ``short`` among the ``(short, owner, tier)`` entries sharing it, or None."""
    if short.lower() in reserved:
        keepers = [m for m in members if m[2] == TIER_RESERVED]
    else:
        top = min(m[2] for m in members)
        keepers = [m for m in members if m[2] == top]
        if len(keepers) > 1 and top == TIER_CONTRIBUTED:
            # Only contributors want it: the operator may have chosen one (never a platform name).
            chosen = preferred(short)
            keepers = [m for m in keepers if chosen in (namespaced(m[1]), m[1])] if chosen else keepers
    return keepers[0][1] if len(keepers) == 1 else None


def listed_names(entries: Sequence[tuple[str, str, int]]) -> list[str]:
    """The name (no slash) each ``(short, owner, tier)`` entry is listed under, in order.

    The platform's commands keep their short names; a contributed command that collides with one,
    or with a platform skill, is listed namespaced; commands of the same rank sharing a name are
    all listed namespaced.
    """
    reserved = reserved_command_names()
    groups: dict[str, list[tuple[str, str, int]]] = {}
    for entry in entries:
        groups.setdefault(entry[0].lower(), []).append(entry)
    out: list[str] = []
    for short, owner, _tier in entries:
        keeper = _keeper(short, groups[short.lower()], reserved)
        out.append(short if keeper == owner else namespaced(owner))
    return out


def where_to_rename(owner: str) -> str:
    """Where a contributed command's name is declared, said from the node (no file at hand)."""
    ns, own = _split(owner)
    if "." not in owner:  # a kit verb's owner is <tenant><sep><verb>; a skill's is <ext>.<name>
        return f"{ns}'s data kit (the verb file under verbs/ that says name = \"{own}\")"
    return f"{ns}'s SkillSpec and its axiom-extension.toml"


def collisions(entries: Sequence[tuple[str, str, int]]) -> list[dict[str, Any]]:
    """Each short name more than one entry wants, or a contributor wants and the platform reserves.

    ``{"name": "/short", "keeps": owner or None, "owners": {owner: "/listed name"},
    "fixes": {owner: "rename ..."}, "prefer": {owner: "<cli> settings set ..."}}``, by name.
    ``fixes`` names each contributed command that does not hold the name; ``prefer`` is offered
    only when contributors alone want it (a platform name is never choosable).
    """
    reserved = reserved_command_names()
    names = listed_names(entries)
    groups: dict[str, list[tuple[tuple[str, str, int], str]]] = {}
    for entry, listed in zip(entries, names, strict=True):
        groups.setdefault(entry[0].lower(), []).append((entry, listed))
    out: list[dict[str, Any]] = []
    for short, members in sorted(groups.items()):
        contested = len(members) > 1 or (short in reserved and members[0][0][2] != TIER_RESERVED)
        if not contested:
            continue
        keeper = _keeper(short, [m for m, _ in members], reserved)
        fixes = {e[1]: rename_fix(e[0], e[1], where_to_rename(e[1]))
                 for e, _ in members if e[2] == TIER_CONTRIBUTED and e[1] != keeper}
        choosable = short not in reserved and all(e[2] == TIER_CONTRIBUTED for e, _ in members)
        prefer = {e[1]: prefer_command(e[0], e[1]) for e, _ in members} if choosable else {}
        out.append({"name": f"/{short}", "keeps": keeper,
                    "owners": {entry[1]: f"/{listed}" for entry, listed in members},
                    "fixes": fixes, "prefer": prefer})
    return out


def known_command_owners() -> list[tuple[str, str, int]]:
    """``(short, owner, tier)`` for every skill this install lists in the chat menu.

    What an author's command is compared with at ``axi ext lint`` and ``kit-check`` time: the
    platform's skills and the installed extensions' (the chat's own skill registry). Another site's
    kit verbs live on a node, so the node check (``doctor``) is where those collisions are listed.
    Empty when the registry cannot be read.
    """
    try:
        from axiom.extensions.builtins.chat.tools import _skill_registry

        registry = _skill_registry()
    except Exception:  # noqa: BLE001 - nothing known: no warning, never a crash
        return []
    out: list[tuple[str, str, int]] = []
    for capability, spec in sorted(registry.specs().items()):
        if not listed_in_menu(spec):
            continue
        short = capability.partition(".")[2] or capability
        out.append((short, capability, TIER_PLATFORM if is_platform_code(spec.fn) else TIER_CONTRIBUTED))
    return out


def collision_note(short: str, owner: str, tier: int = TIER_CONTRIBUTED,
                   known: Sequence[tuple[str, str, int]] | None = None) -> str:
    """For an author: which other command has ``short`` and the names people will see; empty when none."""
    others = [k for k in (known if known is not None else known_command_owners())
              if k[0].lower() == short.lower() and k[1] != owner]
    if not others:
        return ""
    entries = [(short, owner, tier), *others]
    shown = [f"/{name}" for name in listed_names(entries)]
    seen = ", ".join([f"{shown[0]} (yours)", *(f"{s} ({e[1]})" for s, e in zip(shown[1:], others, strict=True))])
    who = ", ".join(e[1] for e in others)
    return f"`{short}` is also the name of {who}; people will see {seen}"


__all__ = [
    "DOC_POINTER",
    "MENU_KEYS",
    "MENU_SURFACES",
    "NAMESPACE_SEP",
    "PREFER_SETTING",
    "WORD_SEP",
    "RESERVED_FILE",
    "TIER_CONTRIBUTED",
    "TIER_PLATFORM",
    "TIER_RESERVED",
    "collision_note",
    "collisions",
    "first_sentence",
    "is_platform_code",
    "known_command_owners",
    "listed_in_menu",
    "listed_names",
    "menu_problems",
    "namespace_of",
    "namespaced",
    "pinned_reserved_names",
    "prefer_command",
    "preferred",
    "presentation",
    "reserved_command_names",
    "rename_fix",
    "reserved_name_problem",
    "suggested_name",
    "web_reader_principals",
    "where_to_rename",
]
