# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``axi gate`` — administer the gate's accounts and API keys.

Per ADR-056 the verbs here are thin wrappers: translate flags → a params dict
and dispatch to ``SkillRegistry.invoke``. All logic lives in the ``gate.*``
skill functions (see ``skills/``). The accounts file is chosen by
``--accounts-file`` or ``$AXIOM_GATE_USERS_FILE``; the API-keys file by
``--keys-file`` or ``$AXIOM_GATE_API_KEYS_FILE``. Writes are picked up live
(mtime hot-reload) — accounts on the next login, API keys on the next
request; no restart.

Verb grammar per AEOS §4.3.1: imperative verb, resource positional —
``axi gate issue api-key --principal @svc:context --scope llm``.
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

from . import skills as gate_skills

_PROG = "axi gate"


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog=_PROG,
        description="Administer the gate's password accounts, API keys and invitations.",
    )
    p.add_argument("--json", action="store_true",
                   help="emit the SkillResult as JSON")
    p.add_argument("--accounts-file",
                   help="accounts JSON file (default: $AXIOM_GATE_USERS_FILE)")
    p.add_argument("--keys-file",
                   help="API-keys JSON file (default: $AXIOM_GATE_API_KEYS_FILE)")
    sub = p.add_subparsers(dest="verb", required=True)

    add = sub.add_parser("adduser", help="Add a password account.")
    add.add_argument("email", help="the account's email (the login + identity)")
    add.add_argument("--role", action="append", metavar="ROLE",
                     help="grant a role (repeatable); e.g. --role site-admin")
    add.add_argument("--apply-bundle", action="store_true",
                     help="resolve --role through the registered role bundles "
                          "and store the union of their scopes on the account "
                          "(attributes.bundle_scopes)")
    add.add_argument("--name", help="display name")
    add.add_argument("--password",
                     help="set the password (default: generate a strong one "
                          "and print it once)")
    add.add_argument("--user-id",
                     help="stable principal id (default: the email)")
    add.add_argument("--site",
                     help="the site (tenant) this account belongs to — the "
                          "':context' of its principal (default: $AXIOM_SITE)")
    add.add_argument("--force", action="store_true",
                     help="overwrite an existing account with this email")

    rst = sub.add_parser("resetpw", help="Reset an existing account's password.")
    rst.add_argument("email", help="the account to reset")
    rst.add_argument("--password",
                     help="set the new password (default: generate + print once)")

    rol = sub.add_parser(
        "role",
        help="Set, add or remove roles on one account, or on every holder of a role.")
    rol.add_argument("email", nargs="?", help="the account to change")
    rol.add_argument("--where-role", metavar="ROLE",
                     help="instead of one account: every account holding ROLE")
    rol.add_argument("--set", action="append", metavar="ROLE",
                     help="replace the roles with these (repeatable)")
    rol.add_argument("--add", action="append", metavar="ROLE", help="add a role (repeatable)")
    rol.add_argument("--remove", action="append", metavar="ROLE", help="remove a role (repeatable)")

    mem = sub.add_parser(
        "member",
        help="Add a person to a site, remove them, or list a site's members.")
    mem.add_argument("action", choices=["add", "remove", "list"])
    mem.add_argument("email", nargs="?", help="the account")
    mem.add_argument("--site", metavar="SITE", help="the site the membership is in")
    mem.add_argument("--role", action="append", metavar="ROLE",
                     help="a role the person holds at that site (repeatable)")

    sus = sub.add_parser(
        "suspend",
        help="End a person's sessions and refuse their keys at once (nothing is revoked).")
    sus.add_argument("email", help="the account to suspend")
    sus.add_argument("--reason", help="why, kept on the account for the audit trail")
    res = sub.add_parser(
        "reinstate", help="Let a suspended person back in: the same session and keys work again.")
    res.add_argument("email", help="the account to reinstate")

    lst = sub.add_parser(
        "list", help="List accounts or API keys (never prints hashes).")
    lst.add_argument("resource", nargs="?", default="accounts",
                     choices=["accounts", "api-keys", "invitations"],
                     help="what to list (default: accounts)")
    lst.add_argument("--invitations-file",
                     help="where invitations are recorded "
                          "(default: beside the API-keys file)")

    iss = sub.add_parser(
        "issue",
        help="Issue a bearer API key bound to a NON-human API principal.")
    iss.add_argument("resource", choices=["api-key"],
                     help="the credential kind to issue")
    iss.add_argument("--principal", required=True,
                     help="the service principal the key acts as "
                          "(matrix-style @name:context, e.g. @svc:site)")
    iss.add_argument("--scope", action="append", metavar="MOUNT[:VERB]",
                     help="grant a scope (repeatable): a composed-app mount, "
                          "optionally narrowed to read|invoke|access "
                          "(e.g. --scope llm --scope rag:read); required "
                          "unless --role + --apply-bundle supply the scopes")
    iss.add_argument("--role", action="append", metavar="ROLE",
                     help="with --apply-bundle: a registered role bundle "
                          "whose scopes the key receives (repeatable)")
    iss.add_argument("--apply-bundle", action="store_true",
                     help="resolve --role through the registered role bundles "
                          "and issue the key with the union of their scopes "
                          "(plus any explicit --scope grants)")
    iss.add_argument("--name", help="what this key is for (free-form note)")
    iss.add_argument("--site",
                     help="bind the key to a site (tenant): becomes, or must "
                          "equal, the principal's ':context' (default: $AXIOM_SITE)")
    iss.add_argument("--until", metavar="DATE",
                     help="when the key ends by itself: YYYY-MM-DD (the end of "
                          "that day, UTC) or an ISO 8601 time. The key records "
                          "its end and who issued it; after the end it resolves "
                          "as no key")

    rvk = sub.add_parser(
        "revoke",
        help="Revoke an issued API key, or an invitation not yet redeemed "
             "(effective immediately).")
    rvk.add_argument("resource", choices=["api-key", "invitation"],
                     help="the credential kind to revoke")
    rvk.add_argument("target_id", metavar="ID",
                     help="the key id (from issue / list api-keys) or the "
                          "invitation id (from invite / list invitations)")
    rvk.add_argument("--invitations-file",
                     help="where invitations are recorded "
                          "(default: beside the API-keys file)")

    rsc = sub.add_parser(
        "rescope",
        help="Change an issued API key's site or scopes in place (same token).")
    rsc.add_argument("resource", choices=["api-key"],
                     help="the credential kind to rescope")
    rsc.add_argument("key_id", help="the key id (from issue / list api-keys)")
    rsc.add_argument("--site", help="tie a key that carries no site to this site")
    rsc.add_argument("--add-scope", action="append", metavar="MOUNT[:VERB]",
                     help="grant a further scope (repeatable)")
    rsc.add_argument("--remove-scope", action="append", metavar="MOUNT[:VERB]",
                     help="withdraw a scope (repeatable)")

    # Invite + redeem: the administrator approves the grant, the holder mints
    # the key. `issue` is still right for a service principal; for a person it
    # puts their secret in somebody else's terminal.
    inv = sub.add_parser(
        "invite",
        help="Approve a key for somebody without minting it — prints a "
             "single-use code they redeem themselves.")
    inv.add_argument("--principal", required=True,
                     help="who the invitation is for "
                          "(matrix-style @name:context, e.g. @alex:site)")
    inv.add_argument("--role", action="append", metavar="ROLE",
                     help="a registered role bundle whose scopes the key will "
                          "receive (repeatable); resolved again at redemption "
                          "and never widened beyond what is approved now")
    inv.add_argument("--scope", action="append", metavar="MOUNT[:VERB]",
                     help="grant a scope directly (repeatable), in addition to "
                          "any --role")
    inv.add_argument("--expires", default="7d", metavar="DURATION",
                     help="how long the invitation lives: 90m, 12h, 7d "
                          "(default: 7d). An invitation with no end is one "
                          "nobody remembers to revoke.")
    inv.add_argument("--name", help="what this key is for (free-form note)")
    inv.add_argument("--invited-by", metavar="PRINCIPAL",
                     help="who approved it, for the audit record")
    inv.add_argument("--site",
                     help="bind to a site (tenant); default: $AXIOM_SITE")
    inv.add_argument("--invitations-file",
                     help="where invitations are recorded "
                          "(default: beside the API-keys file)")

    rdm = sub.add_parser(
        "redeem",
        help="Spend an invitation you were sent and mint your own key.")
    rdm.add_argument("code", help="the invitation code")
    rdm.add_argument("--invitations-file",
                     help="where invitations are recorded "
                          "(default: beside the API-keys file)")

    return p


def _build_ctx() -> SkillContext:
    return SkillContext(
        registry=gate_skills.bind_default(),
        state_dir=get_user_state_dir(),
        logger=logging.getLogger("axi.gate"),
        user_prompt=_terminal_prompt if sys.stdin.isatty() else None,
    )


def _terminal_prompt(prompt: str) -> str:
    return input(prompt)


def _args_to_params(args: argparse.Namespace) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for k, v in vars(args).items():
        if k in ("verb", "json"):
            continue
        if v is None:
            continue
        params[k.replace("-", "_")] = v
    if "target_id" in params:
        # One positional for both kinds; the skill wants it under the right name.
        target = params.pop("target_id")
        params["invitation_id" if params.get("resource") == "invitation" else "key_id"] = target
    return params


def _emit(result: SkillResult, as_json: bool, verb: str = "") -> int:
    if as_json:
        print(json.dumps({
            "ok": result.ok,
            "value": result.value,
            "errors": result.errors,
            "actions_taken": result.actions_taken,
        }, indent=2, default=str))
        return result.exit_code
    for action in result.actions_taken:
        print(f"• {action}")
    # A verb may carry its own text presentation (see `skills._PRESENTERS`): the
    # one-time code of `invite` and key of `redeem` live only in `value`, which
    # the generic rendering below does not print.
    presented = gate_skills.present(verb, result) if result.ok else None
    if presented is not None:
        for line in presented:
            print(line)
    v = result.value
    if presented is None and isinstance(v, dict) and "items" in v:
        for it in v["items"]:
            if "email" in it:
                from axiom.governance.roles import display_name

                roles = ", ".join(display_name(r) for r in it.get("roles") or []) or "—"
                name = it.get("name") or ""
                print(f"  {it['email']:<32} {roles:<28} {name}")
                for held in it.get("memberships") or []:
                    also = ", ".join(display_name(r) for r in held.get("roles") or []) or "—"
                    print(f"      also in {held['site']}: {also}")
            else:
                scopes = ", ".join(it.get("scopes") or []) or "—"
                state = "REVOKED" if it.get("revoked_at") else "active"
                name = it.get("name") or ""
                site = it.get("site") or "NO SITE"
                used = (it.get("last_used_at") or "never recorded")[:16]
                print(f"  {it['key_id']:<14} {it['principal']:<24} {site:<16} "
                      f"{scopes:<24} {state:<8} {used:<16} {name}")
        if not v["items"]:
            print("  (no api keys)" if "keys_file" in v else "  (no accounts)")
    if not result.ok:
        for err in result.errors:
            print(f"ERROR: {err}", file=sys.stderr)
    return result.exit_code


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    ctx = _build_ctx()
    params = _args_to_params(args)
    result = invoke_capability(ctx.registry, f"gate.{args.verb}", params, ctx, surface=CLI_SURFACE)
    return _emit(result, args.json, args.verb)


if __name__ == "__main__":
    raise SystemExit(main())
