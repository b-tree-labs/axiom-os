# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Table groups: a prebuilt group of charts, each drawn from a filed table through the table verb.

A site writes the group as configuration (a TOML document, :class:`TableGroupConfig`): which
filed tables it reads, **by name**, and for each chart its kind, title, the one-line method
in its subtitle, and the columns it draws. Nothing in the configuration is an item id, so one
file serves every node that has a table of that name.

**Registering resolves the names.** :func:`register` asks the served catalog
(``data.catalog source=library``) as the person registering, finds the one table of each name
they can read, checks every column the charts name is in it, and keeps the reference. A name
nobody can read, or two tables of one name, refuse with the reason.

**Every chart reads gold at draw time, as its reader.** A chart's spec carries
``data.verb = {"name": "data.table", "params": {"dataset": "library:<item id>", ...}}``; the
figure source (:func:`resolver`) calls the table verb through the dispatch door with the
signed-in reader's principal, so the labels gold carries decide what that reader sees, and a
reader who may not read the table sees a refusal in the figure, not rows.

What a chart draws from the rows:

- ``kind = "table"``: the rows, one line each; a quantity with its uncertainty column is shown
  as ``value ± sigma``; ``emphasis`` names a true/false column whose true rows are set apart.
- any series kind (``scatter``, ``line``): ``y`` against ``x``, one series per ``group_by``
  value, each point with the interval its row reported. ``names`` turns a group value into the
  words a reader sees.

``scale`` draws a column in another unit (``{factor, unit}``, its uncertainty scaled with it).
Every chart's footer cites the filed table, its version and its reference.
"""

from __future__ import annotations

import json
import logging
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("axi.charts.table_groups")

#: The served verb every chart of a table group names.
VERB = "data.table"
#: The served listing of filed tables the caller may read (``source = "library"``).
CATALOG_VERB = "data.catalog"
#: Where a registered group is kept, under the state directory.
CONFIG_DIR = ("charts", "table_groups")
#: Kinds a chart of a table group may be.
SERIES_KINDS = ("scatter", "line")
KINDS = ("table", *SERIES_KINDS)
GROUP_KINDS = ("demo", "site", "personal")
VISIBILITIES = ("shown", "hidden")
#: Rows one chart reads at most (the table verb's own ceiling).
READ_LIMIT = 5_000
#: Keys of a chart entry, and the ones handed to the table verb itself.
CHART_KEYS = frozenset({"id", "kind", "table", "title", "subtitle", "x", "y", "group_by", "names", "columns",
                        "where", "sort", "emphasis", "scale", "span", "x_title", "y_title"})


class TableGroupError(ValueError):
    """A config, a registration or a read the group cannot be built from, and why."""


@dataclass(frozen=True)
class TableGroupConfig:
    id: str
    name: str
    site: str
    kind: str
    visibility: str
    #: Alias to a filed table's name.
    tables: dict[str, str]
    charts: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def load(cls, path: str | Path) -> TableGroupConfig:
        p = Path(path).expanduser()
        try:
            raw = tomllib.loads(p.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise TableGroupError(f"{p}: {exc}") from None
        return cls.parse(raw, where=str(p))

    @classmethod
    def parse(cls, raw: Mapping[str, Any], *, where: str = "config") -> TableGroupConfig:
        head = raw.get("table_group")
        if not isinstance(head, Mapping):
            raise TableGroupError(f"{where}: no [table_group] section")
        problems: list[str] = []
        gid, name, site = (str(head.get(k) or "").strip() for k in ("id", "name", "site"))
        for key, value in (("id", gid), ("name", name), ("site", site)):
            if not value:
                problems.append(f"[table_group] {key} is required")
        kind, vis = str(head.get("kind") or "site"), str(head.get("visibility") or "shown")
        if kind not in GROUP_KINDS:
            problems.append(f"[table_group] kind {kind!r} is not one of {', '.join(GROUP_KINDS)}")
        if vis not in VISIBILITIES:
            problems.append(f"[table_group] visibility {vis!r} is not one of {', '.join(VISIBILITIES)}")
        tables = {str(k): str(v).strip() for k, v in dict(raw.get("tables") or {}).items()}
        if not tables or not all(tables.values()):
            problems.append("[tables] names each filed table the charts read: alias = \"its name\"")
        charts = [dict(c) for c in raw.get("charts") or [] if isinstance(c, Mapping)]
        if not charts:
            problems.append("no [[charts]]")
        seen: set[str] = set()
        for i, c in enumerate(charts):
            at = f"chart {c.get('id') or i + 1}"
            if not str(c.get("id") or "").strip() or c["id"] in seen:
                problems.append(f"{at}: every chart has an id of its own")
            seen.add(str(c.get("id")))
            if surplus := sorted(set(c) - CHART_KEYS):
                problems.append(f"{at}: unknown key(s) {', '.join(surplus)}")
            if c.get("kind") not in KINDS:
                problems.append(f"{at}: kind {c.get('kind')!r} is not a valid kind here ({', '.join(KINDS)})")
            if c.get("table") not in tables:
                problems.append(f"{at}: no table {c.get('table')!r} in [tables]")
            if not str(c.get("title") or "").strip():
                problems.append(f"{at}: a title is required")
            if c.get("kind") in SERIES_KINDS and not (c.get("x") and c.get("y")):
                problems.append(f"{at}: a {c.get('kind')} names its x and y columns")
        if problems:
            raise TableGroupError(f"{where}: " + "; ".join(problems))
        return cls(id=gid, name=name, site=site, kind=kind, visibility=vis, tables=tables, charts=charts,
                   raw=json.loads(json.dumps(dict(raw))))


# ---------------------------------------------------------------------------
# Registering: names resolved to the tables the registering reader can read.
# ---------------------------------------------------------------------------


def _store(state_dir: Path) -> Path:
    return Path(state_dir).joinpath(*CONFIG_DIR)


def _named(c: Mapping[str, Any]) -> list[str]:
    """Every column a chart names."""
    out = [str(c[k]) for k in ("x", "y", "group_by", "emphasis") if c.get(k)]
    out += [str(v) for v in c.get("columns") or []]
    out += [str(k) for k in dict(c.get("scale") or {})]
    for w in c.get("where") or []:
        out.append(str(w.get("column") if isinstance(w, Mapping) else str(w).split()[0]))
    for s in c.get("sort") or []:
        out.append(str(s).partition(":")[0])
    return out


def _call(capability: str, params: dict[str, Any], principal: Any) -> dict[str, Any]:
    """One served data verb, through the dispatch door, as ``principal`` (a handle or its context)."""
    from axiom.extensions.builtins.data_platform.skills import bind
    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skill_dispatch import WEB_SURFACE, invoke_capability
    from axiom.infra.skills import SkillContext, SkillRegistry

    handle = str(getattr(principal, "handle", principal) or "")
    if not handle or handle == "@anonymous":
        raise LookupError("sign in to read a filed table")
    registry = SkillRegistry()
    bind(registry)
    who = principal if isinstance(principal, PrincipalContext) else PrincipalContext(handle=handle)
    ctx = SkillContext(registry=registry, state_dir=get_user_state_dir(), logger=log, principal=who)
    result = invoke_capability(registry, capability, params, ctx, surface=WEB_SURFACE)
    if not result.ok:
        raise LookupError("; ".join(str(e) for e in result.errors) or f"{capability} refused")
    return dict(result.value or {})


def catalog_for(principal: Any) -> list[dict[str, Any]]:
    """The filed tables this reader may read, from gold (``data.catalog source=library``)."""
    return list((_call(CATALOG_VERB, {"source": "library"}, principal).get("data") or {}).get("filed_tables") or [])


def register(cfg: TableGroupConfig, state_dir: Path, *, principal: Any,
             catalog: Callable[[Any], Sequence[Mapping[str, Any]]] | None = None,
             dry_run: bool = False) -> dict[str, Any]:
    """Resolve each table name for ``principal`` and keep the group; what it resolved."""
    listed = list((catalog or catalog_for)(principal))
    resolved: dict[str, dict[str, Any]] = {}
    for alias, name in cfg.tables.items():
        hits = [t for t in listed if name in (t.get("name"), t.get("title"), t.get("file_name"))]
        if not hits:
            raise TableGroupError(f"no filed table named {name!r} that you can read; file it, or check its name")
        if len({t.get("ref") for t in hits}) > 1:
            raise TableGroupError(f"two filed tables are named {name!r} ({', '.join(str(t.get('ref')) for t in hits)}); "
                                  "rename one so the group reads the one meant")
        t = hits[0]
        resolved[alias] = {"name": name, "ref": str(t["ref"]),
                           "version": int((t.get("version") or {}).get("number") or 0),
                           "columns": [dict(c) for c in t.get("columns") or []]}
    for c in cfg.charts:
        table = resolved[c["table"]]
        have = [col["name"] for col in table["columns"]]
        for col in _named(c):
            if col not in have:
                raise TableGroupError(f"chart {c['id']}: no column {col!r} in {table['name']!r}; it has: "
                                      f"{', '.join(have)}")
    record = {"config": cfg.raw, "tables": resolved, "registered_by": str(getattr(principal, "handle", principal)),
              "registered_at": datetime.now(UTC).isoformat()}
    build_group(record)  # a group that cannot be built is not registered
    if not dry_run:
        d = _store(state_dir)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{cfg.id}.json").write_text(json.dumps(record, indent=1, sort_keys=True), encoding="utf-8")
    return {"id": cfg.id, "group": cfg.name, "site": cfg.site, "registered": not dry_run,
            "charts": [c["id"] for c in cfg.charts],
            "tables": {a: {k: t[k] for k in ("name", "ref", "version")} for a, t in resolved.items()}}


def registered_all(state_dir: Path) -> list[dict[str, Any]]:
    d = _store(state_dir)
    out = []
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            log.warning("table group %s is unreadable: %s", p.name, exc)
    return out


# ---------------------------------------------------------------------------
# The group document.
# ---------------------------------------------------------------------------


def _column(table: Mapping[str, Any], name: str) -> dict[str, Any]:
    return next((dict(c) for c in table["columns"] if c.get("name") == name), {"name": name})


def _axis(table: Mapping[str, Any], c: Mapping[str, Any], key: str) -> dict[str, Any]:
    col = _column(table, str(c[key]))
    scaled = dict(c.get("scale") or {}).get(col["name"]) or {}
    out = {"title": str(c.get(f"{key}_title") or col.get("label") or col["name"])}
    unit = str(scaled.get("unit") or col.get("unit") or "")
    if unit:
        out["unit"] = unit
    return out


def _params(c: Mapping[str, Any], ref: str) -> dict[str, Any]:
    params: dict[str, Any] = {"dataset": ref}
    for k in ("x", "y", "group_by", "names", "columns", "where", "sort", "emphasis", "scale"):
        if c.get(k) not in (None, "", [], {}):
            params[k] = c[k]
    return params


def build_group(record: Mapping[str, Any]) -> dict[str, Any]:
    cfg = TableGroupConfig.parse(record["config"])
    tables = record["tables"]
    graphs = []
    for c in cfg.charts:
        table = tables[c["table"]]
        spec: dict[str, Any] = {
            "schema_version": "2.0", "id": f"{cfg.id}.{c['id']}", "kind": c["kind"], "title": str(c["title"]),
            "data": {"verb": {"name": VERB, "params": _params(c, table["ref"])}},
            "catalog": {"group": cfg.name, "order": len(graphs), "origin": f"filed table {table['name']} (gold)",
                        "verb": VERB},
        }
        if c.get("subtitle"):
            spec["subtitle"] = str(c["subtitle"])
        if c["kind"] in SERIES_KINDS:
            spec["axes"] = {"x": _axis(table, c, "x"), "y": _axis(table, c, "y")}
        wide = c.get("span") == "full" or c["kind"] == "table"
        graphs.append({"id": str(c["id"]), "site": cfg.site, "feeds": [], "series": [spec["id"]],
                       "name": spec["title"], "kind": c["kind"], "spec": spec, "drawer": False,
                       **({"span": "full"} if wide else {})})
    return {"id": cfg.id, "name": cfg.name, "site": cfg.site, "kind": cfg.kind, "visibility": cfg.visibility,
            "graphs": graphs}


def provider(state_dir: Path) -> list[dict[str, Any]]:
    """Every registered table group: a provider of prebuilt groups (``prebuilt.PROVIDERS``)."""
    out = []
    for record in registered_all(state_dir):
        try:
            out.append(build_group(record))
        except (TableGroupError, KeyError) as exc:
            log.warning("table group not offered: %s", exc)
    return out


# ---------------------------------------------------------------------------
# Answering a chart's data at draw time.
# ---------------------------------------------------------------------------


def read_table(params: dict[str, Any], principal: str, context: Any = None) -> dict[str, Any]:
    """``data.table`` as the reader: the gold envelope, or LookupError with the refusal."""
    return _call(VERB, params, context if context is not None else principal)


def _scaled(env: Mapping[str, Any], scale: Mapping[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The columns and rows with each scaled column (and its uncertainty) drawn in its stated unit."""
    data = env.get("data") or {}
    cols = [dict(c) for c in data.get("columns") or []]
    rows = [dict(r) for r in data.get("rows") or []]
    for c in cols:
        how = scale.get(c["name"]) or scale.get(str(c.get("uncertainty_of") or ""))
        if not isinstance(how, Mapping):
            continue
        factor = float(how.get("factor") or 1.0)
        if how.get("unit"):
            c["unit"] = str(how["unit"])
        for r in rows:
            v = r.get(c["name"])
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                r[c["name"]] = v * factor
    return cols, rows


def series_for(env: Mapping[str, Any], *, x: str, y: str, group_by: str | None = None,
               names: Mapping[str, str] | None = None, scale: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """``y`` against ``x``, one series per group, each point with the interval its row reported."""
    from axiom.extensions.builtins.scidisplay.suggest import SuggestError, relationship

    cols, rows = _scaled(env, scale or {})
    try:
        series = relationship(rows, cols, x=x, y=y, group_by=group_by)
    except SuggestError as exc:
        raise LookupError(str(exc)) from None
    for s in series:
        s["name"] = str((names or {}).get(s["name"], s["name"]))
    return series


def citation(env: Mapping[str, Any]) -> str:
    table = (env.get("data") or {}).get("table") or {}
    version = (table.get("version") or {}).get("number")
    filed = str(table.get("filed_at") or "")[:10]
    return (f"From the filed table {table.get('title') or table.get('name')}, version {version}"
            f"{f', filed {filed}' if filed else ''} ({table.get('ref')}), read from gold")


def resolver(*, read: Callable[..., Mapping[str, Any]] | None = None, principal: Any = None):
    """A figure-source resolver for :data:`VERB`, reading as ``principal`` (a handle or its context)."""

    def _resolve(doc: Mapping[str, Any], data: Mapping[str, Any], state: Any) -> Mapping[str, Any]:
        verb = data.get("verb") or {}
        if verb.get("name") != VERB:
            raise LookupError(f"no figure source answers the verb {verb.get('name')!r} here")
        p = dict(verb.get("params") or {})
        kind = doc.get("kind")
        if kind == "table":
            wanted = list(p.get("columns") or [])
            if p.get("emphasis") and wanted and p["emphasis"] not in wanted:
                wanted.append(p["emphasis"])
        else:
            wanted = [c for c in (p.get("x"), p.get("y"), p.get("group_by")) if c]
        ask = {"dataset": p.get("dataset"), "limit": READ_LIMIT,
               **({"columns": wanted} if wanted else {}),
               **{k: p[k] for k in ("where", "sort") if p.get(k)}}
        handle = str(getattr(principal, "handle", principal) or "")
        env = (read or read_table)(ask, handle, context=principal)
        out: dict[str, Any] = {"notes": [citation(env)]}
        if kind == "table":
            cols, rows = _scaled(env, p.get("scale") or {})
            out["table"] = {"columns": cols, "rows": rows, "shown": list(p.get("columns") or []),
                            "emphasis": p.get("emphasis") or ""}
        else:
            out["series"] = series_for(env, x=str(p["x"]), y=str(p["y"]), group_by=p.get("group_by"),
                                       names=p.get("names"), scale=p.get("scale"))
        return out

    return _resolve


__all__ = [
    "CONFIG_DIR", "KINDS", "VERB", "TableGroupConfig", "TableGroupError", "build_group", "catalog_for",
    "citation", "provider", "read_table", "register", "registered_all", "resolver", "series_for",
]
