# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``gate.member`` — add a person to a site, remove them, or list a site's members.

A person may be a member of several sites and acts in one at a time (ADR-130
section 5; :mod:`axiom.webauth.memberships`). This is the administrator's side:

- ``add``: the account gains a membership in the site, with the roles it holds
  there. Granting again replaces the roles and restores a removed membership.
- ``remove``: the membership is marked revoked. Every session the person holds
  in that site ends on the next request; their sessions elsewhere are untouched.
- ``list``: who is a member of a site, or which sites one account holds.

Run from the node's terminal this is the node's operator acting, who may grant
for any site. A signed-in person grants through the gate's own route, which
holds them to the rule (:func:`axiom.webauth.memberships.may_grant`): their
own site's administrator, or the owner.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult
from axiom.webauth import AccountsFileError, load_user_records, upsert_user_record
from axiom.webauth import memberships as m

from ._accounts import ACCOUNTS_ENV, resolve_accounts_path

_ACTIONS = ("add", "remove", "list")


class MemberError(ValueError):
    """A request this verb cannot carry out; the message is for the person."""


def _names(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = value.split(",")
    return [str(x).strip() for x in value if str(x).strip()]


def _roles(wanted: Any) -> list[str]:
    from axiom.governance.roles import canonical_roles

    from ..role_bundles import default_bundle_registry

    roles = list(canonical_roles(_names(wanted)))
    if not roles:
        raise MemberError("name the role(s) the person holds at that site: --role <role>")
    known = set(default_bundle_registry().roles())
    undefined = [r for r in roles if r not in known]
    if undefined:
        raise MemberError(
            f"this node does not define the role(s) {', '.join(undefined)}; "
            f"defined: {', '.join(sorted(known))}")
    if m.OWNER_ROLE in roles:
        raise MemberError(
            "the owner's grant reads every site, so it is not a role held at one site; "
            "set it on the account with `gate role`")
    return roles


def _account(path: Path, email: str) -> dict:
    email = (email or "").strip().lower()
    if not email:
        raise MemberError("name the account: email is required")
    if not path.is_file():
        raise MemberError(f"accounts file not found: {path}")
    rec = next((r for r in load_user_records(path) if r["email"] == email), None)
    if rec is None:
        raise MemberError(f"no such account: {email}")
    return rec


def grant(path: Path, *, email: str, site: str, roles: Any, granted_by: str = "") -> dict:
    """Record a membership. Raises :class:`MemberError` with words for the person."""
    rec = _account(path, email)
    try:
        site_id = m.validate_site(site)
    except ValueError as exc:
        raise MemberError(str(exc)) from exc
    if not site_id:
        raise MemberError("name the site: --site <site>")
    if site_id == (rec.get("site") or ""):
        raise MemberError(
            f"{rec['email']} already belongs to {site_id!r}: it is the account's home site, "
            f"and its roles there are the account's own (`gate role`)")
    role_list = _roles(roles)
    attrs = m.with_membership(rec.get("attributes") or {}, site=site_id, roles=role_list,
                              granted_by=granted_by)
    upsert_user_record(path, email=rec["email"], password_hash=None, attributes=attrs,
                       overwrite=True)
    return {"email": rec["email"], "site": site_id, "roles": role_list}


def revoke(path: Path, *, email: str, site: str) -> dict:
    """Mark a membership revoked. A site the account does not hold is reported, not an error."""
    rec = _account(path, email)
    site_id = str(site or "").strip()
    if not site_id:
        raise MemberError("name the site: --site <site>")
    held = m.active_membership(rec.get("attributes"), site_id) is not None
    if held:
        attrs = m.without_membership(rec.get("attributes") or {}, site=site_id)
        upsert_user_record(path, email=rec["email"], password_hash=None, attributes=attrs,
                           overwrite=True)
    return {"email": rec["email"], "site": site_id, "removed": held}


def members(path: Path, *, site: str = "", email: str = "") -> list[dict]:
    """Members of ``site`` (home accounts and memberships), or one account's sites."""
    if not path.is_file():
        return []
    site = (site or "").strip()
    email = (email or "").strip().lower()
    out: list[dict] = []
    for rec in load_user_records(path):
        if email and rec["email"] != email:
            continue
        home = rec.get("site") or ""
        if home and (not site or home == site):
            out.append({"email": rec["email"], "site": home, "roles": list(rec.get("roles") or ()),
                        "home": True})
        for held in m.memberships_of(rec.get("attributes")).values():
            if held.active and (not site or held.site == site):
                out.append({"email": rec["email"], "site": held.site, "roles": list(held.roles),
                            "home": False, "granted_by": held.granted_by,
                            "granted_at": held.granted_at})
    return sorted(out, key=lambda it: (it["site"], it["email"]))


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    action = (params.get("action") or "list").strip()
    if action not in _ACTIONS:
        return SkillResult(ok=False, errors=[
            f"unknown action {action!r}: expected one of {list(_ACTIONS)}"])
    path = resolve_accounts_path(params)
    if path is None:
        return SkillResult(
            ok=False, errors=[f"no accounts file: pass --accounts-file or set {ACCOUNTS_ENV}"])
    try:
        if action == "list":
            items = members(path, site=params.get("site") or "", email=params.get("email") or "")
            return SkillResult(ok=True, value={"items": items, "accounts_file": str(path)},
                               actions_taken=[f"{len(items)} membership(s)"])
        if action == "add":
            by = str(params.get("by") or getattr(ctx, "actor", "") or "").strip() or "node operator"
            done = grant(path, email=params.get("email") or "", site=params.get("site") or "",
                         roles=params.get("role"), granted_by=by)
            return SkillResult(ok=True, value=done, actions_taken=[
                f"{done['email']} is now a member of {done['site']} as "
                f"{', '.join(done['roles'])}. They choose that site from the site menu; "
                f"nobody has to sign in again."])
        done = revoke(path, email=params.get("email") or "", site=params.get("site") or "")
    except (MemberError, AccountsFileError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    if not done["removed"]:
        return SkillResult(ok=True, value=done, actions_taken=[
            f"{done['email']} was not a member of {done['site']}"])
    return SkillResult(ok=True, value=done, actions_taken=[
        f"{done['email']} removed from {done['site']}: their sessions in that site end on "
        f"the next request. Their other sites are untouched."])


def present(result: SkillResult) -> list[str] | None:
    value = result.value if isinstance(result.value, dict) else {}
    items = value.get("items")
    if items is None:
        return None
    if not items:
        return ["  (no memberships)"]
    from axiom.infra.cli_format import Column, table

    rows = [
        (it["site"], it["email"], ", ".join(it["roles"]) or "—",
         "home" if it.get("home") else "member")
        for it in items
    ]
    cols = [Column("Site"), Column("Person"), Column("Roles", wrap=True), Column("Kind")]
    return table(rows, cols, headers=True)


__all__ = ["MemberError", "grant", "members", "present", "revoke", "run"]
