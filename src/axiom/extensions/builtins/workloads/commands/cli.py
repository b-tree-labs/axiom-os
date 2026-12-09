# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``workloads <verb>``: a thin wrapper over the skills (ADR-056).

Two verbs, both of which only read: ``list`` and ``show``. Each builds the
parameters, invokes ``workloads.<verb>`` through the registry and prints what
the skill returned. No verb offers, admits or cancels.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
from axiom.infra.skills import SkillContext, SkillRegistry

VERBS = ("list", "show")


def _cli_name() -> str:
    try:
        from axiom.infra.brand import cli_name

        return cli_name()
    except Exception:  # noqa: BLE001 - the brand is cosmetic here
        return "axi"


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=f"{_cli_name()} workloads", description="Delegated work offered to this node (read only)"
    )
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="verb", metavar="verb")
    ls = sub.add_parser("list", help="the workloads offered here and what became of each")
    ls.add_argument("--state", default="", help="only workloads in this state")
    ls.add_argument("--target", default="", help="only workloads placed on this execution target")
    ls.add_argument("--limit", type=int, default=None, help="at most this many, newest first")
    sh = sub.add_parser("show", help="one workload: its admission decision and its history")
    sh.add_argument("id", help="the workload id")
    return p


def _params(args: argparse.Namespace) -> dict[str, Any]:
    if args.verb == "show":
        return {"id": args.id}
    return {k: v for k, v in (("state", args.state), ("target", args.target), ("limit", args.limit)) if v}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if not args.verb:
        build_parser().print_help()
        return 2
    from axiom.infra.paths import get_user_state_dir

    from ..skills import bind

    registry = SkillRegistry()
    bind(registry)
    ctx = SkillContext(
        registry=registry, state_dir=get_user_state_dir(), logger=logging.getLogger("axi.workloads")
    )
    result = invoke_capability(registry, f"workloads.{args.verb}", _params(args), ctx, surface=CLI_SURFACE)
    if not result.ok:
        print("\n".join(result.errors), file=sys.stderr)
        return 1
    value = result.value if isinstance(result.value, dict) else {"value": result.value}
    print(json.dumps(value, indent=2, default=str) if args.json else value.get("text", ""))
    return 0


__all__ = ["VERBS", "build_parser", "main"]
