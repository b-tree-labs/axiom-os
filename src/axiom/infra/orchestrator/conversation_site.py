# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Which site a stored conversation belongs to, and whether a scope may see it.

A conversation's ``site_id`` can be empty: it was created while the node's scope
was not one site (nothing declared, or several sites served). The scope's own
``permits("")`` is true only when the scope is unbounded, so the day a node's
scope became bounded, every such conversation was refused, and the day a person
became held to their own site, every such conversation left their list. Nothing
about the conversations had changed.

**The rule.** A conversation stored with no site belongs to the node's own site.

**The node's own site** (:func:`own_site`) is, in order:

1. the one site the node serves, when it serves exactly one
   (``AXIOM_SERVED_SITES`` and the tenants registry together);
2. otherwise the home site the node declares (``AXIOM_SITE``);
3. otherwise the node has no own site.

With no own site, a conversation with no site is nobody's in particular. An
unbounded scope sees it, as before. A bounded scope sees it only when it is not
narrowed below what the node serves; a person held to one site does not, because
showing it to the people of every site would be the leak this axis exists to stop.

Every path that reads or writes a stored conversation asks :func:`visible` (or
:func:`refusal` when it needs the reason). No path compares a stored site with a
scope itself.
"""

from __future__ import annotations

from typing import Any

#: Reason codes for a conversation a scope may not see, as logged.
SITE_OUT_OF_SCOPE = "site_out_of_scope"
NO_OWN_SITE = "no_own_site"


def own_site() -> str | None:
    """The site this node's unsited conversations belong to, or ``None``."""
    from axiom.infra import site_authority, site_scope

    served = site_scope.deployment_sites()
    if served is not None and len(served) == 1:
        return next(iter(served))
    return site_authority.home_site()


def site_of(stored: str | None) -> str:
    """The site a conversation belongs to: its stored one, else the node's own, else ``""``."""
    return (stored or "").strip() or own_site() or ""


def _bounded_sites(scope: Any) -> frozenset[str] | None:
    """The scope's sites, or ``None`` when it is unbounded. Reads both the request scope
    (``site_scope.SiteScope``) and the search scope, whose ``sites`` is ``None`` when unbounded."""
    if getattr(scope, "unbounded", False) or scope.sites is None:
        return None
    return frozenset(scope.sites)


def refusal(stored: str | None, scope: Any) -> str | None:
    """Why ``scope`` may not see a conversation stored with site ``stored``; ``None`` if it may."""
    site = site_of(stored)
    if site:
        return None if scope.permits(site) else SITE_OUT_OF_SCOPE
    sites = _bounded_sites(scope)
    if sites is None:
        return None
    from axiom.infra import site_scope

    served = site_scope.deployment_sites()
    if served is not None and served <= sites:
        return None
    return NO_OWN_SITE


def visible(stored: str | None, scope: Any) -> bool:
    """Whether ``scope`` may see a conversation stored with site ``stored``."""
    return refusal(stored, scope) is None


def stored_sites(scope: Any) -> tuple[str, ...] | None:
    """The stored ``site_id`` values a listing in ``scope`` may match, for the store's query.

    ``None`` means no narrowing (an unbounded scope). The empty string is among them exactly
    when :func:`visible` would show an unsited conversation, so the query and the rule agree.
    """
    sites = _bounded_sites(scope)
    if sites is None:
        return None
    found = set(sites)
    if visible("", scope):
        found.add("")
    return tuple(sorted(found))


def site_for_new(scope: Any) -> str:
    """The site a conversation created in ``scope`` is stamped with.

    The one site in scope; else the site the person is held to; else the node's own. Empty
    only when none of those exists, which is a node that declares no site at all.
    """
    sites = _bounded_sites(scope)
    if sites is not None and len(sites) == 1:
        return next(iter(sites))
    from axiom.infra import site_authority

    try:
        held = site_authority.tenant_scope()
    except site_authority.SiteNotAuthorized:
        held = None
    for candidate in (held, own_site()):
        if candidate and scope.permits(candidate):
            return candidate
    return ""


__all__ = [
    "NO_OWN_SITE",
    "SITE_OUT_OF_SCOPE",
    "own_site",
    "refusal",
    "site_for_new",
    "site_of",
    "stored_sites",
    "visible",
]
