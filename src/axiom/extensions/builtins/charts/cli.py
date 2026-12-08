# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``axi charts`` — thin argparse over the ``charts.*`` capabilities (ADR-056)."""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from axiom.infra.branding import get_branding
from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
from axiom.infra.skills import SkillContext


def build_parser() -> argparse.ArgumentParser:
    cli = get_branding().cli_name
    p = argparse.ArgumentParser(prog=f"{cli} charts", description="Charts from data: which kinds fit, and the drawing.")
    sub = p.add_subparsers(dest="verb", required=True)
    s = sub.add_parser("suggest", help="which charts a result can be drawn as, ranked for a question")
    s.add_argument("result", help="a JSON file of the result, or - for stdin")
    s.add_argument("-q", "--question", default="", help="what was asked, to rank by")
    s.add_argument("--prefer", default="", help="kinds to put first, comma-separated (only those that fit)")
    s.add_argument("--json", action="store_true", help="the whole block, machine-readable")
    r = sub.add_parser("render", help="draw a ChartSpec 2.0 to SVG")
    r.add_argument("spec", help="a JSON file of the spec, or - for stdin")
    r.add_argument("-o", "--out", default="-", help="where the SVG goes (default stdout)")
    r.add_argument("--width", type=int, default=None)
    v = sub.add_parser("saved", help="your saved charts by catalog id; with an id, draw that one")
    v.add_argument("id", nargs="?", default="", help="a saved chart's catalog id")
    v.add_argument("--json", action="store_true", help="the whole result, machine-readable")
    v.add_argument("--width", type=int, default=None)
    k = sub.add_parser("kinds-group", help="one chart of every kind from a site's own gold, offered to every account as a prebuilt group")
    k.add_argument("--site", required=True, help="the site whose gold to draw")
    k.add_argument("--replay", default="", help="the recorded day to replay, YYYY-MM-DD (at least a day old)")
    k.add_argument("--config", default="", help="the site's chart-kinds TOML (registers it; needed once)")
    k.add_argument("--account", default="",
                   help="also save a personal COPY for this Charts account (the registered group is "
                        "already shared with every account)")
    k.add_argument("--dry-run", action="store_true", help="build the group and say what it would save")
    k.add_argument("--json", action="store_true", help="the whole result, machine-readable")
    g = sub.add_parser("role-group", help="a product's chart template filled by a site's role map, with a day "
                       "picker, offered to every account as a prebuilt group")
    which = g.add_mutually_exclusive_group(required=True)
    which.add_argument("--config", default="", help="the site's role-group TOML (registers it)")
    which.add_argument("--config-dir", default="", help="a folder: registers every role-group TOML in it")
    g.add_argument("--dry-run", action="store_true",
                   help="check the template and the role map and say what it would offer; registers nothing")
    g.add_argument("--check-source", action="store_true",
                   help="also read the days with readings now (registering alone reads nothing and needs "
                        "no secret store)")
    g.add_argument("--json", action="store_true", help="the whole result, machine-readable")
    gl = sub.add_parser("groups", help="the chart groups this node provides: kind (demo, site) and shown or hidden")
    gl.add_argument("--json", action="store_true", help="the whole result, machine-readable")
    gv = sub.add_parser("group-visibility", help="show or hide a group in the Charts navigation (search and links still open it)")
    gv.add_argument("id", help="the group's id or name")
    gv.add_argument("visibility", choices=("shown", "hidden"))
    gv.add_argument("--account", default="", help="the Charts account whose own group this is")
    ev = sub.add_parser("events", help="a site's timeline events over a window, from at most two event families")
    ev.add_argument("--site", required=True, help="the site whose events to read")
    ev.add_argument("--from", dest="start", required=True, help="the window's start, an ISO instant with its offset")
    ev.add_argument("--to", dest="end", required=True, help="the window's end, an ISO instant with its offset")
    ev.add_argument("--family", action="append", default=[], help="an event family id, in layer order (at most 2)")
    ev.add_argument("--json", action="store_true", help="the whole result, machine-readable")
    return p


def render_events(value: dict[str, Any]) -> str:
    if value.get("refused"):
        return f"Refused: {value['refused']['reason']}"
    titles = {f["id"]: f["title"] for f in value.get("families") or []}
    lines = [f"{f['title']} ({f['id']}, layer {f['slot'] + 1})" for f in value.get("families") or []]
    for i in value.get("items") or []:
        span = i["start"] + (" .. " + i["end"] if i["end"] else " .. (running)" if i["open"] else "")
        lines.append(f"  {span}  {titles.get(i['family'], i['family'])}: {i['label']} [{i['role']}]")
    return "\n".join(lines) or "No event families asked for."


def _role_lines(value: dict[str, Any]) -> list[str]:
    days = (f"opens on {value['day']}, {len(value['days'])} day(s) with readings" if "days" in value
            else "its days with readings are read when the page asks")
    head = (f"{value['group']}: {len(value['charts'])} charts, {days}"
            + (", prebuilt for every account" if value.get("registered") else " (dry run: nothing registered)"))
    lines = [head, "  charts: " + ", ".join(value["charts"])]
    if value.get("omitted"):
        lines.append("  left out (the site maps none of their roles): " + ", ".join(value["omitted"]))
    return lines


def render_roles(value: dict[str, Any]) -> str:
    if "groups" in value:
        lines = [line for g in value["groups"] for line in [f"{g['file']}:", *("  " + row for row in _role_lines(g))]]
        if value.get("skipped"):
            lines.append("not role groups, passed over: " + ", ".join(value["skipped"]))
        if not value["groups"] and not value.get("failed"):
            lines.append(f"No role-group TOML in {value['folder']}.")
    else:
        lines = _role_lines(value)
    return "\n".join([*lines, "", "Next: open Charts, Groups, Prebuilt; pick a day above the charts."])


def render_kinds(value: dict[str, Any]) -> str:
    from axiom.infra.cli_format import Column, table

    kinds = value.get("kinds") or []
    sample = set(value.get("sample") or [])
    head = (f"{value['group']}: {len(kinds)} charts, replay of {value['replay']}"
            + (f", prebuilt for every account; a copy saved for {value['principal']}" if value.get("saved")
               else ", prebuilt for every account" if value.get("shared") else " (dry run: nothing registered)"))
    rows = [(k, "SAMPLE" if k in sample else "", value["origins"].get(k, "")) for k in kinds]
    body = table(rows, [Column("kind"), Column("label"), Column("reads", wrap=True)])
    return "\n".join([head, *body, "", "Next: open Charts, Groups, Prebuilt; press Play on any replayed chart."])


def _read(path: str) -> Any:
    text = sys.stdin.read() if path == "-" else Path(path).read_text(encoding="utf-8")
    return json.loads(text)


def render_suggestions(value: dict[str, Any]) -> str:
    if not value.get("suggestions"):
        return f"No chart: {value.get('quiet') or 'nothing here draws honestly'}."
    lines = [f"Profile: {value['profile']['form']}, {value['profile']['series']} series, "
             f"{value['profile']['rows']} rows; intents: {', '.join(value.get('intents') or []) or 'none'}"]
    for i, s in enumerate(value["suggestions"], 1):
        lines.append(f"  {i}. {s['label']}: {s['reason']}")
    more = [m["label"] for m in value.get("more") or []]
    if more:
        lines.append(f"  also fits: {', '.join(more)}")
    lines.append(f"\nNext: draw one with `{get_branding().cli_name} charts suggest <file> --json` and "
                 f"`{get_branding().cli_name} charts render`.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
        if argv and argv[0] == "charts":
            argv = argv[1:]
    args = build_parser().parse_args(argv)
    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.skills import SkillRegistry

    from .skills import bind

    registry = SkillRegistry()
    bind(registry)
    extra: dict[str, Any] = {}
    # The node's own CLI, acting for a Charts account on this install's store. Listing the node's
    # groups is the same for every account, so the local terminal stands in for one.
    who = getattr(args, "account", "") or ("cli:local" if args.verb in ("groups", "events") else "")
    if who:
        from axiom.infra.principal import PrincipalContext

        extra["principal"] = PrincipalContext(handle=who)
    ctx = SkillContext(registry=registry, state_dir=get_user_state_dir(), logger=logging.getLogger("axi.charts"),
                       **extra)
    if args.verb == "kinds-group":
        kparams: dict[str, Any] = {"site": args.site}
        if args.account:
            kparams["copy"] = True
        for key in ("replay", "config"):
            if getattr(args, key):
                kparams[key] = getattr(args, key)
        if args.dry_run:
            kparams["dry_run"] = True
        result = invoke_capability(registry, "charts.kinds_group", kparams, ctx, surface=CLI_SURFACE)
        if not result.ok:
            print("\n".join(result.errors), file=sys.stderr)
            return result.exit_code or 1
        value = {k: v for k, v in result.value.items() if k != "group_document"}
        print(json.dumps(value, indent=2) if args.json else render_kinds(value))
        return 0
    if args.verb == "role-group":
        gparams: dict[str, Any] = {"config_dir": args.config_dir} if args.config_dir else {"config": args.config}
        if args.dry_run:
            gparams["dry_run"] = True
        if args.check_source:
            gparams["check_source"] = True
        result = invoke_capability(registry, "charts.role_group", gparams, ctx, surface=CLI_SURFACE)
        if not result.ok:
            print("\n".join(result.errors), file=sys.stderr)
            return result.exit_code or 1
        value = {k: v for k, v in result.value.items() if k != "group_document"}
        if "groups" in value:
            value["groups"] = [{k: v for k, v in g.items() if k != "group_document"} for g in value["groups"]]
        print(json.dumps(value, indent=2) if args.json else render_roles(value))
        # A folder registers what it can and names each file it could not; the call still fails.
        for f in value.get("failed") or []:
            print(f"{f['file']}: {f['error']}", file=sys.stderr)
        return 1 if value.get("failed") else 0
    if args.verb in ("groups", "group-visibility"):
        name = "charts.prebuilt_groups" if args.verb == "groups" else "charts.group_visibility"
        gparams: dict[str, Any] = {} if args.verb == "groups" else {"id": args.id, "visibility": args.visibility}
        result = invoke_capability(registry, name, gparams, ctx, surface=CLI_SURFACE)
        if not result.ok:
            print("\n".join(result.errors), file=sys.stderr)
            return result.exit_code or 1
        if args.verb == "group-visibility":
            v = result.value
            print(f"{v['id']} ({v['kind']}) is {v['visibility']} in the Charts navigation"
                  + ("; search and a link still open it." if v["visibility"] == "hidden" else "."))
        elif args.json:
            print(json.dumps([{k: g.get(k) for k in ("id", "name", "kind", "visibility")} | {"charts": g.get("drawn", 0)}
                              for g in result.value["prebuilt"]], indent=2))
        else:
            rows = result.value["prebuilt"]
            print("\n".join(f"{g['id']}  {g['name']}  [{g.get('kind')}, {g.get('visibility')}]  "
                            f"{g.get('drawn', 0)} charts" for g in rows) or "No prebuilt groups.")
        return 0
    if args.verb == "events":
        result = invoke_capability(registry, "charts.events", {"site": args.site, "from": args.start, "to": args.end,
                                                                "families": list(args.family)}, ctx, surface=CLI_SURFACE)
        if not result.ok:
            print("\n".join(result.errors), file=sys.stderr)
            return result.exit_code or 1
        value = result.value
        if value.get("refused"):
            print(json.dumps(value, indent=2) if args.json else render_events(value), file=sys.stderr)
            return 1
        print(json.dumps(value, indent=2) if args.json else render_events(value))
        return 0
    if args.verb == "suggest":
        params: dict[str, Any] = {"result": _read(args.result), "question": args.question, "prerender": False}
        if args.prefer:
            params["prefer"] = args.prefer
        result = invoke_capability(registry, "charts.suggest", params, ctx, surface=CLI_SURFACE)
    elif args.verb == "saved":
        params = {"id": args.id} if args.id else {}
        if args.width:
            params["width"] = args.width
        result = invoke_capability(registry, "charts.saved", params, ctx, surface=CLI_SURFACE)
    else:
        params = {"spec": _read(args.spec)}
        if args.width:
            params["width"] = args.width
        result = invoke_capability(registry, "charts.render", params, ctx, surface=CLI_SURFACE)
    if not result.ok:
        print("\n".join(result.errors), file=sys.stderr)
        return result.exit_code or 1
    if args.verb == "suggest":
        print(json.dumps(result.value, indent=2) if args.json else render_suggestions(result.value))
    elif args.verb == "saved":
        value = result.value
        if args.json:
            print(json.dumps(value, indent=2))
        elif "charts" in value:
            rows = value["charts"] or []
            print("\n".join(f"{c['id']}  {c['group']} / {c['title'] or c['kind']}" for c in rows)
                  or "No saved charts.")
        else:
            print(value["svg"])
    else:
        svg = result.value["svg"]
        if args.out == "-":
            print(svg)
        else:
            Path(args.out).write_text(svg, encoding="utf-8")
            print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
