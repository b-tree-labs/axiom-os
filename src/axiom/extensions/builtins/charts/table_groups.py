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

**Columns set against each other.** A scatter may list its ``series`` in place of ``y`` and
``group_by``: each one column (``y``) against the chart's ``x`` or its own, with a ``name``, a
``role`` (``measured`` or ``model``), a marker ``shape`` and, in a chart of ``panels``, its
``panel``. With them:

- ``derived`` names a column worked out from two others, ``{subtract = ["a", "b"]}`` (a minus
  b, in a's unit), drawn like any column;
- ``x_type = "time"`` draws x as a time axis; ``colour_by = "role"`` gives every measured
  series one hue and every model series another;
- ``panels`` stacks the chart's panels on one shared x axis;
- ``reference_lines`` draws ``"y=0"`` and ``"y=x"``; ``equal_axes`` puts both axes on one range;
- ``stats`` has the node work out, per series, n, min, max, rms, mean and the standard error
  of the mean, and shows the ones named in ``show``. The standard error is the plain one
  (standard deviation over the square root of n): it is not corrected for autocorrelation, and
  the chart says so wherever it shows one;
- ``title_count`` adds the number of rows the filter left to the title (``"n={n}"``).
"""

from __future__ import annotations

import json
import logging
import math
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
                        "where", "sort", "emphasis", "scale", "span", "x_title", "y_title",
                        "series", "derived", "panels", "reference_lines", "stats", "x_type", "colour_by",
                        "equal_axes", "title_count"})
#: Keys of one entry of a chart's ``series``, and what a series may be.
SERIES_ENTRY_KEYS = frozenset({"x", "y", "name", "role", "shape", "panel"})
ROLES = ("measured", "model")
SHAPES = ("circle", "square", "triangle", "diamond")
#: The reference lines a chart may draw, and the figures of a series' summary it may show.
REFERENCE_LINES = ("y=0", "y=x")
STATS_SHOWN = ("min", "max", "rms", "mean")
STATS_OF = ("y", "difference")
X_TYPES = ("time", "linear", "log", "category")
#: What a chart says of the standard errors it shows.
STANDARD_ERROR = "\u00b1 is the plain standard error (s/\u221an), not corrected for autocorrelation"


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
            if "series" in c:
                problems.extend(f"{at}: {p}" for p in _compared_problems(c))
            elif c.get("kind") in SERIES_KINDS and not (c.get("x") and c.get("y")):
                problems.append(f"{at}: a {c.get('kind')} names its x and y columns")
            elif surplus := sorted(set(c) & {"derived", "panels", "stats", "x_type", "colour_by"}):
                problems.append(f"{at}: {', '.join(surplus)} need the chart to list its series")
            problems.extend(f"{at}: {p}" for p in _line_problems(c))
        if problems:
            raise TableGroupError(f"{where}: " + "; ".join(problems))
        return cls(id=gid, name=name, site=site, kind=kind, visibility=vis, tables=tables, charts=charts,
                   raw=json.loads(json.dumps(dict(raw))))


def _lines(c: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A chart's reference lines, each ``{line, panel?}``."""
    return [dict(v) if isinstance(v, Mapping) else {"line": str(v)} for v in c.get("reference_lines") or []]


def _line_problems(c: Mapping[str, Any]) -> list[str]:
    out = []
    if (c.get("reference_lines") or c.get("equal_axes")) and c.get("kind") != "scatter":
        out.append("reference_lines and equal_axes are a scatter's")
    for ln in _lines(c):
        if ln.get("line") not in REFERENCE_LINES:
            out.append(f"reference line {ln.get('line')!r} is not y=0 or y=x")
    if "equal_axes" in c and not isinstance(c["equal_axes"], bool):
        out.append("equal_axes is true or false")
    if "title_count" in c and "{n}" not in str(c["title_count"]):
        out.append("title_count says where the count goes, as in \"n={n}\"")
    return out


def _compared_problems(c: Mapping[str, Any]) -> list[str]:
    """Why a chart that lists its ``series`` cannot be drawn, from the config alone."""
    out: list[str] = []
    if c.get("kind") != "scatter":
        out.append("only a scatter lists its series")
    if c.get("y") or c.get("group_by"):
        out.append("a chart names either y or series, not both")
    panels = c.get("panels") or []
    ids = [str(p.get("id") or "") for p in panels if isinstance(p, Mapping)]
    if len(ids) != len(panels) or not all(ids) or len(set(ids)) != len(ids):
        out.append("every panel has an id of its own")
    if any(set(p) - {"id", "title", "y_title"} for p in panels if isinstance(p, Mapping)):
        out.append("a panel has an id, a title and a y_title")

    def placed(panel: Any, what: str) -> None:
        if panel is not None and panel not in ids:
            out.append(f"{what}: no panel {panel!r} in panels")

    series = c.get("series")
    if not isinstance(series, list) or not series or not all(isinstance(s, Mapping) for s in series):
        return [*out, "series is a list of tables, each naming its y column"]
    for i, s in enumerate(series):
        at = f"series {i + 1}"
        if surplus := sorted(set(s) - SERIES_ENTRY_KEYS):
            out.append(f"{at}: unknown key(s) {', '.join(surplus)}")
        if not s.get("y"):
            out.append(f"{at} names its y column")
        if not (s.get("x") or c.get("x")):
            out.append(f"{at} names its x column, or the chart names one for all")
        if s.get("role") is not None and s["role"] not in ROLES:
            out.append(f"{at}: role {s['role']!r} is not one of {', '.join(ROLES)}")
        if s.get("shape") is not None and s["shape"] not in SHAPES:
            out.append(f"{at}: shape {s['shape']!r} is not one of {', '.join(SHAPES)}")
        if panels and s.get("panel") is None:
            out.append(f"{at} names its panel")
        placed(s.get("panel"), at)
    derived = c.get("derived") or {}
    if not isinstance(derived, Mapping):
        out.append("derived is a table of columns")
        derived = {}
    for name, how in derived.items():
        cols = how.get("subtract") if isinstance(how, Mapping) else None
        if not (isinstance(cols, list) and len(cols) == 2 and all(isinstance(v, str) and v for v in cols)):
            out.append(f"derived {name}: subtract names two columns, the first minus the second")
        elif any(v in derived for v in cols):
            out.append(f"derived {name}: a derived column is worked out from filed columns")
    for ln in _lines(c):
        placed(ln.get("panel"), f"reference line {ln.get('line')}")
    stats = c.get("stats")
    if stats is not None:
        if not isinstance(stats, Mapping) or set(stats) - {"show", "of", "panel"}:
            out.append("stats has show, of and panel")
        else:
            show = stats.get("show") or []
            if not show or not set(show) <= set(STATS_SHOWN):
                out.append(f"stats.show lists some of {', '.join(STATS_SHOWN)}")
            if stats.get("of", "y") not in STATS_OF:
                out.append(f"stats.of is one of {', '.join(STATS_OF)}")
            placed(stats.get("panel"), "stats")
    if c.get("x_type") is not None and c["x_type"] not in X_TYPES:
        out.append(f"x_type {c['x_type']!r} is not one of {', '.join(X_TYPES)}")
    if c.get("colour_by") is not None and c["colour_by"] != "role":
        out.append("colour_by is \"role\"")
    return out


def _operands(c: Mapping[str, Any], col: str) -> list[str]:
    """The filed columns *col* is read from: itself, or the two a derived column is worked out from."""
    how = dict(c.get("derived") or {}).get(col)
    return [str(v) for v in how["subtract"]] if isinstance(how, Mapping) else [str(col)]


def _read_columns(c: Mapping[str, Any]) -> list[str]:
    """Every filed column a chart that lists its series reads, each once, x first."""
    cols = [str(c["x"])] if c.get("x") else []
    for s in c.get("series") or []:
        for key in ("x", "y"):
            if s.get(key):
                cols += _operands(c, str(s[key]))
    return list(dict.fromkeys(cols))


# ---------------------------------------------------------------------------
# Registering: names resolved to the tables the registering reader can read.
# ---------------------------------------------------------------------------


def _store(state_dir: Path) -> Path:
    return Path(state_dir).joinpath(*CONFIG_DIR)


def _named(c: Mapping[str, Any]) -> list[str]:
    """Every column a chart names."""
    out = [str(c[k]) for k in ("x", "y", "group_by", "emphasis") if c.get(k)]
    out += [col for col in _read_columns(c) if col not in out]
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
        for name in dict(c.get("derived") or {}):
            if name in have:
                raise TableGroupError(f"chart {c['id']}: derived column {name!r} is already a column of "
                                      f"{table['name']!r}; give it another name")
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
    """Every table group registered here that the caller may read (:mod:`.site_bound`)."""
    from .site_bound import reads

    d = _store(state_dir)
    out = []
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError) as exc:
            log.warning("table group %s is unreadable: %s", p.name, exc)
    return [r for r in out if reads(_site_of(r))]


def _site_of(record: Mapping[str, Any]) -> str:
    """The site a registered record is for: its config's ``[table_group] site``."""
    head = (record.get("config") or {}).get("table_group")
    return str(head.get("site") or "") if isinstance(head, Mapping) else ""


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


def _compared_axes(table: Mapping[str, Any], c: Mapping[str, Any]) -> dict[str, Any]:
    """The axes of a chart that lists its series: x named by its column, y by what the config says."""
    first = c["series"][0]

    def unit(col: str) -> str:
        name = _operands(c, col)[0]
        return str((dict(c.get("scale") or {}).get(name) or {}).get("unit") or _column(table, name).get("unit") or "")

    xcol = str(c.get("x") or first["x"])
    x: dict[str, Any] = {}
    title = str(c.get("x_title") or (_column(table, xcol).get("label") or xcol if c.get("x") else ""))
    if title:
        x["title"] = title
    if c.get("x_type"):
        x["type"] = str(c["x_type"])
    if unit(xcol) and c.get("x_type") != "time":
        x["unit"] = unit(xcol)
    y: dict[str, Any] = {"title": str(c["y_title"])} if c.get("y_title") else {}
    if unit(str(first["y"])):
        y["unit"] = unit(str(first["y"]))
    return {"x": x, "y": y}


def _compared(table: Mapping[str, Any], c: Mapping[str, Any], spec: dict[str, Any]) -> None:
    """What a chart that lists its series (or draws reference lines) adds to its spec."""
    encoding: dict[str, Any] = {}
    if c.get("colour_by"):
        encoding["colour_by"] = str(c["colour_by"])
    lines = _lines(c)
    if any(ln["line"] == "y=x" for ln in lines):
        encoding["identity"] = True
    if c.get("equal_axes"):
        encoding["equal_axes"] = True
    if encoding:
        spec["encoding"] = encoding
    marks = [{"type": "rule", "axis": "y", "value": 0, **({"panel": ln["panel"]} if ln.get("panel") else {})}
             for ln in lines if ln["line"] == "y=0"]
    if marks:
        spec["marks"] = marks
    if c.get("panels"):
        spec["layout"] = {
            "panels": [{"id": str(p["id"]), "title": str(p.get("title") or p["id"]),
                        **({"axes": {"y": {**spec["axes"]["y"], "title": str(p["y_title"])}}} if p.get("y_title") else {})}
                       for p in c["panels"]],
            "columns": 1, "share_x": True}


def _params(c: Mapping[str, Any], ref: str) -> dict[str, Any]:
    params: dict[str, Any] = {"dataset": ref}
    for k in ("x", "y", "group_by", "names", "columns", "where", "sort", "emphasis", "scale",
              "series", "derived", "stats", "title_count"):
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
        if c.get("series"):
            spec["axes"] = _compared_axes(table, c)
        elif c["kind"] in SERIES_KINDS:
            spec["axes"] = {"x": _axis(table, c, "x"), "y": _axis(table, c, "y")}
        if c["kind"] in SERIES_KINDS:
            _compared(table, c, spec)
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


def _number(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def compared_series(env: Mapping[str, Any], *, entries: Sequence[Mapping[str, Any]], x: str | None = None,
                    derived: Mapping[str, Any] | None = None,
                    scale: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """One series per entry: its ``y`` column against its ``x`` (or the chart's), row by row.

    A derived column is the first of its two columns minus the second, in the first's unit; a
    row missing either has no point. A column with a filed uncertainty keeps each point's
    interval; a derived one states none, because how two uncertainties combine is not filed.
    """
    cols, rows = _scaled(env, scale or {})
    meta = {c["name"]: c for c in cols}
    derived = dict(derived or {})

    def value(row: Mapping[str, Any], col: str) -> Any:
        how = derived.get(col)
        if not isinstance(how, Mapping):
            v = row.get(col)
            return v if isinstance(v, str) else _number(v)
        a, b = (_number(row.get(k)) for k in how["subtract"])
        return None if a is None or b is None else a - b

    def said(col: str, key: str) -> str:
        how = derived.get(col)
        if isinstance(how, Mapping):
            return str(how.get(key) or (meta.get(str(how["subtract"][0])) or {}).get(key) or "") if key == "unit" \
                else str(how.get(key) or col)
        return str((meta.get(col) or {}).get(key) or ("" if key == "unit" else col))

    out = []
    for e in entries:
        xcol, ycol = str(e.get("x") or x), str(e["y"])
        sigma = next((c["name"] for c in cols if c.get("uncertainty_of") == ycol), None)
        xs, ys, low, high = [], [], [], []
        for r in rows:
            xv, yv = value(r, xcol), value(r, ycol)
            if xv is None or xv == "" or not isinstance(yv, float):
                continue
            xs.append(xv)
            ys.append(yv)
            half = _number(r.get(sigma)) if sigma else None
            low.append(None if half is None else yv - half)
            high.append(None if half is None else yv + half)
        s: dict[str, Any] = {"name": str(e.get("name") or said(ycol, "label")), "x": xs, "y": ys}
        if said(ycol, "unit"):
            s["unit"] = said(ycol, "unit")
        if any(v is not None for v in low):
            s["low"], s["high"] = low, high
        if e.get("role") == "model":
            s["modelled"] = True
        elif e.get("role") == "measured":
            s["role"] = "measured"
        for key in ("shape", "panel"):
            if e.get(key):
                s[key] = str(e[key])
        out.append(s)
    return out


def stats_for(series: Sequence[Mapping[str, Any]], how: Mapping[str, Any], *, x_title: str = "",
              y_title: str = "") -> list[dict[str, Any]]:
    """Each series' summary, worked out here from the points the chart draws.

    ``of = "y"`` summarises the series' values; ``of = "difference"`` its y minus its x, point
    by point. Per series: ``n``, ``min``, ``max``, ``mean``, ``rms`` (the root of the mean
    square) and ``standard_error``, the sample standard deviation over the square root of n.
    That standard error treats the rows as independent: it is **not** corrected for
    autocorrelation, and ``standard_error_method`` says so with the figure.
    """
    of = str(how.get("of") or "y")
    out = []
    for s in series:
        if how.get("panel") and s.get("panel") != how["panel"]:
            continue
        if of == "difference":
            vals = [y - x for x, y in zip(s.get("x") or [], s.get("y") or [], strict=False)
                    if _number(x) is not None and _number(y) is not None]
        else:
            vals = [y for y in s.get("y") or [] if _number(y) is not None]
        n = len(vals)
        if not n:
            continue
        mean = sum(vals) / n
        entry: dict[str, Any] = {
            "series": s["name"], "of": of, "n": n, "min": min(vals), "max": max(vals), "mean": mean,
            "rms": math.sqrt(sum(v * v for v in vals) / n),
            "standard_error": (math.sqrt(sum((v - mean) ** 2 for v in vals) / (n - 1)) / math.sqrt(n)) if n > 1 else None,
            "standard_error_method": "sample standard deviation / sqrt(n); not corrected for autocorrelation",
            "unit": str(s.get("unit") or ""), "show": [str(k) for k in how.get("show") or []]}
        if of == "difference":
            entry["label"] = f"{y_title or 'y'} \u2212 {x_title or 'x'}"
        out.append(entry)
    return out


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
        elif p.get("series"):
            wanted = _read_columns(p)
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
        elif p.get("series"):
            out["series"] = compared_series(env, entries=p["series"], x=p.get("x"), derived=p.get("derived"),
                                            scale=p.get("scale"))
            if p.get("stats"):
                axes = doc.get("axes") or {}
                out["stats"] = stats_for(out["series"], p["stats"], x_title=str((axes.get("x") or {}).get("title") or ""),
                                         y_title=str((axes.get("y") or {}).get("title") or ""))
                if "mean" in (p["stats"].get("show") or []) and any(e["standard_error"] is not None for e in out["stats"]):
                    out["notes"].append(STANDARD_ERROR)
        else:
            out["series"] = series_for(env, x=str(p["x"]), y=str(p["y"]), group_by=p.get("group_by"),
                                       names=p.get("names"), scale=p.get("scale"))
        if p.get("title_count"):
            # How many rows the filter left, in the title: the count of what was read to draw this.
            n = len((env.get("data") or {}).get("rows") or [])
            count = f"{n}+" if n >= READ_LIMIT else str(n)
            out["title"] = f"{doc.get('title')}, {str(p['title_count']).replace('{n}', count)}"
        return out

    return _resolve


__all__ = [
    "CONFIG_DIR", "KINDS", "VERB", "TableGroupConfig", "TableGroupError", "build_group", "catalog_for",
    "citation", "compared_series", "provider", "read_table", "register", "registered_all", "resolver",
    "series_for", "stats_for",
]
