# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The gate's routes for acting in one of several sites (ADR-130 section 5).

``POST /gate/site`` switches the site a signed-in person acts in. It mints a new
session for the other site, with that site's roles, and replaces the cookie.
The new session is no fresher and no longer than the one it replaces: the
person authenticated once, and choosing a site is not authenticating again.

``POST /gate/members`` and ``DELETE /gate/members`` grant and remove a
membership, held to the grant rule (:func:`axiom.webauth.memberships.may_grant`):
the site's own administrator acting in that site, or the owner.

A site the person does not hold answers 404 with one sentence that names only
their own sites, whether or not the site asked for exists. A refusal that
differed would tell one tenant that another is hosted beside it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from axiom.webauth import AccountsFileError, User, load_user_records, upsert_user_record
from axiom.webauth import memberships as m
from axiom.webauth.session import issue_session_token

from ..skills import member as member_skill
from ..skills._accounts import resolve_accounts_path


def _audit(*, action: str, principal: str, site: str | None, params: dict,
           outcome: str = "ok") -> None:
    """One line in the action audit; never the reason a request fails."""
    try:
        from axiom.infra.audit_trail import record_action

        record_action(action=action, params=params, principal=principal, site=site,
                      outcome=outcome, errors_count=0 if outcome == "ok" else 1)
    except Exception:  # noqa: BLE001 - the audit trail is best effort here, as for key minting
        pass


def sites_of(record: dict | None, *, home: str | None, active: str | None) -> list[dict]:
    """The sites a person may act in, home first, with the one they are acting in marked."""
    attributes = (record or {}).get("attributes")
    out: list[dict] = []
    if home:
        out.append({"site": home, "name": _label(home), "home": True,
                    "active": not active or active == home})
    for site in m.member_sites(attributes):
        if site != home:
            out.append({"site": site, "name": _label(site), "home": False,
                        "active": site == active})
    return out


def _label(site: str) -> str:
    """What the node calls the site; its id when the node records no name."""
    try:
        from axiom.infra import tenants

        return str(tenants.label(site) or site)
    except Exception:  # noqa: BLE001 - a name is a courtesy
        return site


def register_membership_routes(
    router: APIRouter,
    *,
    claims_of: Callable[[Request], dict | None],
    issuer_of: Callable[[Request], str],
    set_session: Callable[..., None],
    home_site: Callable[[], str | None],
    user_public: Callable[[dict], dict],
) -> None:
    def _path() -> Path | None:
        return resolve_accounts_path({})

    def _record(claims: dict) -> dict | None:
        path = _path()
        if path is None or not path.is_file():
            return None
        try:
            records = load_user_records(path)
        except AccountsFileError:
            return None
        sub = str(claims.get("sub") or "")
        return next((r for r in records if r["user_id"] == sub), None)

    def _home(record: dict | None) -> str | None:
        return (record or {}).get("site") or home_site() or None

    def _handle(claims: dict) -> str:
        return str(user_public(claims).get("handle") or claims.get("email") or "")

    @router.get("/gate/sites")
    async def my_sites(request: Request) -> Response:
        claims = claims_of(request)
        if claims is None:
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        record = _record(claims)
        return JSONResponse({"sites": sites_of(
            record, home=_home(record), active=str(claims.get("site") or "") or None)})

    @router.post("/gate/site")
    async def switch_site(request: Request) -> Response:
        claims = claims_of(request)
        if claims is None:
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        wanted = await _field(request, "site")
        record = _record(claims)
        home = _home(record)
        own = [s["site"] for s in sites_of(record, home=home, active=None)]
        if record is None or not wanted or wanted not in own:
            listed = ", ".join(own) if own else "this node's own site"
            return JSONResponse(
                {"detail": f"You can act in {listed}. Choose one of those.", "sites": own},
                status_code=404)
        user = User(**{k: v for k, v in record.items() if k in User.__dataclass_fields__})
        target = None if wanted == home else wanted
        # The person signed in once. A switch keeps when, how and until when.
        remaining = max(int(claims.get("exp") or 0) - int(time.time()), 1)
        amr = claims.get("amr")
        token = issue_session_token(
            user, ttl=timedelta(seconds=remaining), issuer=issuer_of(request),
            amr=tuple(amr) if isinstance(amr, (list, tuple)) else None,
            auth_time=int(claims["auth_time"]) if claims.get("auth_time") else None,
            active_site=target,
        )
        try:
            path = _path()
            if path is not None:
                upsert_user_record(
                    path, email=record["email"], password_hash=None, overwrite=True,
                    attributes=m.with_last_site(record.get("attributes") or {}, target))
        except AccountsFileError:
            pass  # where sign-in lands next time is a convenience, never a reason to refuse
        held = m.active_membership(record.get("attributes"), target)
        roles = list(held.roles if held is not None else record.get("roles") or ())
        before = str(claims.get("site") or home or "")
        _audit(action="gate.site.switch", principal=_handle(claims), site=wanted,
               params={"from": before, "to": wanted})
        resp = JSONResponse({"site": wanted, "roles": roles,
                             "sites": sites_of(record, home=home, active=wanted)})
        set_session(resp, token, ttl=timedelta(seconds=remaining))
        return resp

    def _may(claims: dict, site: str) -> bool:
        return m.may_grant(actor_roles=_canonical(claims.get("roles")),
                           actor_site=str(claims.get("site") or "") or home_site(), site=site)

    @router.get("/gate/members")
    async def list_members(request: Request, site: str = "") -> Response:
        claims = claims_of(request)
        if claims is None:
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        site = site.strip() or str(claims.get("site") or home_site() or "")
        if not _may(claims, site):
            return JSONResponse({"detail": m.grant_refusal(
                str(claims.get("site") or "") or home_site(), site)}, status_code=403)
        path = _path()
        return JSONResponse({"site": site, "items": member_skill.members(path, site=site)
                             if path is not None else []})

    async def _change(request: Request, *, add: bool) -> Response:
        claims = claims_of(request)
        if claims is None:
            return JSONResponse({"detail": "Not authenticated"}, status_code=401)
        body = await _body(request)
        site = str(body.get("site") or "").strip()
        email = str(body.get("email") or "").strip()
        acting = str(claims.get("site") or "") or home_site()
        if not site or not _may(claims, site):
            _audit(action=f"gate.member.{'add' if add else 'remove'}", principal=_handle(claims),
                   site=acting, params={"email": email, "site": site}, outcome="refused")
            return JSONResponse({"detail": m.grant_refusal(acting, site or "that site")},
                                status_code=403)
        path = _path()
        if path is None:
            return JSONResponse({"detail": "This node keeps no accounts file."}, status_code=503)
        try:
            if add:
                done = member_skill.grant(path, email=email, site=site, roles=body.get("roles"),
                                          granted_by=_handle(claims))
            else:
                done = member_skill.revoke(path, email=email, site=site)
        except (member_skill.MemberError, AccountsFileError) as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)
        _audit(action=f"gate.member.{'add' if add else 'remove'}", principal=_handle(claims),
               site=site, params={k: v for k, v in done.items() if k != "removed"})
        return JSONResponse(done)

    @router.post("/gate/members")
    async def add_member(request: Request) -> Response:
        return await _change(request, add=True)

    @router.delete("/gate/members")
    async def remove_member(request: Request) -> Response:
        return await _change(request, add=False)


def _canonical(roles: Any) -> list[str]:
    from axiom.governance.roles import canonical_roles

    return list(canonical_roles(roles or ()))


async def _body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 - no body, or not JSON
        return {}
    return body if isinstance(body, dict) else {}


async def _field(request: Request, name: str) -> str:
    return str((await _body(request)).get(name) or "").strip()


__all__ = ["register_membership_routes", "sites_of"]
