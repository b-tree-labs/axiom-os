# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0

"""`axi identity` CLI — thin dispatcher over the identity skills (ADR-056).

Runnable directly: ``python -m axiom.extensions.builtins.identity.cli whoami``.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Optional

from axiom.extensions.builtins.identity.skills import init, status, whoami


def _brand_cli() -> str:
    """The command the operator actually typed.

    These lines said "axi" unconditionally, so a consumer distribution's CLI
    told the operator to run a command that does not exist on their machine.
    """
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name
    except Exception:  # noqa: BLE001
        return "axi"

_SKILLS = {"whoami": whoami, "status": status, "init": init}


def _context():
    from axiom.infra.principal import resolve_principal
    from axiom.infra.skills import SkillContext

    return SkillContext(
        registry=None,
        state_dir=Path("."),
        logger=logging.getLogger("identity"),
        principal=resolve_principal(),
    )


_COMMANDS = (
    ("whoami", "show the acting principal"),
    ("status", "principal + posture + node floor"),
    ("init", "create/load the local principal keypair"),
    ("drift", "other spellings of your name in your memory, and what the daily fold will do"),
    ("merge", "fold one spelling into another now (or undo a fold run)"),
)


def command_names() -> list[str]:
    return [name for name, _ in _COMMANDS]


def _fold(params: dict) -> int:
    from axiom.extensions.builtins.memory.skills.fold_identities import fold_identities_skill

    result = fold_identities_skill(params, None)
    print(json.dumps(result.value, indent=2, sort_keys=True))
    for err in result.errors:
        print(f"error: {err}")
    return result.exit_code


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(prog=f"{_brand_cli()} identity", description="Local principal identity.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    parsers = {name: sub.add_parser(name, help=help_text) for name, help_text in _COMMANDS}
    merge = parsers["merge"]
    merge.add_argument("spelling", nargs="?", help="the spelling to fold")
    merge.add_argument("--into", default=None, help="the name to fold it into (default: your pinned name)")
    merge.add_argument("--dry-run", action="store_true", help="report what would move; change nothing")
    merge.add_argument("--undo", default=None, metavar="RUN_ID", help="put back what a fold run moved")

    args = ap.parse_args(argv)
    if args.cmd == "drift":
        return _fold({"dry_run": True})
    if args.cmd == "merge":
        if args.undo:
            return _fold({"undo": args.undo})
        if not args.spelling:
            ap.error("merge needs a spelling, or --undo RUN_ID")
        return _fold({"only": [args.spelling], "owner": args.into, "dry_run": args.dry_run})
    result = _SKILLS[args.cmd]({}, _context())
    print(json.dumps(result.value, indent=2, sort_keys=True))
    for err in result.errors:
        print(f"error: {err}")
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
