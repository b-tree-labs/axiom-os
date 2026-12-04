# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What this node is for, and therefore what it shows (ADR-164).

A node declares the functions it performs. Until it does, it is a general
install and shows everything, which is what every existing install expects.
Once it does, the command line shows the commands those functions own plus the
few every node needs to look after itself, background agents stay off, and the
rest is one ``features enable`` away. Nothing is uninstalled: hiding is a
statement about the surface, so turning a feature on later needs no reinstall.

The declaration lives in a small file in the node's state directory::

    [node]
    role = "collector"                       # a label people read
    functions = ["acquire", "transmit"]      # ADR-164 vocabulary
    features = ["chat"]                      # turned on later, by name
    off = ["example-ext"]                    # an optional extension switched off
    agents = "none"                          # the site's agent policy (below)
    maintenance = "requests"                 # remote maintenance (ADR-183)

    [settings]                               # free-form, for the role's owner
    config = "/srv/site/site.toml"

    [dependencies.model-server]              # what this node's units wait for
    http = "http://127.0.0.1:11434/api/tags" # (axiom.infra.readiness)

Products define named roles (a preset function set) through the
``axiom.node_roles`` entry-point group; this module only knows the vocabulary.
A command says which functions own it with ``functions = [...]`` on its
``[[extension.provides]]`` ``cmd`` entry. A command no function owns is hidden
on a confined node and can be enabled by its own name.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

#: The ADR-164 vocabulary. Consumer layers fill these in; they do not add to it.
#: The last two were added by ADR-297 D6 and are opt-in (``OPT_IN_FUNCTIONS``).
FUNCTIONS: tuple[str, ...] = (
    "acquire",
    "transmit",
    "control",
    "ingest",
    "data_platform",
    "front_end",
    "assistant",
    "capacity",
    "intake",
)

#: Functions a node has only when it declares them, each with the one line a
#: person reads. A general install (no declared functions) shows everything
#: else; it never has these. This mapping is the one place that decides it.
OPT_IN_FUNCTIONS: Mapping[str, str] = {
    "capacity": "accepts hosted work under a declared cap",
    "intake": "runs intake adapters and admission for a pool",
}

#: The functions of a node that reads from or commands equipment.
EQUIPMENT_FUNCTIONS: frozenset[str] = frozenset({"acquire", "control"})

#: Functions a node with an equipment function may never hold (ADR-297 D6).
NEVER_BESIDE_EQUIPMENT: frozenset[str] = frozenset({"capacity"})

#: What every node needs whatever it is for: to say who and what it is, how it
#: is doing, to diagnose and update itself, to hold its own secrets, to turn
#: other things on, and to see and stop any remote maintenance (ADR-183).
ALWAYS_VISIBLE: frozenset[str] = frozenset(
    {
        "whoami",
        "status",
        "doctor",
        "dr",
        "update",
        "secrets",
        "vault",
        "features",
        "help",
        "version",
        "topology",
        "maintenance",
        "support",
        # KEEL (ADR-230): a confined node must still be able to say what runs on it. It
        # also carries the readiness gate a unit runs before it starts; hidden on the nodes
        # that boot unattended, that would be no gate at all.
        "node",
    }
)

#: Background agents are a feature like any other on a confined node: off
#: until someone turns them on, so nothing unexplained starts on the machine.
AGENTS_FEATURE = "background-agents"

#: The site's agent policy, declared in the node file and enforced here:
#:
#: * ``none``   no agent runs on this machine and nothing here calls a language
#:              model. The default for any node with a role.
#: * ``assist`` the same on this machine; a maintenance agent elsewhere may read
#:              this node's health and propose actions, which a person here
#:              approves. Nothing runs locally that ``none`` would refuse.
#: * ``local``  agents may run here once turned on. The default for a general
#:              install, which is what every existing install already does.
#:
#: Turning features on never widens it. Changing it is its own command, because
#: it is a site decision, not a feature switch.
AGENT_POLICIES: tuple[str, ...] = ("none", "assist", "local")

#: How much remote maintenance the site accepts (``axiom.infra.maintenance``):
#: ``off``, ``requests`` (signed allowlisted requests, changes approved here) or
#: ``sessions`` (also support sessions a person here opens). Undeclared is off:
#: nothing remote runs on a machine whose owner has not said it may.
MAINTENANCE_LEVELS: tuple[str, ...] = ("off", "requests", "sessions")

#: Which copy of the site's data wins (ADR-180 §3). ``upstream`` is contributor
#: mode, the default; ``local`` is local-first.
RECORDS_OF_TRUTH: tuple[str, ...] = ("upstream", "local")

CONFIG_ENV = "AXIOM_NODE_CONFIG"
CONFIG_FILE = "node.toml"


class UnknownFeature(ValueError):
    """A function or command name nobody on this node defines."""


class RoleFunction(ValueError):
    """An attempt to switch off a function the role itself declares."""


class AgentPolicyRefused(PermissionError):
    """Something agent-like was asked for that the site's agent policy forbids."""


class NothingProvides(UnknownFeature):
    """An opt-in function was asked for and nothing on this version provides it."""


@dataclass(frozen=True)
class FunctionRefusal:
    """One reason a set of functions may not be held together."""

    code: str
    why: str
    fix: str


class FunctionsRefused(ValueError):
    """A set of node functions that may not be held together."""

    def __init__(self, refusals: tuple[FunctionRefusal, ...]) -> None:
        self.refusals = refusals
        super().__init__("; ".join(f"{r.why} Fix: {r.fix}" for r in refusals))


@dataclass(frozen=True)
class NodeConfig:
    role: str = ""
    functions: tuple[str, ...] = ()
    features: tuple[str, ...] = ()
    #: Optional extensions an operator switched off by name. Wins over the
    #: evidence that a node already uses one (``axiom.infra.optional_extensions``).
    off: tuple[str, ...] = ()
    #: The declared agent policy, "" when the file does not say.
    agents: str = ""
    #: The declared remote-maintenance level, "" when the file does not say.
    maintenance: str = ""
    #: The declared record of truth, "" when the file does not say.
    record_of_truth: str = ""
    settings: Mapping[str, Any] = field(default_factory=dict)
    #: ``[dependencies.<name>]`` tables: what this node's units wait for before
    #: they start, each with its own readiness probe. Read and validated by
    #: :mod:`axiom.infra.readiness`; kept raw here so one loader owns the file.
    dependencies: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    #: Why the file could not be read, when it could not. A broken file must
    #: not lock anyone out of their own node, so it reads as unconfigured and
    #: says so rather than refusing every command.
    problem: str = ""

    @property
    def confined(self) -> bool:
        return bool(self.functions)

    @property
    def agent_policy(self) -> str:
        """The policy in force: the declaration, else none for a role node, else local."""
        if self.agents in AGENT_POLICIES:
            return self.agents
        return "none" if self.confined else "local"

    @property
    def maintenance_level(self) -> str:
        """The level in force: the declaration, else off."""
        return self.maintenance if self.maintenance in MAINTENANCE_LEVELS else "off"

    @property
    def record_of_truth_in_force(self) -> str:
        """The declaration, else upstream: an undeclared node is a contributor."""
        return self.record_of_truth if self.record_of_truth in RECORDS_OF_TRUTH else "upstream"

    @property
    def active_functions(self) -> frozenset[str]:
        return frozenset(self.functions) | {f for f in self.features if f in FUNCTIONS}


def functions_in_force(cfg: NodeConfig) -> frozenset[str]:
    """The functions this node has: what it declared, or for a general install
    everything except the opt-in functions it did not turn on."""
    if cfg.confined:
        return cfg.active_functions
    return (frozenset(FUNCTIONS) - frozenset(OPT_IN_FUNCTIONS)) | cfg.active_functions


def function_refusals(functions: Iterable[str]) -> tuple[FunctionRefusal, ...]:
    """Why these functions may not be held together, or ``()``.

    One rule (ADR-297 D6): a node that acquires or controls equipment never
    lends capacity. This is the only implementation of it.
    """
    declared = tuple(dict.fromkeys(str(f) for f in functions))
    equipment = [f for f in declared if f in EQUIPMENT_FUNCTIONS]
    lending = [f for f in declared if f in NEVER_BESIDE_EQUIPMENT]
    if not (equipment and lending):
        return ()
    names = " and ".join(lending)
    return (
        FunctionRefusal(
            code="capacity_on_an_equipment_node",
            why=(
                f"this node declares {' and '.join(equipment)}, so it acquires or controls "
                f"equipment, and such a node never lends {names}."
            ),
            fix=(
                f"remove {names} from this node's functions and lend {names} from a "
                "node that does not touch equipment."
            ),
        ),
    )


def provided(name: str, known: Mapping[str, Any]) -> bool:
    """Whether anything on this node says function ``name`` owns it."""
    return any(name in _owners(info) for info in known.values() if isinstance(info, Mapping))


def unprovided(cfg: NodeConfig, known: Mapping[str, Any]) -> tuple[str, ...]:
    """The opt-in functions this node has that nothing on this version runs anything for."""
    in_force = functions_in_force(cfg)
    return tuple(f for f in FUNCTIONS if f in OPT_IN_FUNCTIONS and f in in_force and not provided(f, known))


def _refuse_if_broken(cfg: NodeConfig) -> None:
    refusals = function_refusals(sorted(functions_in_force(cfg), key=FUNCTIONS.index))
    if not refusals:
        return
    if not cfg.confined:
        refusals = tuple(
            replace(
                r,
                why=r.why.replace(
                    "this node declares",
                    "this node has no role, so it has every function of a general install, including",
                ),
                fix=(
                    "give this node a role whose functions leave out "
                    f"{' and '.join(sorted(EQUIPMENT_FUNCTIONS))} first, with "
                    f"`{_cli()} features role <name>`."
                ),
            )
            for r in refusals
        )
    raise FunctionsRefused(refusals)


def _refuse_if_nothing_provides(names: Iterable[str], known: Mapping[str, Any]) -> None:
    missing = [n for n in names if n in OPT_IN_FUNCTIONS and not provided(n, known)]
    if missing:
        raise NothingProvides(
            "; ".join(
                f"{n} ({OPT_IN_FUNCTIONS[n]}) is a node function, and nothing on this version "
                "provides it yet, so there is nothing to turn on"
                for n in missing
            )
        )


def _read_within_the_rule(cfg: NodeConfig, path: Path) -> NodeConfig:
    """A file that breaks the equipment rule reads as the narrower node, and says so.

    Nobody is locked out and the node is never widened: a name turned on as a
    feature is dropped before a role function, and the role is never emptied.
    """
    first = function_refusals(sorted(functions_in_force(cfg), key=FUNCTIONS.index))
    if not first:
        return cfg
    dropped: list[str] = []
    for _ in range(3):
        in_force = functions_in_force(cfg)
        if not function_refusals(in_force):
            break
        lending = NEVER_BESIDE_EQUIPMENT & in_force
        equipment = EQUIPMENT_FUNCTIONS & in_force
        if lending & set(cfg.features):
            gone = lending & set(cfg.features)
            cfg = replace(cfg, features=tuple(f for f in cfg.features if f not in gone))
        elif cfg.confined and equipment <= set(cfg.features) - set(cfg.functions):
            gone = equipment
            cfg = replace(cfg, features=tuple(f for f in cfg.features if f not in gone))
        else:
            gone = lending
            cfg = replace(cfg, functions=tuple(f for f in cfg.functions if f not in gone))
        dropped += sorted(gone)
    said = (
        f"{path}: {first[0].why} Reading this node without {' and '.join(dropped)}. "
        f"Fix: {first[0].fix}"
    )
    import logging

    logging.getLogger(__name__).warning("node config %s", said)
    return replace(cfg, problem="; ".join(p for p in (cfg.problem, said) if p))


def config_path() -> Path:
    override = os.environ.get(CONFIG_ENV)
    if override:
        return Path(override)
    from axiom.infra.paths import get_user_state_dir

    return get_user_state_dir() / CONFIG_FILE


def load(path: Path | None = None) -> NodeConfig:
    """The node's declaration, or an unconfined node when there is none.

    This file only chooses what is SHOWN (it confines presentation, not access),
    so a damaged one reads as an unconfined node. It says so, loudly, naming the
    file and the repair, rather than just "showing everything" in a field nobody
    reads.
    """
    import logging
    import tomllib

    from axiom.infra.state_integrity import StateDamaged, read_state_text

    path = path or config_path()
    fix = (
        f"repair {path}, or re-declare the node with `axi features`; the unreadable "
        f"file can be set aside with `mv '{path}' '{path}.bad'`"
    )

    def _problem(why: str) -> NodeConfig:
        msg = f"{why}; showing everything. Fix: {fix}"
        logging.getLogger(__name__).warning("node config %s", msg)
        return NodeConfig(problem=msg)

    try:
        text = read_state_text(path, fix=fix)
    except StateDamaged as exc:
        return _problem(str(exc))
    if text is None:
        return NodeConfig()
    try:
        doc = tomllib.loads(text)
        node = doc.get("node") or {}
        if not isinstance(node, dict) or not isinstance(doc.get("settings") or {}, dict):
            raise TypeError("[node] and [settings] must be tables")
        deps = doc.get("dependencies") or {}
        if not isinstance(deps, dict) or not all(isinstance(v, dict) for v in deps.values()):
            raise TypeError("[dependencies] must be a table of [dependencies.<name>] tables")
        truth = str(node.get("record_of_truth") or "")
        problem = ""
        if truth and truth not in RECORDS_OF_TRUTH:
            # Read as the default rather than refused, so a typo cannot lock anyone
            # out of their node, but said, because "which copy wins" read wrongly
            # is exactly the kind of mistake nobody notices.
            problem = (
                f"{path}: record_of_truth = {truth!r} is not one of "
                f"{', '.join(RECORDS_OF_TRUTH)}; reading it as upstream"
            )
            truth = ""
        cfg = NodeConfig(
            role=str(node.get("role") or ""),
            functions=tuple(str(f) for f in node.get("functions") or ()),
            features=tuple(str(f) for f in node.get("features") or ()),
            off=tuple(str(f) for f in node.get("off") or ()),
            agents=str(node.get("agents") or ""),
            maintenance=str(node.get("maintenance") or ""),
            record_of_truth=truth,
            settings=dict(doc.get("settings") or {}),
            dependencies={str(k): dict(v) for k, v in deps.items()},
            problem=problem,
        )
        return _read_within_the_rule(cfg, path)
    except (ValueError, TypeError, AttributeError) as exc:
        return _problem(f"{path} could not be read ({exc})")


def save(cfg: NodeConfig, path: Path | None = None) -> NodeConfig:
    import tomlkit

    path = path or config_path()
    doc = tomlkit.document()
    doc.add(tomlkit.comment("What this node is for (ADR-164). Edit with `features`."))
    node = tomlkit.table()
    if cfg.role:
        node["role"] = cfg.role
    node["functions"] = list(cfg.functions)
    node["features"] = list(cfg.features)
    if cfg.off:
        node["off"] = list(cfg.off)
    if cfg.agents:
        node["agents"] = cfg.agents
    if cfg.maintenance:
        node["maintenance"] = cfg.maintenance
    if cfg.record_of_truth:
        node["record_of_truth"] = cfg.record_of_truth
    doc["node"] = node
    if cfg.settings:
        settings = tomlkit.table()
        for key, value in cfg.settings.items():
            settings[key] = value
        doc["settings"] = settings
    if cfg.dependencies:
        deps = tomlkit.table()
        for name, spec in cfg.dependencies.items():
            entry = tomlkit.table()
            for key, value in spec.items():
                entry[key] = value
            deps[name] = entry
        doc["dependencies"] = deps
    from axiom.infra.state_integrity import atomic_write_text

    atomic_write_text(path, tomlkit.dumps(doc))
    return load(path)


def _check_functions(functions: Iterable[str]) -> tuple[str, ...]:
    out = tuple(dict.fromkeys(str(f) for f in functions))
    unknown = [f for f in out if f not in FUNCTIONS]
    if unknown:
        raise UnknownFeature(
            f"not a node function: {', '.join(unknown)}; the functions are {', '.join(FUNCTIONS)}"
        )
    return out


def apply(
    *,
    role: str,
    functions: Iterable[str],
    settings: Mapping[str, Any] | None = None,
    path: Path | None = None,
    known: Mapping[str, Any] | None = None,
) -> NodeConfig:
    """Give the node a role. Features already turned on stay on.

    A set of functions that may not be held together is refused and nothing is
    written. With ``known`` (what this node's commands declare), an opt-in
    function nothing provides is refused too.
    """
    current = load(path)
    merged = dict(current.settings)
    merged.update(settings or {})
    cfg = replace(
        current,
        role=role,
        functions=_check_functions(functions),
        settings=merged,
        problem="",
    )
    _refuse_if_broken(cfg)
    if known is not None:
        _refuse_if_nothing_provides(cfg.functions, known)
    return save(cfg, path)


def clear(path: Path | None = None) -> NodeConfig:
    """Back to a general install: everything shows. Settings are kept."""
    current = load(path)
    return save(replace(current, role="", functions=(), features=(), problem=""), path)


def _cli() -> str:
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name or "axi"
    except Exception:  # noqa: BLE001
        return "axi"


def _refusal(policy: str, what: str) -> str:
    return (
        f'This site declared agents = "{policy}": {what}. Allowing agents on this '
        f"machine is a site decision, made with `{_cli()} features agents local`."
    )


def set_agent_policy(policy: str, *, path: Path | None = None) -> NodeConfig:
    """Declare the site's agent policy. Narrowing it turns background agents off."""
    if policy not in AGENT_POLICIES:
        raise UnknownFeature(f"not an agent policy: {policy!r}; the policies are {', '.join(AGENT_POLICIES)}")
    current = load(path)
    features = current.features
    if policy != "local":
        features = tuple(f for f in features if f != AGENTS_FEATURE)
    return save(replace(current, agents=policy, features=features, problem=""), path)


def set_maintenance_level(level: str, *, path: Path | None = None) -> NodeConfig:
    """Declare how much remote maintenance this site accepts. ``off`` stops it."""
    if level not in MAINTENANCE_LEVELS:
        raise UnknownFeature(
            f"not a maintenance level: {level!r}; the levels are {', '.join(MAINTENANCE_LEVELS)}"
        )
    return save(replace(load(path), maintenance=level, problem=""), path)


def set_record_of_truth(truth: str, *, path: Path | None = None) -> NodeConfig:
    """Declare which copy wins: upstream (contributor) or local (local-first)."""
    if truth not in RECORDS_OF_TRUTH:
        raise UnknownFeature(
            f"not a record of truth: {truth!r}; it is one of {', '.join(RECORDS_OF_TRUTH)}"
        )
    return save(replace(load(path), record_of_truth=truth, problem=""), path)


def enable(name: str, *, known: Mapping[str, Any], path: Path | None = None) -> NodeConfig:
    """Turn on a function, a command or background agents, by name."""
    if name not in FUNCTIONS and name not in known and name != AGENTS_FEATURE:
        raise UnknownFeature(f"nothing on this node is called {name!r}")
    current = load(path)
    if name == AGENTS_FEATURE and current.agent_policy != "local":
        raise AgentPolicyRefused(_refusal(current.agent_policy, "background agents stay off"))
    off = tuple(f for f in current.off if f != name)
    if (name in current.features or name in current.functions) and off == current.off:
        return current
    features = current.features if name in current.features else current.features + (name,)
    cfg = replace(current, features=features, off=off)
    if name in FUNCTIONS:
        _refuse_if_broken(cfg)
        _refuse_if_nothing_provides((name,), known)
    return save(cfg, path)


def disable(name: str, *, path: Path | None = None, optional: bool = False) -> NodeConfig:
    """Turn off something turned on by name. ``optional`` (an optional extension)
    also records it under ``off``, so evidence that the node used it does not
    turn it straight back on."""
    current = load(path)
    if name in current.functions:
        raise RoleFunction(
            f"{name!r} is part of this node's role ({current.role or 'unnamed'}); "
            "change the role instead"
        )
    off = current.off + ((name,) if optional and name not in current.off else ())
    return save(replace(current, features=tuple(f for f in current.features if f != name), off=off), path)


def forget(name: str, *, path: Path | None = None) -> NodeConfig:
    """Drop every declaration about ``name``: not turned on, not switched off.

    An optional extension then falls back to the evidence that the node uses
    it, else its manifest default (``axiom.infra.optional_extensions``); a
    command or function falls back to what the role shows.
    """
    current = load(path)
    if name in current.functions:
        raise RoleFunction(
            f"{name!r} is part of this node's role ({current.role or 'unnamed'}); "
            "change the role instead"
        )
    return save(
        replace(
            current,
            features=tuple(f for f in current.features if f != name),
            off=tuple(f for f in current.off if f != name),
        ),
        path,
    )


def _owners(info: Mapping[str, Any]) -> frozenset[str]:
    return frozenset(info.get("functions") or ())


def allowed(cfg: NodeConfig, noun: str, info: Mapping[str, Any]) -> bool:
    """Whether ``noun`` is shown and runs on this node."""
    if noun in ALWAYS_VISIBLE or noun in cfg.features:
        return True
    owners = _owners(info)
    if not cfg.confined:
        # A general install shows everything except what only opt-in functions own.
        return not (owners and owners <= frozenset(OPT_IN_FUNCTIONS)) or bool(owners & cfg.active_functions)
    return bool(owners & cfg.active_functions)


#: The functions that keep their state in the platform database. A node whose
#: role has none of them runs without Postgres, and must not be told otherwise.
#: ``intake`` keeps its admission store there; ``capacity`` alone keeps nothing.
DATABASE_FUNCTIONS: frozenset[str] = frozenset(
    {"ingest", "data_platform", "front_end", "assistant", "intake"}
)


def needs_database(cfg: NodeConfig) -> bool:
    """True unless this node has a role, and none of its functions use the database."""
    return not cfg.confined or bool(cfg.active_functions & DATABASE_FUNCTIONS)


def background_services_allowed(cfg: NodeConfig) -> bool:
    if cfg.agent_policy != "local":
        return False
    return not cfg.confined or AGENTS_FEATURE in cfg.features


def llm_calls_allowed(cfg: NodeConfig) -> bool:
    """Whether anything on this machine may call a language model."""
    return cfg.agent_policy == "local"


def check_llm_allowed() -> None:
    """Refuse a language-model call the site's policy forbids.

    A node file that cannot be read never locks anyone out (it reads as a
    general install), which keeps this from breaking a node whose file is
    being edited; the declared policy is only ever narrower than that.
    """
    try:
        cfg = load()
    except Exception:  # noqa: BLE001
        return
    if not llm_calls_allowed(cfg):
        raise AgentPolicyRefused(_refusal(cfg.agent_policy, "nothing on this machine calls a language model"))


@dataclass(frozen=True)
class FeatureRow:
    name: str
    kind: str  # "function" | "command" | "service"
    enabled: bool
    source: str  # "role" | "feature" | "always" | "" (off)
    commands: tuple[str, ...] = ()


def feature_rows(cfg: NodeConfig, commands: Mapping[str, Mapping[str, Any]]) -> list[FeatureRow]:
    """Everything that can be turned on, and whether it is."""
    rows: list[FeatureRow] = []
    owned: set[str] = set()
    commands = {n: i for n, i in commands.items() if n}
    for fn in FUNCTIONS:
        nouns = tuple(sorted(n for n, i in commands.items() if fn in _owners(i)))
        owned.update(nouns)
        if fn in cfg.functions:
            src = "role"
        elif fn in cfg.features:
            src = "feature"
        else:
            src = "" if cfg.confined or fn in OPT_IN_FUNCTIONS else "always"
        rows.append(FeatureRow(fn, "function", bool(src), src, nouns))
    for noun in sorted(set(commands) - owned):
        if noun in ALWAYS_VISIBLE:
            src = "always"
        elif noun in cfg.features:
            src = "feature"
        else:
            src = "" if cfg.confined else "always"
        rows.append(FeatureRow(noun, "command", bool(src), src, (noun,)))
    agents = "feature" if AGENTS_FEATURE in cfg.features else ("" if cfg.confined else "always")
    rows.append(FeatureRow(AGENTS_FEATURE, "service", bool(agents), agents))
    return rows


@dataclass(frozen=True)
class RoleDef:
    name: str
    functions: tuple[str, ...]
    description: str = ""
    settings: Mapping[str, Any] = field(default_factory=dict)


def roles() -> dict[str, RoleDef]:
    """Named roles products publish through the ``axiom.node_roles`` group.

    Each entry point resolves to a callable returning
    ``{name: {"functions": [...], "description": "..."}}``. A broken provider is
    skipped: one product's mistake must not take every role away.
    """
    from importlib.metadata import entry_points

    out: dict[str, RoleDef] = {}
    for ep in entry_points(group="axiom.node_roles"):
        try:
            provided = ep.load()()
        except Exception:  # noqa: BLE001
            continue
        for name, spec in dict(provided or {}).items():
            try:
                out[name] = RoleDef(
                    name=name,
                    functions=_check_functions(spec.get("functions") or ()),
                    description=str(spec.get("description") or ""),
                    settings=dict(spec.get("settings") or {}),
                )
            except (UnknownFeature, AttributeError):
                continue
    return out


__all__ = [
    "AGENT_POLICIES",
    "AGENTS_FEATURE",
    "AgentPolicyRefused",
    "ALWAYS_VISIBLE",
    "CONFIG_ENV",
    "DATABASE_FUNCTIONS",
    "EQUIPMENT_FUNCTIONS",
    "FUNCTIONS",
    "FeatureRow",
    "FunctionRefusal",
    "FunctionsRefused",
    "NEVER_BESIDE_EQUIPMENT",
    "NothingProvides",
    "OPT_IN_FUNCTIONS",
    "NodeConfig",
    "RoleDef",
    "RoleFunction",
    "UnknownFeature",
    "allowed",
    "apply",
    "background_services_allowed",
    "check_llm_allowed",
    "clear",
    "config_path",
    "disable",
    "enable",
    "feature_rows",
    "forget",
    "function_refusals",
    "functions_in_force",
    "llm_calls_allowed",
    "load",
    "needs_database",
    "provided",
    "roles",
    "save",
    "MAINTENANCE_LEVELS",
    "set_agent_policy",
    "set_maintenance_level",
    "unprovided",
]
