# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``axi corral``: thin argparse over the Corral read skills (ADR-056). The CLI holds no logic.

    axi corral list [--kind K] [--type T] [--state S]     # records and their states
    axi corral show corral:<name>@<revision>              # one revision
    axi corral kinds                                      # the kinds records may take
    axi corral lookup --kind K [--class C] [--capability X] [--label L] [--local-only]

``--json`` prints the skill's value unchanged.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from axiom.infra.branding import get_branding
from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
from axiom.infra.skills import SkillContext


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog=f"{get_branding().cli_name} corral",
                                description="The one registry of what this node can run, and the one lookup.")
    p.add_argument("--json", action="store_true", help="print the skill's value as JSON")
    sub = p.add_subparsers(dest="verb", required=True)
    ls = sub.add_parser("list", help="records and their lifecycle states")
    ls.add_argument("--kind")
    ls.add_argument("--type", dest="record_type")
    ls.add_argument("--state")
    ls.add_argument("--name")
    ls.add_argument("-n", "--limit", type=int, default=200)
    sh = sub.add_parser("show", help="one revision, by ref")
    sh.add_argument("ref")
    sub.add_parser("kinds", help="the kinds records may be registered under")
    lk = sub.add_parser("lookup", help="the one lookup; writes a receipt")
    lk.add_argument("--kind", required=True)
    lk.add_argument("--class", dest="model_class", default="")
    lk.add_argument("--capability", action="append", default=[])
    lk.add_argument("--label", action="append", default=[])
    lk.add_argument("--prompt-size", type=int, default=0, help="prompt size, in tokens")
    lk.add_argument("--budget-usd", type=float)
    lk.add_argument("--local-only", action="store_true")
    return p


def params_for(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    if args.verb == "list":
        return "corral.list", {k: v for k, v in {"kind": args.kind, "record_type": args.record_type,
                                                 "state": args.state, "name": args.name,
                                                 "limit": args.limit}.items() if v}
    if args.verb == "show":
        return "corral.show", {"ref": args.ref}
    if args.verb == "kinds":
        return "corral.kinds", {}
    params: dict[str, Any] = {"kind": args.kind, "model_class": args.model_class, "capabilities": args.capability,
                              "labels": args.label, "prompt_size": args.prompt_size,
                              "local_only": args.local_only}
    if args.budget_usd is not None:
        params["budget_usd"] = args.budget_usd
    return "corral.lookup", params


def render(capability: str, value: dict[str, Any]) -> str:
    from axiom.infra.cli_format import Column, table

    if capability == "corral.list":
        rows = [(r["ref"], r["record_type"], r["kind"], r["state"] or "-", r["title"]) for r in value["records"]]
        lines = [f"{value['count']} record(s)"]
        if rows:
            lines += table(rows, [Column(header="REF"), Column(header="TYPE"), Column(header="KIND"),
                                  Column(header="STATE"), Column(header="TITLE", wrap=True)], headers=True)
        lines += [f"! {p}" for p in value.get("problems") or ()]
        return "\n".join(lines)
    if capability == "corral.kinds":
        rows = [(k["id"], k["policy"], ",".join(k["record_types"]), str(k["schema_version"]), k["title"])
                for k in value["kinds"]]
        return "\n".join(table(rows, [Column(header="KIND"), Column(header="POLICY"), Column(header="RECORD TYPES"),
                                      Column(header="V"), Column(header="TITLE", wrap=True)], headers=True))
    if capability == "corral.show":
        r = value["revision"]
        lines = [f"{r['ref']}  {r['record_type']}  {r['kind']} v{r['kind_schema_version']}  state={value['state']}",
                 f"  {r['title']}", f"  owner {r['owner']}  labels {', '.join(r['labels'])}  source {r['source']}"]
        lines += [f"  artifact {a['role']}: {a['uri']}" for a in r["artifacts"]]
        lines += [f"  {t['at']}  {t['from'] or '-'} -> {t['to']}  by {t['by']}" for t in value["transitions"]]
        return "\n".join(lines)
    lines = []
    if value.get("refusal"):
        lines.append(f"refused: {value['refusal']}")
    for i, row in enumerate(value.get("ranking") or ()):
        lines.append(f"{i + 1}. {row['trained_model']} on {row['target']}  score {row['score']:g}")
    lines += [f"removed {r['ref']}: {r['reason']}" for r in value.get("removed") or ()]
    lines += [f"! {w}" for w in value.get("warnings") or ()]
    lines.append(f"receipt {value.get('receipt')}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
        if argv and argv[0] == "corral":
            argv = argv[1:]
    args = build_parser().parse_args(argv)
    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.skills import SkillRegistry

    from .skills import bind

    registry = SkillRegistry()
    bind(registry)
    ctx = SkillContext(registry=registry, state_dir=get_user_state_dir(), logger=logging.getLogger("axi.corral"))
    capability, params = params_for(args)
    result = invoke_capability(registry, capability, params, ctx, surface=CLI_SURFACE)
    if not result.ok:
        print("\n".join(result.errors), file=sys.stderr)
        return result.exit_code
    print(json.dumps(result.value, indent=2, default=str) if args.json else render(capability, result.value))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
