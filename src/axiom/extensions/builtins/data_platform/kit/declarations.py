# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Read a kit's declarations: silver building blocks, gold objects, verbs, charts, automations.

Everything here is data the platform evaluates, never code it runs on the
tenant's behalf. Each problem is reported with the file it is in and what to
change, because "invalid declaration" with no file is a search, not a message.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axiom.infra import command_menu
from axiom.infra.command_menu import menu_problems

from .project import KitProject

_NAME = re.compile(r"^[a-z][a-z0-9_]{0,62}$")
#: A derived channel is one arithmetic step over two operands: a channel name
#: or a number. Anything more is a gold object, not a building block.
_OPERAND = r"(?:[A-Za-z_][A-Za-z0-9_.:-]*|-?\d+(?:\.\d+)?)"
_EXPRESSION = re.compile(rf"^\s*({_OPERAND})\s*([-+*/])\s*({_OPERAND})\s*$")
#: Words that make a statement something other than one read.
_WRITES = re.compile(
    r"\b(insert|update|delete|merge|create|alter|drop|truncate|grant|revoke|copy|"
    r"call|do|execute|vacuum|analyze|set|reset|listen|notify|lock|refresh)\b",
    re.IGNORECASE,
)
_RELATION = re.compile(
    r"\b(?:from|join)\s+([A-Za-z_][A-Za-z0-9_\"]*\.[A-Za-z_][A-Za-z0-9_\"]*)", re.IGNORECASE
)


#: Chart kinds the kit's local renderer draws. The SCHEMA is scidisplay's and
#: its kind registry is open; this is only what the kit can render today.
KIT_CHART_KINDS = frozenset({"timeseries"})
#: Aggregations the kit's resolver runs, mapped to SQL in the runner.
KIT_AGGREGATIONS = frozenset({"mean", "min", "max", "last", "count"})


@dataclass(frozen=True)
class Derived:
    name: str
    expression: str
    left: str
    op: str
    right: str
    unit: str | None
    role: str | None
    description: str
    source: Path


@dataclass(frozen=True)
class GoldObject:
    name: str
    sql: str
    title: str
    description: str
    grain: str
    source: Path


@dataclass(frozen=True)
class Verb:
    name: str
    description: str
    obj: str
    sql: str
    params: dict[str, dict[str, Any]]
    source: Path
    #: How it appears in the chat "/" menu (``axiom.infra.command_menu``); empty when undeclared.
    menu: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Chart:
    """A saved view: one scidisplay ``ChartSpec`` document (schema 1.1).

    The kit does not define a chart schema of its own. The spec is parsed by
    ``scidisplay.chart_spec.parse_document`` — the same contract the web app's
    chart surface consumes — so a chart that passes ``kit-check`` is a chart
    the shared app can draw, and one schema cannot drift from another. Which
    stored rows serve ``site`` + ``channels`` is the RESOLVER's business (the
    kit resolves against the tenant's served signals under its tenant role),
    never a field in the document.
    """

    name: str
    spec: Any  # scidisplay ChartSpec
    source: Path


@dataclass
class Declarations:
    derived: list[Derived] = field(default_factory=list)
    roles: dict[str, str] = field(default_factory=dict)
    gold: list[GoldObject] = field(default_factory=list)
    verbs: list[Verb] = field(default_factory=list)
    charts: list[Chart] = field(default_factory=list)
    #: ``automations/*.toml``: a verb on a cadence, and what to do with its rows.
    automations: list[Any] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def _rel(project: KitProject, path: Path) -> str:
    try:
        return str(path.relative_to(project.root.parent))
    except ValueError:
        return str(path)


def _toml(path: Path, problems: list[str], label: str) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        problems.append(f"{label}: not valid TOML: {exc}")
        return {}


def sql_problems(sql: str, *, allowed_schemas: set[str]) -> list[str]:
    """Why ``sql`` is not one read of permitted relations, or ``[]``."""
    out: list[str] = []
    # Comments explain a query; they are not part of what it does.
    body = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    body = re.sub(r"--[^\n]*", " ", body).strip().rstrip(";").strip()
    if ";" in body:
        out.append("holds more than one statement; a gold object is one SELECT")
    if not re.match(r"^\s*(with|select)\b", body, re.IGNORECASE):
        out.append("must start with SELECT (or WITH ... SELECT)")
    hit = _WRITES.search(re.sub(r"'[^']*'", "''", body))
    if hit:
        out.append(f"uses {hit.group(1).upper()}; a gold object only reads")
    for rel in _RELATION.findall(body):
        schema = rel.split(".", 1)[0].strip('"').lower()
        if schema not in allowed_schemas:
            out.append(
                f"reads {rel}; a gold object reads silver.signals, gold.*, or this tenant's own schema"
            )
    return out


_TS_BOUND = re.compile(
    r"(?:\b(?:\w+\.)?ts\s*(?:>=|<=|>|<|=|\bbetween\b))|(?:(?:>=|<=|>|<)\s*(?:\w+\.)?ts\b)",
    re.IGNORECASE,
)


def name_warnings(project: KitProject, ds: Declarations) -> list[str]:
    """A verb whose name another known command has: which namespaced names people will see.

    A warning, not a finding: the verb still works, under ``/<site>:<verb>``. Another site's verbs
    live on the node, so the node check (``doctor``) is where a clash with those is listed.
    """
    known = command_menu.known_command_owners()
    out: list[str] = []
    for v in ds.verbs:
        owner = f"{project.tenant}{command_menu.NAMESPACE_SEP}{v.name}"
        note = command_menu.collision_note(v.name, owner, known=known)
        if note:
            label = _rel(project, v.source)
            out.append(f"{label}: {note}; {command_menu.rename_fix(v.name, owner, label)}")
    return out


def time_bound_warnings(ds: Declarations) -> list[str]:
    """A gold object over ``silver.signals`` with no predicate on ``ts``, one line each.

    A warning, not a finding: kit-try's sandbox is small, so such a view looks fine here,
    but on the node it reads the site's whole history, runs past the statement timeout,
    and a verb over it answers with a refusal instead of rows.
    """
    out = []
    for g in ds.gold:
        body = re.sub(r"/\*.*?\*/", " ", g.sql, flags=re.DOTALL)
        body = re.sub(r"--[^\n]*", " ", body)
        body = re.sub(r"'[^']*'", "''", body)
        if not re.search(r"\bsilver\.signals\b", body, re.IGNORECASE):
            continue
        if _TS_BOUND.search(body):
            continue
        out.append(
            f"warning: gold/{g.name}.sql reads silver.signals with no predicate on ts: on the node it "
            f"reads the site's whole history and can run past the statement timeout. Bound it, "
            f"e.g. WHERE ts >= now() - interval '7 days'"
        )
    return out


def load(project: KitProject) -> Declarations:
    d = Declarations()
    p = d.problems

    derived_file = project.folder("silver") / "derived.toml"
    if derived_file.is_file():
        label = _rel(project, derived_file)
        for i, item in enumerate(_toml(derived_file, p, label).get("derived", [])):
            name = str(item.get("name", "")).strip()
            expr = str(item.get("expression", ""))
            m = _EXPRESSION.match(expr)
            if not name:
                p.append(f"{label} [[derived]] #{i + 1}: give it a name")
                continue
            if not m:
                p.append(
                    f"{label} {name}: expression {expr!r} must be `<a> <op> <b>`, "
                    f"op one of + - * /, each side a channel name or a number"
                )
                continue
            if not item.get("unit"):
                p.append(
                    f"{label} {name}: declare its unit (a value without one is not a fact); "
                    f'write unit = "unknown" if it truly is not known'
                )
            d.derived.append(
                Derived(
                    name=name,
                    expression=expr.strip(),
                    left=m.group(1),
                    op=m.group(2),
                    right=m.group(3),
                    unit=(item.get("unit") if item.get("unit") != "unknown" else None),
                    role=item.get("role"),
                    description=str(item.get("description", "")),
                    source=derived_file,
                )
            )

    roles_file = project.folder("silver") / "roles.toml"
    if roles_file.is_file():
        d.roles = {
            str(k): str(v)
            for k, v in (_toml(roles_file, p, _rel(project, roles_file)).get("roles") or {}).items()
        }

    allowed = {"silver", "gold", project.gold_schema}
    for sql_path in sorted(project.folder("gold").glob("*.sql")):
        name, label = sql_path.stem, _rel(project, sql_path)
        if not _NAME.match(name):
            p.append(
                f"{label}: the file name is the object's name; use lowercase letters, digits and _"
            )
            continue
        sql = sql_path.read_text(encoding="utf-8")
        p.extend(f"{label}: {why}" for why in sql_problems(sql, allowed_schemas=allowed))
        meta_path = sql_path.with_suffix(".toml")
        meta = _toml(meta_path, p, _rel(project, meta_path)) if meta_path.is_file() else {}
        if not meta.get("description"):
            p.append(
                f"{label}: add {sql_path.stem}.toml with a description; it is what chat reads "
                f'to answer "what data do we have"'
            )
        d.gold.append(
            GoldObject(
                name=name,
                sql=sql.strip().rstrip(";"),
                title=str(meta.get("title", name)),
                description=str(meta.get("description", "")),
                grain=str(meta.get("grain", "")),
                source=sql_path,
            )
        )

    names = {g.name for g in d.gold}
    for verb_path in sorted(project.folder("verbs").glob("*.toml")):
        label = _rel(project, verb_path)
        doc = _toml(verb_path, p, label)
        name = str(doc.get("name", verb_path.stem))
        obj = str(doc.get("object", ""))
        if obj not in names:
            p.append(
                f"{label}: object = {obj!r} is not a gold object here ({', '.join(sorted(names)) or 'none'})"
            )
        if not doc.get("description"):
            p.append(f"{label}: add a description; chat shows it when deciding to call this verb")
        sql = str(doc.get("sql", ""))
        p.extend(
            f"{label}: {why}"
            for why in sql_problems(
                sql.replace("{object}", f"{project.gold_schema}.x"), allowed_schemas=allowed
            )
        )
        params = {str(k): dict(v) for k, v in (doc.get("params") or {}).items()}
        menu = doc.get("menu") or {}
        p.extend(f"{label}: {why}" for why in menu_problems(menu, params))
        # Promoted, a verb is a "/" command of its own name; a platform command's name is not one
        # it can have (``axiom/infra/reserved_commands.toml``, read by ``axi ext lint`` too).
        reserved = command_menu.reserved_name_problem(name)
        if reserved:
            owner = f"{project.tenant}{command_menu.NAMESPACE_SEP}{name}"
            p.append(f"{label}: {reserved}; {command_menu.rename_fix(name, owner, label)}")
        d.verbs.append(
            Verb(
                name=name,
                description=str(doc.get("description", "")),
                obj=obj,
                sql=sql,
                params=params,
                source=verb_path,
                menu=dict(menu) if isinstance(menu, dict) else {},
            )
        )

    from ...scidisplay.chart_spec import ChartSpecError, parse_json

    for chart_path in sorted(project.folder("charts").glob("*.json")):
        label = _rel(project, chart_path)
        try:
            spec = parse_json(chart_path.read_text(encoding="utf-8"))
        except ChartSpecError as exc:
            # Surfaced as-is: the scidisplay message already names the field,
            # including the refusals (reserved fields, unknown fields, invisible
            # characters) that must never be stripped and retried.
            p.append(f"{label}: {exc}")
            continue
        if spec.site != project.tenant:
            p.append(
                f"{label}: site = {spec.site!r}, but this kit is {project.tenant!r}; a kit's "
                f"charts draw its own site (a cross-site chart is a read grant, not a declaration)"
            )
            continue
        if spec.kind not in KIT_CHART_KINDS:
            p.append(
                f"{label}: kind {spec.kind!r} is a valid chart kind the kit cannot draw yet "
                f"(it draws {', '.join(sorted(KIT_CHART_KINDS))})"
            )
            continue
        if spec.transform is not None and spec.transform.agg not in KIT_AGGREGATIONS:
            p.append(
                f"{label}: transform.agg {spec.transform.agg!r} is not one the kit's resolver "
                f"runs ({', '.join(sorted(KIT_AGGREGATIONS))})"
            )
            continue
        d.charts.append(Chart(name=chart_path.stem, spec=spec, source=chart_path))

    from . import automations

    d.automations = automations.load(project, d.verbs, d.gold, p)
    return d


__all__ = [
    "KIT_AGGREGATIONS",
    "KIT_CHART_KINDS",
    "Chart",
    "Declarations",
    "Derived",
    "GoldObject",
    "Verb",
    "load",
    "name_warnings",
    "sql_problems",
    "time_bound_warnings",
]
