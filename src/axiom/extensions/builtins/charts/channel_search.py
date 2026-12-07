# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Find a channel by typing part of its name: what a reader lays over a chart.

The channels of a site are gathered from two places and joined by ``feed:channel``:

- what each of the site's role groups' own **source** can serve (:meth:`GoldSource.channels`:
  an export's manifests, a door's catalogue; never a read of rows), with the label, the short
  name and the unit the site's role map gives a channel, and whether the group draws it as an
  estimate (``modelled``);
- the node's **published catalogue** of gold (the web app's serving projection), when this
  node has one. A node whose groups read an export has none: nothing was published from gold
  in its own database, which is why the site's catalogue route answers an empty list there.

Asked for one group, only what that group's source serves is answered: a chart can only add
what its own source reads. Everything is bounded by :mod:`axiom.infra.site_scope`, like the
catalogue routes: a site outside the caller's scope is refused, not answered empty.

``kind`` is ``measured`` or ``modelled``. Nothing a source says of itself tells a derived
channel from a measured one, so ``derived`` is never answered here.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

#: The most channels one answer holds, whatever is asked.
MAX_LIMIT = 200
DEFAULT_LIMIT = 20
#: How long a site's gathered channels are kept.
KEPT_S = 60.0

_lock = threading.Lock()
_kept: dict[tuple[str, str, str], tuple[float, list[dict[str, Any]]]] = {}
_WORD = re.compile(r"[A-Za-z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+")


class ChannelSearchRefused(LookupError):
    """The caller may not see this site's channels."""


def clear_cache() -> None:
    with _lock:
        _kept.clear()


def _iso(value: Any) -> str | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC).isoformat(timespec="seconds")
    return str(value)


def _catalogue(site: str) -> list[dict[str, Any]]:
    """The node's published catalogue rows for *site*; none when this node has no catalogue."""
    try:
        from axiom.extensions.builtins.webapp.catalog import store

        with store.session_scope() as s:
            return store.read_channels(s, site)
    except Exception:  # noqa: BLE001 - no database, no table, nothing published: no catalogue
        return []


def _gathered(site: str, group: str, state_dir: Path) -> list[dict[str, Any]]:
    from . import role_groups as rg

    found: dict[str, dict[str, Any]] = {}

    def take(feed: str, channel: str, **said: Any) -> dict[str, Any]:
        ref = f"{feed}:{channel}"
        row = found.setdefault(ref, {"ref": ref, "feed": feed, "channel": channel, "label": channel, "short": "",
                                     "unit": "", "kind": "measured", "last_seen": None})
        for key, value in said.items():
            if value and not (key in ("label", "short") and row[key] not in ("", channel)):
                row[key] = value
        return row

    for cfg in rg.registered_all(state_dir):
        if cfg.site != site:
            continue
        template = rg._template_of(cfg)
        if group and group not in (f"{template.id}-{cfg.site}", f"{template.name} · {cfg.label}"):
            continue
        lister = getattr(rg._source(cfg), "channels", None)
        try:
            served = lister() if lister is not None else []
        except (RuntimeError, OSError, ValueError):
            served = []  # a source that cannot be listed offers nothing; the group's own charts say why
        for c in served:
            row = take(c["feed"], c["channel"], unit=c.get("unit"))
            seen = _iso(c.get("last_seen"))
            if seen and (row["last_seen"] is None or seen > row["last_seen"]):
                row["last_seen"] = seen
            if c.get("days"):
                row["days"] = sorted({*row.get("days", []), *c["days"]})
        # What the site calls a channel, and whether the group draws it as an estimate.
        modelled = {str(r) for chart in template.charts for r in chart.get("estimates") or []}
        for role, chans in cfg.roles.items():
            for ch in chans:
                ref = f"{ch.feed}:{ch.channel}"
                if ref not in found:
                    continue  # mapped, and the source does not serve it: not offered
                take(ch.feed, ch.channel, label=ch.label, short=ch.short, unit=ch.unit if ch.scale == 1.0 else "")
                if role in modelled or ch.role == "simulated":
                    found[ref]["kind"] = "modelled"
    if not group:
        for c in _catalogue(site):
            row = take(str(c["feed"]), str(c["channel"]), unit=c.get("unit"))
            seen = _iso(c.get("last"))
            if seen and (row["last_seen"] is None or seen > row["last_seen"]):
                row["last_seen"] = seen
    for row in found.values():
        row["short"] = row["short"] or row["label"]
    return sorted(found.values(), key=lambda r: (r["label"].lower(), r["ref"]))


def _words(text: str) -> list[str]:
    return [w.lower() for w in _WORD.findall(text)]


def _grade(token: str, row: Mapping[str, Any]) -> int:
    """How well one typed word is found in a channel: 0 is not at all."""
    best = 0
    for field, weight in (("channel", 3), ("label", 3), ("short", 3), ("feed", 0), ("unit", 0)):
        text = str(row.get(field) or "")
        low = text.lower()
        if not low or token not in low:
            continue
        if low.startswith(token):
            best = max(best, 3 + weight)
        elif any(w.startswith(token) for w in _words(text)):
            best = max(best, 2 + weight)
        else:
            best = max(best, 1 + weight)
    return best


def search(site: str, q: str = "", *, group: str = "", limit: int | None = None,
           state_dir: Path) -> dict[str, Any]:
    """``{"site", "channels": [...], "total"}``: the site's channels matching *q*, best first.

    Each channel is ``{ref, feed, channel, label, short, unit, kind, last_seen, days?}``.
    Every word of *q* must be found in the channel, its label, its feed or its unit; a name
    that starts with it comes before one with a word that starts with it, before one that
    contains it, and a name before a feed or a unit. No *q* answers every channel, by label.
    ``total`` is how many matched before the limit. Raises :class:`ChannelSearchRefused` for
    a site outside the caller's scope.
    """
    from axiom.infra import site_scope

    site = str(site or "").strip()
    if not site:
        raise ChannelSearchRefused("site: whose channels to search")
    if not site_scope.resolve().permits(site):
        raise ChannelSearchRefused(f"{site} is not a site this account may read")
    key = (str(state_dir), site, group)
    now = time.monotonic()
    with _lock:
        held = _kept.get(key)
    if held is None or now - held[0] > KEPT_S:
        held = (now, _gathered(site, group, Path(state_dir)))
        with _lock:
            _kept[key] = held
    rows = held[1]
    tokens = [t.lower() for t in str(q or "").split() if t]
    if tokens:
        graded = []
        for row in rows:
            marks = [_grade(t, row) for t in tokens]
            if all(marks):
                graded.append((-min(marks), -sum(marks), row["label"].lower(), row["ref"], row))
        rows = [g[-1] for g in sorted(graded, key=lambda g: g[:-1])]
    cap = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    return {"site": site, "channels": [dict(r) for r in rows[:cap]], "total": len(rows)}


__all__ = ["DEFAULT_LIMIT", "MAX_LIMIT", "ChannelSearchRefused", "clear_cache", "search"]
