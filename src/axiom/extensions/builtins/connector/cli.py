# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``axi connector`` — top-level CLI for the cross-cutting connector primitive.

Per ADR-056: every verb is a thin argparse → ``params`` dict → skill
invocation. Logic lives in ``skills/*.py``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from typing import Any

from axiom.infra.paths import get_user_state_dir
from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
from axiom.infra.skills import SkillContext, SkillResult

from . import skills as connector_skills

_PROG = "axi connector"


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=_PROG,
        description="Manage external connectors (add / status / reconnect / reload / roles).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="emit the SkillResult as JSON (stable for piping)",
    )
    sub = p.add_subparsers(dest="verb", required=True)

    # ---- add -----------------------------------------------------------
    cadd = sub.add_parser(
        "add",
        help="Interactive wizard: configure a new connector instance.",
    )
    cadd.add_argument(
        "vendor",
        help="Vendor name (slack | mattermost | teams | email | twilio-sms).",
    )
    cadd.add_argument(
        "--name", default="default",
        help="Sub-slug for this connector instance (e.g. workspace name).",
    )
    cadd.add_argument(
        "--no-test-send", dest="no_test_send", action="store_true",
        help="Skip the post-install test send (CI / fully-scripted setup).",
    )

    # ---- status --------------------------------------------------------
    cstatus = sub.add_parser(
        "status",
        help="Show last-known outcome per registered connector.",
    )
    cstatus.add_argument(
        "connector", nargs="?",
        help="Optional: filter to one connector by name (e.g. slack).",
    )

    # ---- reconnect -----------------------------------------------------
    creconnect = sub.add_parser(
        "reconnect",
        help="Surface connectors needing reconnect + suggested next action.",
    )
    creconnect.add_argument(
        "connector", nargs="?",
        help="Optional: target one connector by name.",
    )

    # ---- roles ---------------------------------------------------------
    sub.add_parser(
        "roles",
        help="Show which connector serves each storage role.",
    )

    # ---- reload --------------------------------------------------------
    creload = sub.add_parser(
        "reload",
        help="Apply changed storage connector configuration without a restart.",
    )
    creload.add_argument(
        "connector", nargs="?",
        help="Optional: reload one connector by name (default: all).",
    )

    # ---- sync ----------------------------------------------------------
    csync = sub.add_parser(
        "sync",
        help="Run or report the sync of memory-store connections (read-only on the source).",
    )
    csync.add_argument(
        "action", nargs="?", choices=["run", "status", "enable", "disable"], default="status",
        help="run: sync now (only what changed); status: state of each connection; "
        "enable/disable: schedule it (or stop) through the platform scheduler.",
    )
    csync.add_argument(
        "--harness", action="append",
        help="Limit to one store (claude-code, codex, gemini-cli; repeatable).",
    )
    csync.add_argument(
        "--root", action="append",
        help="Project folder for a rules-file tool (cursor, cline, continue, roo; repeatable).",
    )
    csync.add_argument("--every", type=int, help="Minutes between scheduled runs (enable).")
    csync.add_argument("--budget", type=float, help="Seconds one run may take.")
    csync.add_argument(
        "--dry-run", dest="dry_run", action="store_true", default=None,
        help="run: show what would change without writing anything.",
    )

    return p


def _args_to_params(args: argparse.Namespace) -> dict[str, Any]:
    return {
        k: v for k, v in vars(args).items()
        if k not in ("verb", "json") and v is not None
    }


def _build_ctx() -> SkillContext:
    return SkillContext(
        registry=connector_skills.bind_default(),
        state_dir=get_user_state_dir(),
        logger=logging.getLogger("axi.connector"),
        user_prompt=None,
    )


def _print_sync(value: dict[str, Any]) -> None:
    from axiom.infra.cli_format import SQUARE, Column, table, terminal_width

    if value["sync"] == "schedule":
        print(
            "Memory sync is scheduled every "
            f"{value['interval_minutes']} minutes." if value["action"] == "enabled"
            else "Memory sync is off."
        )
        return
    if value["sync"] == "run":
        if value.get("dry_run"):
            print("Dry run: nothing was written.")
        rows = [
            (r["connection"], r["outcome"], str(r["changed"]), str(r["imported"]),
             str(r["backlog"]), f"{r['duration_s']}s")
            for r in value["results"]
        ]
        cols = ["connection", "result", "changed", "imported", "backlog", "took"]
        notes = [f"{r['connection']}: {r['error']}" for r in value["results"] if r.get("error")]
    else:
        rows = [
            (r["connection"], r["state"], r["reason"], str(r["backlog"]))
            for r in value["connections"]
        ]
        cols = ["connection", "state", "why", "backlog"]
        notes = []
    for line in table(
        rows, [Column(c, wrap=(c == "why")) for c in cols],
        width=terminal_width(reserve=2), headers=True, border=SQUARE,
    ):
        print(line)
    for note in notes:
        print(f"  ! {note}")
    schedule = value.get("schedule")
    if schedule:
        print(f"  schedule: {schedule['state']}. {schedule['detail']}")


def _print_roles(rows: list[dict[str, Any]]) -> None:
    from axiom.infra.cli_format import Column, table

    cols = [Column("role"), Column("served by"), Column("health"), Column("note", wrap=True)]
    data = [
        (r["role"], r["connector"] or "(absent)", r["health"], r["note"] or "")
        for r in rows
    ]
    for line in table(data, cols, headers=True):
        print(line)


def _print_configured(rows: list[dict[str, Any]]) -> None:
    from .configured import render

    for line in render(rows):
        print(line)


def _emit(result: SkillResult, as_json: bool) -> int:
    if as_json:
        print(json.dumps({
            "ok": result.ok,
            "value": result.value,
            "errors": result.errors,
            "actions_taken": result.actions_taken,
        }, indent=2, default=str))
        return result.exit_code

    if not result.ok:
        for err in result.errors:
            print(f"ERROR: {err}", file=sys.stderr)
        for a in result.actions_taken:
            print(a)
        return result.exit_code

    value = result.value or {}
    resource = value.get("resource")

    if value.get("sync"):
        _print_sync(value)
        return result.exit_code

    # connector.roles — which connector serves each storage role
    if resource == "storage_roles":
        _print_roles(value.get("roles") or [])
        return result.exit_code

    # connector.reload — health per storage connector
    if resource == "storage_connectors":
        from axiom.infra.cli_format import Column, table

        rows = value.get("connectors") or []
        configured = value.get("configured") or []
        if rows:
            cols = [Column("health"), Column("connector"), Column("kind"), Column("detail", wrap=True)]
            for line in table([(r["health"], r["name"], r["kind"], r["reason"]) for r in rows], cols):
                print(line)
        elif not configured:
            print("(no storage connectors configured)")
        if configured:
            _print_configured(configured)
        for problem in value.get("configured_problems") or []:
            print(f"⚠  a connector family could not reload: {problem}")
        if rows or value.get("roles"):
            _print_roles(value.get("roles") or [])
        for a in result.actions_taken:
            print(f"  - {a}")
        return result.exit_code

    # connector.add — wizard outcome
    if resource == "connector":
        vendor = value.get("vendor")
        nm = value.get("name")
        ready = value.get("ready")
        receipt = value.get("test_send_receipt")
        if ready:
            tail = f" (test delivered as {receipt})" if receipt else ""
            print(f"OK {vendor}:{nm} ready{tail}")
        else:
            print(f"{vendor}:{nm} not ready")
        for a in result.actions_taken:
            print(f"  - {a}")
        return result.exit_code

    # status — table
    if "connectors" in value and "reconnect_pending_count" in value:
        connectors = value.get("connectors") or []
        pending = value.get("reconnect_pending") or []
        configured = value.get("configured") or []
        if configured:
            _print_configured(configured)
        for problem in value.get("configured_problems") or []:
            print(f"⚠  a connector family could not report: {problem}")
        if not connectors:
            if not configured:
                print("(no connectors configured, and no connector outcomes recorded yet)")
            return result.exit_code
        if pending:
            print(
                f"⚠  {len(pending)} connector(s) need reconnect: "
                + ", ".join(p["connector"] for p in pending)
            )
        from axiom.infra.cli_format import SQUARE, Column, table, terminal_width

        print(f"{len(connectors)} connector(s):")
        rows = []
        for c in connectors:
            marker = "✓" if c["ok"] else ("⟳" if c["reconnect_required"] else "✗")
            note = ""
            if c.get("status_code"):
                note = f"status={c['status_code']}"
            if c.get("error"):
                note = f"{note}  ({c['error']})" if note else f"({c['error']})"
            rows.append((marker, c["connector"], str(c["observed_at"]), note))
        # `{connector:<14}` pads to a guess; an error message appended to the
        # end of a padded line runs off the terminal with nothing to catch it.
        for line in table(
            rows,
            [Column(""), Column("connector"), Column("observed"), Column("note", wrap=True)],
            width=terminal_width(reserve=2),
            headers=True,
            border=SQUARE,
        ):
            print(line)
        return result.exit_code

    # status — single connector
    if value.get("found") is True and value.get("configured"):
        _print_configured([value["configured"]])
        if not value.get("outcome"):
            return result.exit_code
    if value.get("found") is True and value.get("outcome"):
        o = value["outcome"]
        marker = "✓" if o["ok"] else ("⟳" if o["reconnect_required"] else "✗")
        print(f"{marker} {o['connector']} (last observed {o['observed_at']})")
        if o.get("status_code"):
            print(f"   status_code: {o['status_code']}")
        if o.get("error"):
            print(f"   error: {o['error']}")
        if o.get("vendor_code"):
            print(f"   vendor_code: {o['vendor_code']}")
        return result.exit_code
    if value.get("found") is False:
        print(value.get("note") or "no record")
        return result.exit_code

    # reconnect — pending list
    if "reconnect_pending_count" in value and "pending" in value:
        pending = value["pending"]
        if not pending:
            print(value.get("note") or "nothing to reconnect")
            return result.exit_code
        print(f"{len(pending)} connector(s) need reconnect:")
        for row in pending:
            print(f"  ⟳ {row['connector']}")
            print(f"    last error: {row.get('last_error') or '(none)'}")
            print(f"    next:       {row['next_action']}")
        return result.exit_code

    # reconnect — single connector action
    if value.get("needs_reconnect") is True and "next_action" in value:
        print(f"⟳ {value['connector']}: reconnect required")
        if value.get("last_error"):
            print(f"  last error: {value['last_error']}")
        print(f"  next: {value['next_action']}")
        return result.exit_code
    if value.get("needs_reconnect") is False:
        print(value.get("note") or f"{value.get('connector', '?')} is healthy")
        return result.exit_code

    print(json.dumps(value, indent=2, default=str))
    return result.exit_code


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    ctx = _build_ctx()
    params = _args_to_params(args)
    skill = f"connector.{args.verb}"
    try:
        result = invoke_capability(ctx.registry, skill, params, ctx, surface=CLI_SURFACE)
    except KeyError as exc:
        result = SkillResult(ok=False, errors=[f"unknown verb: {exc}"])
    return _emit(result, args.json)


# AEOS manifest alias.
cli = main


if __name__ == "__main__":
    raise SystemExit(main())
