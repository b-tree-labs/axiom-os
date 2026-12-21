# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A person's memberships: the sites they may act in, one at a time.

An account has one home site (``User.site``, else the node's). ADR-130 section 5
lets a person join several sites and fixes how: memberships link under one
identity and never union. So a membership here is a record of ``(site, roles at
that site, who granted it, when)``, and a session acts in exactly ONE site, the
active one. Switching mints a new session for the other site with that site's
roles and nothing carried over.

That is the whole safety argument. Nothing that reads data learns that a person
can hold several sites: the request still arrives held to one site
(``site_authority.tenant_scope``), so every rule that holds a credential to its
site keeps holding. A read never spans two memberships.

The record lives in the account's ``attributes`` (``site_memberships``,
``last_site``), like suspension does (``live.py``): every release reads an
unknown attribute without complaint, so rolling a release back never locks the
accounts file. Neither attribute is a fact about the person for ABAC, and
neither is put in a session's attributes.

Who may grant: the site's own governing role, acting in that site, or the node
owner. A governing role at one site says nothing about another (ADR-130:
"roles are site-scoped, never inherited"), so an administrator of one site
cannot add a person to a site they do not administer.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .users import validate_site

#: ``attributes`` key: ``{site: {"roles": [...], "granted_by", "granted_at", "revoked_at"}}``.
MEMBERSHIPS = "site_memberships"
#: ``attributes`` key: the site the person last acted in, where sign-in lands.
LAST_SITE = "last_site"
#: The signed session claim that names a membership the session acts in. A session
#: without it acts in the account's home site, exactly as before memberships.
ACTIVE_SITE_CLAIM = "active_site"

#: Roles that may grant a membership in the site they are held at.
GRANTING_ROLES = frozenset({"site-admin"})
#: The role that may grant a membership in any site on the node.
OWNER_ROLE = "owner"


class MembershipRefused(PermissionError):
    """A grant, removal or switch the rule does not allow; the message says why."""


@dataclass(frozen=True)
class Membership:
    site: str
    roles: tuple[str, ...]
    granted_by: str = ""
    granted_at: str = ""
    revoked_at: str = ""

    @property
    def active(self) -> bool:
        return not self.revoked_at

    def as_record(self) -> dict:
        out: dict[str, Any] = {"roles": list(self.roles)}
        for key in ("granted_by", "granted_at", "revoked_at"):
            value = getattr(self, key)
            if value:
                out[key] = value
        return out


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def memberships_of(attributes: Any) -> dict[str, Membership]:
    """Every membership recorded on an account, revoked ones included, by site.

    A malformed entry is left out, never raised: a bad record must not sign
    anyone out or widen anything, so it reads as no membership.
    """
    raw = attributes.get(MEMBERSHIPS) if isinstance(attributes, Mapping) else None
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Membership] = {}
    for site, rec in raw.items():
        try:
            site_id = validate_site(site)
        except ValueError:
            continue
        if not site_id or not isinstance(rec, Mapping):
            continue
        roles = rec.get("roles") or ()
        if isinstance(roles, str) or not all(isinstance(r, str) for r in roles):
            continue
        out[site_id] = Membership(
            site=site_id,
            roles=tuple(r.strip() for r in roles if r.strip()),
            granted_by=str(rec.get("granted_by") or ""),
            granted_at=str(rec.get("granted_at") or ""),
            revoked_at=str(rec.get("revoked_at") or ""),
        )
    return out


def active_membership(attributes: Any, site: str | None) -> Membership | None:
    """The unrevoked membership an account holds in ``site``, or ``None``."""
    if not site:
        return None
    found = memberships_of(attributes).get(str(site).strip())
    return found if found is not None and found.active else None


def member_sites(attributes: Any) -> tuple[str, ...]:
    """The sites an account holds an unrevoked membership in, sorted."""
    return tuple(sorted(s for s, m in memberships_of(attributes).items() if m.active))


def last_site(attributes: Any) -> str | None:
    """The membership the person last acted in, if they still hold it."""
    raw = attributes.get(LAST_SITE) if isinstance(attributes, Mapping) else None
    site = str(raw or "").strip()
    return site if site and active_membership(attributes, site) is not None else None


def may_grant(*, actor_roles: Iterable[str], actor_site: str | None, site: str) -> bool:
    """Whether a signed-in actor may grant or remove a membership in ``site``.

    The owner may, for any site. Otherwise the actor must hold a governing role
    in the site they are acting in, and that site must be the one named.
    """
    roles = {str(r).strip() for r in actor_roles or ()}
    if OWNER_ROLE in roles:
        return True
    return bool(actor_site) and actor_site == site and bool(roles & GRANTING_ROLES)


def grant_refusal(actor_site: str | None, site: str) -> str:
    """Why a grant was refused, naming only the actor's own site."""
    own = f"{actor_site!r}" if actor_site else "no site"
    return (
        f"A membership in a site is granted by that site's own administrator, or by "
        f"this node's owner. You are acting in {own}, so you can add people to that "
        f"site only. Ask an administrator of {site!r}, or the node's owner."
    )


def with_membership(attributes: Any, *, site: str, roles: Iterable[str],
                    granted_by: str = "", now: str | None = None) -> dict:
    """``attributes`` with an unrevoked membership in ``site`` holding ``roles``.

    Granting again replaces the roles and clears a revocation; the first grant's
    time is kept unless the membership had been revoked.
    """
    site_id = validate_site(site)
    if not site_id:
        raise ValueError("a membership names a site")
    role_list = tuple(dict.fromkeys(r.strip() for r in roles if r and r.strip()))
    if not role_list:
        raise ValueError("a membership names at least one role at that site")
    attrs = dict(attributes) if isinstance(attributes, Mapping) else {}
    table = {s: m.as_record() for s, m in memberships_of(attrs).items()}
    before = memberships_of(attrs).get(site_id)
    kept = before.granted_at if before is not None and before.active else ""
    table[site_id] = Membership(
        site=site_id, roles=role_list, granted_by=granted_by,
        granted_at=kept or now or _now(),
    ).as_record()
    attrs[MEMBERSHIPS] = table
    return attrs


def without_membership(attributes: Any, *, site: str, now: str | None = None) -> dict:
    """``attributes`` with the membership in ``site`` revoked (kept, with the time).

    The record stays so the file says who was a member and until when. A site
    the account is not a member of leaves the attributes as they were.
    """
    attrs = dict(attributes) if isinstance(attributes, Mapping) else {}
    found = memberships_of(attrs)
    site_id = str(site or "").strip()
    current = found.get(site_id)
    if current is None or not current.active:
        return attrs
    table = {s: m.as_record() for s, m in found.items()}
    table[site_id] = Membership(
        site=site_id, roles=current.roles, granted_by=current.granted_by,
        granted_at=current.granted_at, revoked_at=now or _now(),
    ).as_record()
    attrs[MEMBERSHIPS] = table
    if attrs.get(LAST_SITE) == site_id:
        attrs.pop(LAST_SITE, None)
    return attrs


def with_last_site(attributes: Any, site: str | None) -> dict:
    """``attributes`` remembering ``site`` as the one last acted in (``None`` = home)."""
    attrs = dict(attributes) if isinstance(attributes, Mapping) else {}
    if site and active_membership(attrs, site) is not None:
        attrs[LAST_SITE] = site
    else:
        attrs.pop(LAST_SITE, None)
    return attrs


__all__ = [
    "ACTIVE_SITE_CLAIM",
    "GRANTING_ROLES",
    "LAST_SITE",
    "MEMBERSHIPS",
    "Membership",
    "MembershipRefused",
    "OWNER_ROLE",
    "active_membership",
    "grant_refusal",
    "last_site",
    "may_grant",
    "member_sites",
    "memberships_of",
    "with_last_site",
    "with_membership",
    "without_membership",
]
