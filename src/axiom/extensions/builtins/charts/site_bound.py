# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Whether the caller may read a site's charts: the one site scope, asked in one place.

A prebuilt group belongs to a site. Its source is often a file on the node (an export, a
snapshot, a kit), so nothing downstream asks whose it is: the registries ask here, and a site
the caller may not read is, to every caller of a registry, a site that registered nothing. So
a listing leaves the group out and a chart of it answers as one that does not exist, in the
same words, and neither says that another site is hosted here.

The scope is :func:`axiom.infra.site_scope.resolve`: a signed-in person held to a site reads
that site, the owner's grant and a caller with no credential (the terminal, a scheduled job)
read every site, as everywhere else. The node's own demo gallery is no site's data and is
always read.
"""

from __future__ import annotations


def reads(site: str) -> bool:
    """Whether this request may read ``site``'s chart groups and the data they draw."""
    from axiom.infra import site_scope

    from . import demo

    site = str(site or "").strip()
    if not site or site == demo.SITE:
        return True
    return site_scope.resolve().permits(site)


__all__ = ["reads"]
