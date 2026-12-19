# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Which site a person means: the node's own when they name none, and a site by any name it has.

People name a site as they say it, not as its id is spelled: by its display name, by a former
name, with a hyphen where the id has an underscore, in capitals. And a question that names no
site is about the site this node serves. Both used to be refused ("which site?", "no site
'...'"), so an answerable question became an abstention.

Every name here comes from configuration, never from code: the tenants file (``name`` and
``also_known_as``), the declared site identities, and the label a registered chart group gives
its site. Nothing is guessed: a name matches a site only when, ignoring case and punctuation,
it is one of that site's configured names.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable


def _key(name: str) -> str:
    """A name with case and punctuation taken out: ``Site-A``, ``site_a`` and ``site a`` agree."""
    return re.sub(r"[^0-9a-z]+", "", str(name or "").lower())


def home_site() -> str:
    """The site this node serves, or ``""``: the serving mode's site, else ``AXIOM_SITE``."""
    try:
        from axiom.infra.serving_mode import resolve_mode

        site = resolve_mode().site
    except Exception:  # noqa: BLE001 - an unreadable mode is "not configured"
        site = ""
    return (site or os.environ.get("AXIOM_SITE") or "").strip()


def _chart_group_labels() -> list[tuple[str, str]]:
    """``(site, label)`` for each chart group registered on this node."""
    try:
        from pathlib import Path

        from axiom.extensions.builtins.charts import role_groups as rg
        from axiom.infra.paths import get_user_state_dir

        return [(c.site, c.label) for c in rg.registered_all(Path(get_user_state_dir()))]
    except Exception:  # noqa: BLE001 - no chart groups is no labels
        return []


def names_of(sites: Iterable[str]) -> dict[str, set[str]]:
    """Each site's configured names, itself included."""
    out: dict[str, set[str]] = {s: {s} for s in sites if s}
    try:
        from axiom.infra import tenants

        for t in tenants.load():
            if t.id in out:
                out[t.id].update(n for n in (t.name, *t.also_known_as) if n)
    except Exception:  # noqa: BLE001 - an unreadable tenants file names nothing
        pass
    try:
        from axiom.infra import site_identity

        for site in out:
            out[site].update(site_identity.identities().aliases_of(site))
    except Exception:  # noqa: BLE001
        pass
    for site, label in _chart_group_labels():
        if site in out and label:
            out[site].add(label)
    return out


def match_site(named: str, sites: Iterable[str]) -> str | None:
    """The one site among ``sites`` that ``named`` names, or None (none, or more than one)."""
    sites = [s for s in sites if s]
    if named in sites:
        return named
    key = _key(named)
    if not key:
        return None
    hits = {site for site, names in names_of(sites).items() if key in {_key(n) for n in names}}
    return next(iter(hits)) if len(hits) == 1 else None


#: The node's site zone, as every other surface reads it (schedule, attest, flag attributes).
SITE_TZ_ENV = "AXIOM_SITE_TZ"
SITE_TZ_SETTING = "site.timezone"


def _zone_or_none(name: object) -> str | None:
    text = str(name or "").strip()
    if not text:
        return None
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    try:
        ZoneInfo(text)
    except (ZoneInfoNotFoundError, ValueError):
        return None
    return text


def site_timezone(site: str | None = None) -> str:
    """The IANA zone a site keeps its calendar in: what "a day" means in a question about it.

    ``AXIOM_SITE_TZ``, else the ``site.timezone`` setting, else the zone a chart group
    registered for the site (or this node's own site) declares, else ``UTC``.
    """
    found = _zone_or_none(os.environ.get(SITE_TZ_ENV))
    if found:
        return found
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        found = _zone_or_none(SettingsStore().get(SITE_TZ_SETTING))
    except Exception:  # noqa: BLE001 - no settings store is "not configured"
        found = None
    if found:
        return found
    wanted = (site or "").strip() or home_site()
    try:
        from pathlib import Path

        from axiom.extensions.builtins.charts import role_groups as rg
        from axiom.infra.paths import get_user_state_dir

        groups = rg.registered_all(Path(get_user_state_dir()))
    except Exception:  # noqa: BLE001 - no chart groups declare a zone
        groups = []
    zones = {g.timezone for g in groups if (not wanted or g.site == wanted) and _zone_or_none(g.timezone)}
    if len(zones) == 1:
        return next(iter(zones))
    return "UTC"


__all__ = ["SITE_TZ_ENV", "home_site", "match_site", "names_of", "site_timezone"]
