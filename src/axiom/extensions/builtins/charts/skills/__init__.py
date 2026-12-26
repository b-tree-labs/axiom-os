# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``charts.suggest``, ``charts.render`` and ``charts.saved``: one capability each, every surface.

The CLI (``axi charts``), MCP, the chat tool loop and ``POST /api/v1/charts/*``
all call these, so a chart suggested in a terminal and one suggested in a chat
answer are the same suggestion.
"""

from __future__ import annotations

import json
from typing import Any

from axiom.infra.skills import SkillContext, SkillRegistry, SkillResult, SkillSpec, default_registry


def _json(raw: Any) -> Any:
    """A structure from any transport: as given, or JSON text (MCP strings)."""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def suggest(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    from axiom.extensions.builtins.scidisplay import suggest as sg

    from .. import block

    result = _json(params.get("result"))
    ref = params.get("data_ref")
    if result is None and ref:
        held = block.fetch(str(ref))
        if held is None:
            return SkillResult(ok=False, errors=[f"no data held under {ref!r}; it may have expired"])
        result = held
    if result is None:
        return SkillResult(ok=False, errors=["'result' is required: series, rows, a value or a hierarchy"])
    prefer = _json(params.get("prefer")) or []
    if isinstance(prefer, str):
        prefer = [p.strip() for p in prefer.split(",") if p.strip()]
    try:
        width = int(params.get("width") or sg.DEFAULT_WIDTH)
    except (TypeError, ValueError):
        width = sg.DEFAULT_WIDTH
    try:
        out = block.build(
            result,
            str(params.get("question") or ""),
            title=str(params.get("title") or ""),
            prefer=list(prefer),
            reference=_json(params.get("reference")) or None,
            source=_json(params.get("source")) or None,
            width=width,
            prerender=bool(params.get("prerender", True)),
        )
    except sg.SuggestError as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    if out is None:
        quiet = sg.suggest(result, str(params.get("question") or "")).quiet
        return SkillResult(value={"kind": "chart_suggestions", "suggestions": [], "more": [], "quiet": quiet})
    return SkillResult(value=out)


def render(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
    from axiom.extensions.builtins.scidisplay.unified_spec import UnifiedSpecError

    spec = _json(params.get("spec"))
    if not isinstance(spec, dict):
        return SkillResult(ok=False, errors=["'spec' is required: a ChartSpec 2.0 document"])
    try:
        drawn = render_spec(
            spec,
            state=_json(params.get("state")) or None,
            width=int(params["width"]) if params.get("width") else None,
            height=int(params["height"]) if params.get("height") else None,
            resolve=_figure_source(ctx),
            hide=_json(params.get("hide")) or None,
            only=_json(params.get("only")) or None,
            add=_json(params.get("add")) or None,
            view=_json(params.get("view")) or None,
            value_range=_json(params.get("value_range")),
        )
    except UnifiedSpecError as exc:
        return SkillResult(ok=False, errors=list(exc.problems) or [str(exc)])
    return SkillResult(value=drawn.as_dict())


def _state_dir(ctx: SkillContext | None):
    from pathlib import Path

    got = getattr(ctx, "state_dir", None)
    if got:
        return Path(got)
    from axiom.infra.paths import get_user_state_dir

    return Path(get_user_state_dir())


def _figure_source(ctx: SkillContext | None):
    """The figure source for a spec whose data names a served verb: a role group's or the chart-kinds group's."""
    from .. import role_groups, table_groups
    from ..kinds_group import resolver

    state_dir = _state_dir(ctx)
    kinds, roles = resolver(state_dir), role_groups.resolver(state_dir, principal=getattr(ctx, "principal", None))
    # A filed table is read as the person looking at it: the labels gold carries decide what they see.
    tables = table_groups.resolver(principal=getattr(ctx, "principal", None))

    def _resolve(doc, data, state):  # noqa: ANN001, ANN202
        verb = (data.get("verb") or {}).get("name")
        if verb == table_groups.VERB:
            return tables(doc, data, state)
        return (roles if verb == role_groups.VERB else kinds)(doc, data, state)

    return _resolve


def kinds_group(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    """One chart of every kind from a site's own gold: registered as a prebuilt group for the node.

    ``config`` registers a site's chart-kinds config (a TOML file the site ships); without it the
    one already registered for ``site`` is used. A registered config IS the group: every account
    with access to the node finds it under Prebuilt on the Charts page (``charts.prebuilt_groups``),
    with nothing saved for anybody. ``copy`` additionally saves a personal copy as a group on the
    invocation's principal's own page (never a parameter, as for ``charts.saved``).
    """
    from datetime import date

    from .. import kinds_group as kg

    site = str(params.get("site") or "").strip()
    state_dir = _state_dir(ctx)
    try:
        if params.get("config"):
            cfg = kg.KindsConfig.load(str(params["config"]))
            if site and cfg.site != site:
                return SkillResult(ok=False, errors=[f"the config is for {cfg.site!r}, not {site!r}"])
            kg.register(cfg, state_dir)
            kg.clear_cache()
        else:
            cfg = kg.registered(site, state_dir) if site else None
            if cfg is None:
                return SkillResult(ok=False, errors=[
                    f"no chart-kinds config is registered for {site or 'that site'}; pass config (the site's "
                    "kinds-group TOML) once"])
        replay = date.fromisoformat(str(params["replay"])) if params.get("replay") else None
        group = kg.build_group(cfg, replay=replay)
    except (kg.KindsError, ValueError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    summary = {
        "site": cfg.site,
        "group": group["name"],
        "replay": (replay or cfg.replay).isoformat(),
        "kinds": [g["kind"] for g in group["graphs"]],
        "sample": [g["kind"] for g in group["graphs"] if (g["spec"].get("catalog") or {}).get("notes") == kg.SAMPLE],
        "origins": {g["kind"]: (g["spec"].get("catalog") or {}).get("origin", "") for g in group["graphs"]},
        "ids": {g["kind"]: g["spec"]["id"] for g in group["graphs"]},
    }
    if params.get("dry_run"):
        return SkillResult(value={**summary, "saved": False, "group_document": group})
    if not params.get("copy"):
        return SkillResult(value={**summary, "saved": False, "shared": True})
    principal = getattr(getattr(ctx, "principal", None), "handle", "") or ""
    if not principal:
        return SkillResult(ok=False, errors=["a saved group belongs to somebody; this call has no principal"])
    from axiom.extensions.builtins.webapp.views import read_view, write_view

    from ..saved import GROUPS_SURFACE

    write_view(principal, GROUPS_SURFACE, kg.merge_into(read_view(principal, GROUPS_SURFACE), group))
    return SkillResult(value={**summary, "saved": True, "shared": True, "principal": principal})


def role_group(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    """A product's chart template filled by a site's map from roles to its channels: a prebuilt group.

    ``config`` is the site's role-group TOML (it names the template, the role map, the gold
    source, the time zone and who sees the group); registering it offers the group to every
    account with access, with a day picker over the days that have readings. ``config_dir``
    registers every role-group TOML in a folder in one call (a deploy step's form).

    Registering reads nothing from the site's gold and asks no secret store: it checks the
    template and the role map and writes the registration; the days with readings are read
    when the page asks, by the node that serves it. ``dry_run`` checks the same and writes
    nothing. ``check_source`` also reads the days now, and says plainly when the source
    cannot be read from this process (a missing credential is named); the registration is
    written either way, because it does not depend on the read.
    """
    from pathlib import Path

    from .. import role_groups as rg

    dry, check = bool(params.get("dry_run")), bool(params.get("check_source"))

    def _one(path: str) -> tuple[dict[str, Any] | None, str]:
        """One config: its summary and, when something is wrong, the sentence that says what."""
        try:
            cfg = rg.RoleGroupConfig.load(path)
            rg.clear_cache()
            summary = rg.outline(cfg)
        except (rg.RoleGroupError, ValueError) as exc:
            return None, str(exc)
        if cfg.families:
            summary["event_families"] = [str(f["id"]) for f in cfg.families]
        if not dry:
            from .. import event_families as ef

            try:
                # The site's own event families are kept on the node with the group that names them.
                ef.declare_site_families(cfg.event_families(), _state_dir(ctx),
                                         principal=getattr(getattr(ctx, "principal", None), "handle", "") or "")
            except ef.FamilyError as exc:
                return None, str(exc)
            rg.register(cfg, _state_dir(ctx))
        summary["registered"] = not dry
        if not check:
            return summary, ""
        try:
            group = rg.build_group(cfg)
        except (rg.RoleGroupError, ValueError, RuntimeError, OSError) as exc:
            where = "it is registered all the same" if not dry else "nothing was registered (dry run)"
            return summary, f"{summary['group']}: the source cannot be read from here ({exc}); {where}"
        summary.update(day=group["day"], days=[d["date"] for d in group["days"]])
        if dry:
            summary["group_document"] = group
        return summary, ""

    if params.get("config_dir"):
        try:
            ours, others = rg.configs_in(str(params["config_dir"]))
        except rg.RoleGroupError as exc:
            return SkillResult(ok=False, errors=[str(exc)])
        groups, failed = [], []
        for path in ours:
            summary, problem = _one(str(path))
            if summary is not None:
                groups.append({"file": path.name, **summary})
            if problem:
                failed.append({"file": path.name, "error": problem})
        return SkillResult(value={"groups": groups, "skipped": [p.name for p in others], "failed": failed,
                                  "folder": str(Path(str(params["config_dir"])).expanduser())})
    if not params.get("config"):
        return SkillResult(ok=False, errors=["config: the site's role-group TOML, or config_dir: a folder of them"])
    summary, problem = _one(str(params["config"]))
    if problem:
        return SkillResult(ok=False, errors=[problem])
    return SkillResult(value=summary)


def table_group(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    """A group of charts drawn from filed tables: register a site's table-group TOML as a prebuilt group.

    The config names each table by its name; registering resolves the name to the one table of
    that name the caller can read (from gold), checks every column the charts name, and keeps the
    group. Every chart then reads the table at draw time as whoever is looking at it.
    """
    from .. import table_groups as tg

    if not params.get("config"):
        return SkillResult(ok=False, errors=["config: the site's table-group TOML"])
    principal = getattr(ctx, "principal", None)
    if not getattr(principal, "handle", ""):
        return SkillResult(ok=False, errors=["registering resolves table names as somebody; this call has no principal"])
    try:
        cfg = tg.TableGroupConfig.load(str(params["config"]))
        out = tg.register(cfg, _state_dir(ctx), principal=principal, dry_run=bool(params.get("dry_run")))
    except (tg.TableGroupError, LookupError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    return SkillResult(value=out)


def prebuilt_groups(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    """The groups this node provides to everyone who may use its Charts page (same for every account)."""
    from .. import prebuilt

    principal = getattr(getattr(ctx, "principal", None), "handle", "") or ""
    if not principal:
        return SkillResult(ok=False, errors=["prebuilt groups are for somebody signed in; this call has no principal"])
    return SkillResult(value={"prebuilt": prebuilt.listing(_state_dir(ctx))})


def channels(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    """A site's channels matching what was typed, best first: what a reader lays over a chart."""
    from .. import channel_search

    principal = getattr(getattr(ctx, "principal", None), "handle", "") or ""
    if not principal:
        return SkillResult(ok=False, errors=["channels are listed for somebody signed in; this call has no principal"])
    try:
        limit = int(params["limit"]) if params.get("limit") not in (None, "") else None
    except (TypeError, ValueError):
        return SkillResult(ok=False, errors=["limit: a whole number"])
    try:
        return SkillResult(value=channel_search.search(
            str(params.get("site") or ""), str(params.get("q") or ""), group=str(params.get("group") or ""),
            limit=limit, state_dir=_state_dir(ctx)))
    except channel_search.ChannelSearchRefused as exc:
        return SkillResult(ok=False, errors=[str(exc)])


def events(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    """A site's timeline events over a window, from at most two event families (ADR-20261204-1902).

    Always one document, ``{families, items, refused}``: a request that cannot be answered (a third
    family, an unknown one, a window that is not one) says why in ``refused`` and answers nothing
    else. A family read from a gold view is read through the gold door as the caller.
    """
    from .. import event_families as ef
    from .. import timeline_events as te

    principal = getattr(ctx, "principal", None)
    who: Any = principal if getattr(principal, "handle", "") else ""
    try:
        registry = ef.load(_state_dir(ctx))
    except (ef.FamilyError, OSError, ValueError) as exc:
        return SkillResult(value={"families": [], "items": [], "refused": {"reason": f"the event families could "
                                                                                    f"not be read: {exc}"}})
    out = te.read_events({**params, "families": _json(params.get("families"))}, registry=registry, principal=who)
    return SkillResult(value=out, actions_taken=[out["refused"]["reason"]] if out["refused"] else [])


def group_visibility(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    """Show or hide one group in the Charts navigation, written where that group lives.

    A personal group is the caller's own saved view; a site's group is its registered config; the
    demo gallery's one switch is its flag, so this refuses it and names the flag. Hidden is not
    secret: search and a direct link still open a hidden group.
    """
    from dataclasses import replace

    from .. import demo
    from .. import kinds_group as kg

    gid = str(params.get("id") or "").strip()
    visibility = str(params.get("visibility") or "").strip()
    if visibility not in kg.VISIBILITIES:
        return SkillResult(ok=False, errors=[f"visibility: one of {', '.join(kg.VISIBILITIES)}"])
    if not gid:
        return SkillResult(ok=False, errors=["id: the group's id or name"])
    if gid == demo.GROUP_ID:
        return SkillResult(ok=False, errors=[
            f"the demo gallery is shown or hidden by the flag {demo.FLAG}; set that flag "
            f"(flags set {demo.FLAG} {'off' if visibility == 'hidden' else 'on'})"])
    state_dir = _state_dir(ctx)
    for cfg in kg.registered_all(state_dir):
        if gid in (f"kinds-{cfg.site}", f"{cfg.group} · {cfg.label}"):
            kg.register(replace(cfg, visibility=visibility), state_dir)
            return SkillResult(value={"id": f"kinds-{cfg.site}", "kind": cfg.group_kind, "visibility": visibility})
    principal = getattr(getattr(ctx, "principal", None), "handle", "") or ""
    if not principal:
        return SkillResult(ok=False, errors=["a personal group belongs to somebody; this call has no principal"])
    from axiom.extensions.builtins.webapp.views import read_view, write_view

    from ..saved import GROUPS_SURFACE

    doc = dict(read_view(principal, GROUPS_SURFACE) or {})
    groups = [dict(g) for g in doc.get("groups") or [] if isinstance(g, dict)]
    at = next((i for i, g in enumerate(groups) if gid in (g.get("id"), g.get("name"))), None)
    if at is None:
        return SkillResult(ok=False, errors=[f"no group {gid!r} here; list them with charts.prebuilt_groups"])
    groups[at]["visibility"] = visibility
    doc["groups"] = groups
    write_view(principal, GROUPS_SURFACE, doc)
    return SkillResult(value={"id": gid, "kind": "personal", "visibility": visibility})


def saved(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    """Chart's catalog (MVP-03-A2): the caller's saved charts, or one drawn by its id.

    Whose charts is the invocation's principal, never a parameter: a caller that could
    name the owner could read anybody's.
    """
    from .. import saved as catalog

    principal = getattr(getattr(ctx, "principal", None), "handle", "") or ""
    if not principal:
        return SkillResult(ok=False, errors=["saved charts belong to somebody; this call has no principal"])
    chart_id = str(params.get("id") or "").strip()
    if not chart_id:
        return SkillResult(value={"charts": catalog.listing(principal)})
    spec = catalog.spec_for(principal, chart_id)
    if spec is None:
        return SkillResult(ok=False, errors=[f"no saved chart {chart_id!r}; list them with charts.saved"])
    if params.get("draw") is False:
        return SkillResult(value={"id": chart_id, "spec": spec})
    drawn = render({"spec": spec, **{k: params[k] for k in ("width", "height") if params.get(k)}}, ctx)
    if not drawn.ok:
        return drawn
    return SkillResult(value={"id": chart_id, "spec": spec, **drawn.value})


_SPECS = (
    SkillSpec(
        name="charts.suggest",
        fn=suggest,
        description=(
            "Which charts a result can honestly be drawn as, ranked for the question: the data's "
            "profile, the top 2-3 chart kinds with a one-line reason each and a ChartSpec 2.0 bound "
            "to the data, every other kind that also fits, and why each other kind does not. "
            "Deterministic; a kind the data cannot support is never offered."
        ),
        inputs={
            "result": "the data: {series:[{name,unit,x,y}]}, {rows:[...]}, {value,unit,min,max,target} "
            "or {name,children:[...]}",
            "question": "what was asked, to rank by its intent (optional)",
            "prefer": "kinds to put first, within those that fit (optional)",
            "reference": "{min,max,target} the value is read against (optional)",
            "title": "the chart's title (optional)",
            "width": "the width it will be drawn at, in px (optional)",
            "data_ref": "a held result, instead of 'result' (optional)",
        },
        side_effects=False,
        idempotent=True,
        risk="read",
        cost_class="lookup",
        surfaces=("cli", "mcp", "agent_tool", "skill_md"),
    ),
    SkillSpec(
        name="charts.render",
        fn=render,
        description=(
            "Draw a ChartSpec 2.0 with the platform renderer: SVG, the controls' resolved state, "
            "and notes. The one renderer every surface draws with."
        ),
        inputs={
            "spec": "a ChartSpec 2.0 document with inline data",
            "state": "control values by id (optional)",
            "width": "px (optional)",
            "height": "px (optional)",
            "hide": "series ids not to draw; each is still listed in the readout, not visible (optional)",
            "only": "series ids to draw alone (optional)",
            "add": ("series to lay over the chart, each {ref: 'feed:channel', label?, unit?, scale?, "
                    "axis?: left|right|auto}; what cannot be added is answered in 'refused' (optional)"),
            "view": ("the box to draw a scatter over, {x: [lo, hi], y: [lo, hi]}, either axis alone; "
                     "a view of the chart, not another chart; one it cannot take is said in a note (optional)"),
            "value_range": ("the range to draw a unit's value axis at, {unit: [low, high]}; for a chart "
                            "that carries its own points as for a group's; one that cannot be an axis "
                            "is said in a note (optional)"),
        },
        side_effects=False,
        idempotent=True,
        risk="read",
        cost_class="lookup",
        surfaces=("cli", "mcp", "skill_md"),
    ),
    SkillSpec(
        name="charts.saved",
        fn=saved,
        description=(
            "Chart's catalog: the charts you saved (from the Charts page or a chat answer), each "
            "by its stable catalog id; with an id, that chart drawn by the platform renderer, the "
            "same on the page, the CLI and MCP."
        ),
        inputs={
            "id": "a saved chart's catalog id, to draw it (optional; omit to list)",
            "draw": "false to return the saved spec without drawing it (optional; default true)",
            "width": "px (optional)",
            "height": "px (optional)",
        },
        side_effects=False,
        idempotent=True,
        risk="read",
        cost_class="lookup",
        surfaces=("cli", "mcp", "agent_tool", "skill_md"),
    ),
)


_KINDS_SPEC = SkillSpec(
    name="charts.kinds_group",
    fn=kinds_group,
    description=(
        "Show me every chart kind: one chart of every ChartSpec 2.0 kind drawn from a site's own gold "
        "(lines, tiles, gauge, state, pie, scatter, heatmap, flame of the platform's own timing, 3D), "
        "with a looping replay of a recorded day, offered to every account as a prebuilt group on the Charts page. Each chart reads "
        "gold at draw time; a kind with no real source is labelled SAMPLE."
    ),
    inputs={
        "site": "the site whose gold to draw",
        "replay": "the recorded day to replay, YYYY-MM-DD (optional; the site's default; at least a day old)",
        "config": "the site's chart-kinds TOML, to register it (optional once registered)",
        "dry_run": "build the group and say what it would offer, without registering anything more (optional)",
        "copy": "also save a personal copy on the caller's own Charts page (optional; the registered "
        "group is already shared with every account)",
    },
    side_effects=True,
    idempotent=True,
    risk="reversible-write",
    # Nothing to have done first: a config is registered by the same call that builds the group.
    requires=(),
    cost_class="lookup",
    surfaces=("cli", "mcp", "agent_tool", "skill_md"),
)


_ROLE_SPEC = SkillSpec(
    name="charts.role_group",
    fn=role_group,
    description=(
        "Offer a product's chart template on this node, filled by the site's map from roles to its "
        "own channels: a prebuilt group with a day picker, every chart drawn from gold for the chosen "
        "day in the site's time zone. Charts whose roles the site does not map are left out and named."
    ),
    inputs={
        "config": "the site's role-group TOML: template, site, roles, sources.day, timezone, kind, visibility",
        "config_dir": "a folder: every role-group TOML in it is registered in one call (instead of config)",
        "dry_run": "check the template and the role map and say what it would offer, without registering (optional)",
        "check_source": "also read the days with readings now, and say when the source cannot be read from "
                        "here; registering itself reads nothing and needs no secret store (optional)",
    },
    side_effects=True,
    idempotent=True,
    risk="reversible-write",
    requires=(),
    cost_class="lookup",
    surfaces=("cli", "mcp", "agent_tool", "skill_md"),
)


_TABLE_SPEC = SkillSpec(
    name="charts.table_group",
    fn=table_group,
    description=(
        "Offer a group of charts drawn from filed tables on this node: a site's TOML names each table by "
        "its name and each chart's kind (table, scatter, line), columns, title and method; registering "
        "resolves the names to the tables the caller can read, and every chart reads gold at draw time "
        "as its reader, with error bars where the table pairs an uncertainty."
    ),
    inputs={
        "config": "the site's table-group TOML: [table_group] id, name, site, kind, visibility; [tables]; [[charts]]",
        "dry_run": "resolve and check everything, and register nothing (optional)",
    },
    side_effects=True,
    idempotent=True,
    risk="reversible-write",
    requires=(),
    cost_class="lookup",
    surfaces=("mcp", "agent_tool", "skill_md"),
)


_PREBUILT_SPEC = SkillSpec(
    name="charts.prebuilt_groups",
    fn=prebuilt_groups,
    description=(
        "The prebuilt groups this node provides on the Charts page: shared by every account with access, "
        "never copied into anybody's saved views; open one like any group. Each says its kind (demo, "
        "site) and whether the navigation shows it (shown, hidden)."
    ),
    inputs={},
    side_effects=False,
    idempotent=True,
    risk="read",
    cost_class="lookup",
    surfaces=("cli", "mcp", "agent_tool", "skill_md"),
)


_CHANNELS_SPEC = SkillSpec(
    name="charts.channels",
    fn=channels,
    description=(
        "Find a site's channels by part of a name, a label, a feed or a unit, best match first: what a "
        "chart group's own source can serve, joined to this node's published catalogue. Each says its "
        "ref (feed:channel), label, short name, unit, whether it is measured or modelled, and when it "
        "was last seen. Pass a ref to charts.render's 'add' to lay it over a chart."
    ),
    inputs={
        "site": "the site whose channels to search",
        "q": "what was typed; every word must be found (optional: none lists every channel)",
        "group": "a chart group's id: only what that group's own source serves (optional)",
        "limit": "how many to answer, at most 200 (optional, 20)",
    },
    side_effects=False,
    idempotent=True,
    risk="read",
    cost_class="lookup",
    surfaces=("cli", "mcp", "agent_tool", "skill_md"),
)


_EVENTS_SPEC = SkillSpec(
    name="charts.events",
    fn=events,
    description=(
        "A site's timeline events over a window, from at most two event families: what the system was "
        "doing (steady, transition, notable, fault, off) as intervals and instants, each with its kind, "
        "label, note, confidence and basis. Each family keeps its slot (0 or 1), the layer a chart draws "
        "it in. A third family is refused with the reason."
    ),
    inputs={
        "site": "the site whose events to read",
        "from": "the window's start, an ISO 8601 instant with its offset",
        "to": "the window's end, an ISO 8601 instant with its offset",
        "families": "event family ids, in layer order, at most 2 (a list, or comma-separated)",
    },
    side_effects=False,
    idempotent=True,
    risk="read",
    cost_class="lookup",
    surfaces=("cli", "mcp", "agent_tool", "skill_md"),
)


_VISIBILITY_SPEC = SkillSpec(
    name="charts.group_visibility",
    fn=group_visibility,
    description=(
        "Show or hide a chart group in the Charts navigation: your own group, or a site's prebuilt "
        "group. A hidden group is still found by search and opened by a link. The demo gallery is "
        "shown or hidden by its flag, charts_demo_gallery."
    ),
    inputs={
        "id": "the group's id or name",
        "visibility": "shown or hidden",
    },
    side_effects=True,
    idempotent=True,
    risk="reversible-write",
    requires=(),
    cost_class="lookup",
    surfaces=("cli", "mcp", "agent_tool", "skill_md"),
)


def bind(registry: SkillRegistry) -> list[str]:
    for spec in _SPECS:
        if not registry.has(spec.name):
            registry.register_skill(spec, mutating=False)
    if not registry.has(_KINDS_SPEC.name):
        registry.register_skill(_KINDS_SPEC, mutating=True)
    if not registry.has(_ROLE_SPEC.name):
        registry.register_skill(_ROLE_SPEC, mutating=True)
    if not registry.has(_TABLE_SPEC.name):
        registry.register_skill(_TABLE_SPEC, mutating=True)
    if not registry.has(_PREBUILT_SPEC.name):
        registry.register_skill(_PREBUILT_SPEC, mutating=False)
    if not registry.has(_VISIBILITY_SPEC.name):
        registry.register_skill(_VISIBILITY_SPEC, mutating=True)
    if not registry.has(_CHANNELS_SPEC.name):
        registry.register_skill(_CHANNELS_SPEC, mutating=False)
    if not registry.has(_EVENTS_SPEC.name):
        registry.register_skill(_EVENTS_SPEC, mutating=False)
    return [s.name for s in (*_SPECS, _KINDS_SPEC, _ROLE_SPEC, _PREBUILT_SPEC, _VISIBILITY_SPEC, _CHANNELS_SPEC,
                             _EVENTS_SPEC)]


register = bind


def bind_default() -> SkillRegistry:
    registry = default_registry()
    bind(registry)
    return registry


__all__ = ["bind", "bind_default", "channels", "group_visibility", "kinds_group", "prebuilt_groups", "register", "render", "role_group", "suggest",
           "table_group"]
