# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The everyday questions: ``channels``, ``latest`` and ``show`` (ADR-056 skills).

Each is a composition of verbs the serving door already answers
(``aggregate`` and ``series`` on the gold tables, ``roles``). That is the
design constraint, not an accident: bound, these ride ``read_target.ask`` one
served verb at a time, so they work against a node that has never heard of
them, and on a node they run against the local medallion through the same
code. Nothing here opens a database.

What they take off the asker:

- the table, the value column and the time column are known (``signals``,
  ``value``, ``ts``);
- the site defaults to the binding's site, or the only site there is;
- a channel is resolved to its feed through ``signal_catalogue``, so a channel
  filter always carries the feed that makes it an index lookup (a channel
  filter without its feed scans every feed and times out);
- a window that is not given is the latest day that has readings for what was
  asked about, never "now";
- the bucket follows the window's length unless told.

The failures name what the catalogue really holds: an unknown site, role or
channel answers with the nearest real one, and an empty window answers with the
last reading and the flag that reaches it.
"""

from __future__ import annotations

import contextvars
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from datetime import timedelta
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

from .. import friendly as fr
from . import gold

SIGNALS = "signals"
CATALOGUE = "signal_catalogue"

#: How far back (days, before the site's latest reading) a role is looked for,
#: narrowest first. A role's rows are found through its (role, ts) index, which
#: is only cheap when the window is bounded.
_LADDER_DAYS = (1, 7, 30, 120, 400)

#: At most this many served reads to fetch the latest value of many channels.
_MAX_LATEST_QUERIES = 6


#: Rows within this many seconds of a feed's newest reading are read together.
_LATEST_SPAN_S = 3


class _Refused(Exception):
    """An answer to give the caller as the error, in words."""


def _lit(text: str) -> str:
    """A quoted literal for the filter grammar. A quote inside it is never a real name."""
    if "'" in str(text):
        raise _Refused(f"{text!r} cannot be a name here (it holds a quote)")
    return f"'{text}'"


def _call(fn, params: dict[str, Any], ctx: SkillContext) -> dict[str, Any]:
    res = fn(params, ctx)
    if not res.ok:
        raise _Refused("; ".join(res.errors) or "the read failed")
    return res.value if isinstance(res.value, dict) else {}


def _groups(value: dict[str, Any]) -> list[dict[str, Any]]:
    data = value.get("data")
    if isinstance(data, dict):
        return list(data.get("groups") or [])
    return []


def _agg(ctx, *, table, column, fn, filter, group_by, window=None) -> list[dict[str, Any]]:
    params: dict[str, Any] = {
        "table": table,
        "column": column,
        "fn": fn,
        "filter": filter,
        "group_by": group_by,
    }
    if window:
        params["window"] = window
    return _groups(_call(gold.aggregate, params, ctx))


# ---------------------------------------------------------------------------
# the catalogue
# ---------------------------------------------------------------------------


def _catalogue_reads(ctx, flt, keys: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    last = _agg(ctx, table=CATALOGUE, column="last_ts", fn="max", filter=flt, group_by=keys)
    first = _agg(ctx, table=CATALOGUE, column="first_ts", fn="min", filter=flt, group_by=keys)
    return last, first


def _catalogue(ctx, site: str | None = None) -> list[dict[str, Any]]:
    """Every catalogued channel (optionally one site's) with its first and last reading and role.

    The role comes from the catalogue too (#2683), so a listing reads no readings. A node whose
    catalogue predates the ``role`` column answers without it, and each row says so in
    ``_roles`` (False), which sends the role questions down the older path that reads them.
    """
    keys = "site,feed,channel,unit"
    flt = f"site = {_lit(site)}" if site else None
    roles_catalogued = True
    try:
        try:
            last, first = _catalogue_reads(ctx, flt, keys + ",role")
        except _Refused as exc:
            if "no column 'role'" not in str(exc):
                raise
            roles_catalogued = False
            last, first = _catalogue_reads(ctx, flt, keys)
    except _Refused as exc:
        msg = str(exc)
        if "signal_catalogue" in msg or "no column" in msg.lower():
            raise _Refused(
                "this node has no signal catalogue yet, so channels cannot be listed; "
                "it is written by the conform pass"
            ) from None
        raise
    firsts = {
        (g.get("site"), g.get("feed"), g.get("channel"), g.get("unit")): g.get("value")
        for g in first
    }
    rows = []
    for g in last:
        k = (g.get("site"), g.get("feed"), g.get("channel"), g.get("unit"))
        lt, ft = fr.parse_instant(g.get("value")), fr.parse_instant(firsts.get(k))
        rows.append(
            {
                "site": g.get("site"),
                "feed": g.get("feed"),
                "channel": g.get("channel"),
                "unit": g.get("unit"),
                "role": g.get("role") if roles_catalogued else None,
                "_roles": roles_catalogued,
                "first_dt": ft,
                "last_dt": lt,
                "first_ts": fr.iso(ft) if ft else None,
                "last_ts": fr.iso(lt) if lt else None,
            }
        )
    rows.sort(key=lambda r: (str(r["feed"]), str(r["channel"])))
    return rows


def _resolve_site(params: dict[str, Any], ctx) -> tuple[str, list[dict[str, Any]]]:
    """``(site, its catalogue rows)``: the one named, the binding's, this node's own, or the only one.

    A site is named by any of its configured names, in any case or punctuation
    (:mod:`..site_names`).
    """
    from ..site_names import home_site, match_site

    named = str(params.get("site") or "").strip()
    if named:
        rows = _catalogue(ctx, named)
        if rows:
            return named, rows
        everything = _catalogue(ctx)
        sites = sorted({r["site"] for r in everything if r["site"]})
        meant = match_site(named, sites)
        if meant is not None:
            return meant, [r for r in everything if r["site"] == meant]
        raise _Refused(
            fr.unknown_message(
                "site",
                named,
                "",
                sites,
                listing=f"sites here: {', '.join(sites)}"
                if sites
                else "no site has any catalogued channel yet",
            )
        )
    everything = _catalogue(ctx)
    sites = sorted({r["site"] for r in everything if r["site"]})
    from ..read_target import current_binding

    bound = current_binding()
    if bound and bound[0] in sites:
        return bound[0], [r for r in everything if r["site"] == bound[0]]
    home = home_site()
    own = match_site(home, sites) if home else None
    if own is not None:
        # A node answering its own reads: a question that names no site is about this one.
        return own, [r for r in everything if r["site"] == own]
    if len(sites) == 1:
        return sites[0], everything
    if not sites:
        raise _Refused("no site has any catalogued channel yet; nothing has been conformed")
    raise _Refused(f"which site? pass --site; sites here: {', '.join(sites)}")


def _roles_catalogued(rows: list[dict[str, Any]] | None) -> bool:
    """Whether these catalogue rows carry each channel's role (a node at or after #2683)."""
    return bool(rows) and all(r.get("_roles") for r in rows)


def _site_roles(ctx, site: str, rows: list[dict[str, Any]] | None = None) -> list[str]:
    """Every role declared at ``site``: from its catalogue rows when they carry roles, else from
    the role list, which is only asked for to answer "did you mean"."""
    if _roles_catalogued(rows):
        return sorted({r["role"] for r in rows if r.get("role")})
    value = _call(gold.roles, {}, ctx)
    entries = (value.get("data") or {}).get("roles") or []
    return sorted(e["role"] for e in entries if site in (e.get("sites") or []) and e.get("role"))


def _unknown_role(ctx, site: str, role: str, rows: list[dict[str, Any]] | None = None) -> _Refused:
    roles = _site_roles(ctx, site, rows)
    return _Refused(
        fr.unknown_message(
            "role",
            role,
            site,
            roles,
            listing=f"roles here: {', '.join(roles)}" if roles else "this site declares no roles",
        )
    )


def _anchor(rows: list[dict[str, Any]]):
    stamps = [r["last_dt"] for r in rows if r["last_dt"]]
    return max(stamps) if stamps else None


def _window(start, end) -> dict[str, Any]:
    return {"column": "ts", "start": fr.iso(start), "end": fr.iso(end)}


def _role_channels(
    ctx, site: str, role: str, anchor, rows: list[dict[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """The channels answering ``role`` at ``site`` and when each last did.

    From the catalogue rows when they carry roles: no read at all (#2683). Otherwise (a node
    whose catalogue predates the role column) looked for in widening windows of readings that
    end at the site's latest reading, so the read is always bounded, and stops at the first
    window that finds any.
    """
    if _roles_catalogued(rows):
        return [
            {"feed": r["feed"], "channel": r["channel"], "unit": r["unit"], "last_dt": r["last_dt"]}
            for r in rows
            if r.get("role") == role
        ]
    if anchor is None:
        return []
    end = anchor + timedelta(seconds=1)
    flt = f"site = {_lit(site)} and role = {_lit(role)}"
    for days in _LADDER_DAYS:
        found = _agg(
            ctx,
            table=SIGNALS,
            column="ts",
            fn="max",
            filter=flt,
            group_by="feed,channel,unit",
            window=_window(end - timedelta(days=days), end),
        )
        if found:
            return [
                {
                    "feed": g.get("feed"),
                    "channel": g.get("channel"),
                    "unit": g.get("unit"),
                    "last_dt": fr.parse_instant(g.get("value")),
                }
                for g in found
            ]
    return []


def _sweep(
    ctx,
    site: str,
    rows: list[dict[str, Any]],
    *,
    span_s: int,
    column: str,
    fn: str,
    group_by: str,
    max_queries: int,
):
    """Yield ``(cluster, groups)`` reading each channel at its own last timestamp.

    Channels of one feed usually stop together, so one served read covers every
    channel whose last reading is within ``span_s`` of the newest one still
    pending in that feed; a channel that stopped long before its feed gets a read
    of its own. Each read names the feed and a short window, which is what keeps
    it an index lookup. At most ``max_queries`` reads are made.
    """
    pending: dict[Any, list[dict[str, Any]]] = {}
    for r in rows:
        if r["last_dt"]:
            pending.setdefault(r["feed"], []).append(r)
    queries = 0
    while pending and queries < max_queries:
        feed = next(iter(pending))
        group = sorted(pending[feed], key=lambda t: t["last_dt"], reverse=True)
        newest = group[0]["last_dt"]
        cluster = [t for t in group if (newest - t["last_dt"]).total_seconds() <= span_s]
        rest = [t for t in group if t not in cluster]
        if rest:
            pending[feed] = rest
        else:
            del pending[feed]
        queries += 1
        names = ", ".join(_lit(t["channel"]) for t in cluster)
        yield (
            cluster,
            _agg(
                ctx,
                table=SIGNALS,
                column=column,
                fn=fn,
                filter=f"site = {_lit(site)} and feed = {_lit(feed)} and channel in ({names})",
                group_by=group_by,
                window=_window(newest - timedelta(seconds=span_s), newest + timedelta(seconds=1)),
            ),
        )


#: How far back (days, before the site's latest reading) a channel's role is read from.
_ROLE_LOOKBACK_DAYS = (7, 120)


def _read_role_map(ctx, site: str, anchor) -> tuple[dict[tuple[Any, Any], str], str | None]:
    """``(role per (feed, channel), note)`` for ``site``, read from its readings.

    A role is carried by some of a channel's rows and not others, so it is read
    from a bounded window of the site's rows that have one (``role != ''`` is
    "has a role"; the grammar has no ``is not null``), not from a channel's last
    reading. The look-back widens once if the first window finds none. A read
    that fails leaves the roles blank and says so in the note.
    """
    end = anchor + timedelta(seconds=1)
    found: dict[tuple[Any, Any], str] = {}
    try:
        for days in _ROLE_LOOKBACK_DAYS:
            for g in _agg(
                ctx,
                table=SIGNALS,
                column="ts",
                fn="max",
                filter=f"site = {_lit(site)} and role != ''",
                group_by="feed,channel,role,unit",  # unit: the population guard refuses a blend
                window=_window(end - timedelta(days=days), end),
            ):
                found.setdefault((g.get("feed"), g.get("channel")), g.get("role"))
            if found:
                break
    except _Refused as exc:
        return {}, f"roles not read ({exc})"
    return found, None


#: Settings (``data_platform.toml``, declared in ``config.schema.json``).
ROLE_CACHE_SECONDS_KEY = "data_platform.channel_roles_cache_seconds"
ROLE_WAIT_SECONDS_KEY = "data_platform.channel_roles_wait_seconds"
#: Used when a setting is absent; the same numbers the schema declares as defaults.
_ROLE_CACHE_SECONDS = 900.0
_ROLE_WAIT_SECONDS = 3.0
ROLES_PENDING_NOTE = "roles are still being read from the readings; list again shortly to see them"

#: ``(read target, site)`` to ``(expires, roles, note)``. Roles are read at the
#: default access tier and never depend on who asks; whether the caller may see
#: the site at all is decided per call by the catalogue read before this is used.
_ROLE_CACHE: dict[tuple[str, str, str], tuple[float, dict[tuple[Any, Any], str], str | None]] = {}
_ROLE_INFLIGHT: dict[tuple[str, str, str], Future] = {}
_ROLE_LOCK = threading.Lock()
_ROLE_POOL: ThreadPoolExecutor | None = None
#: Moves on every reset, so a read that started before it does not write after it.
_ROLE_EPOCH = 0


def _role_setting(key: str, default: float) -> float:
    """A number from configuration: the registry first, then the extension's config file."""
    value: Any = None
    try:
        from axiom.infra.config import get_value

        value = get_value(key)
    except Exception:  # noqa: BLE001 - an unregistered key falls through to the file
        value = None
    if value is None:
        try:
            from axiom.infra.config import default_config_dir, load_config_file

            from ..timeseries.config import CONFIG_FILENAME

            value = load_config_file(default_config_dir() / CONFIG_FILENAME).get(key)
        except Exception:  # noqa: BLE001
            value = None
    try:
        return max(0.0, float(value)) if value is not None else default
    except (TypeError, ValueError):
        return default


def _role_key(site: str) -> tuple[str, str, str]:
    where = url = ""
    try:
        from ..read_target import resolve_read_target

        target = resolve_read_target()
        where, url = str(getattr(target, "where", "")), str(getattr(target, "face_url", "") or "")
    except Exception:  # noqa: BLE001 - an unresolved target shares one local key
        pass
    return (where, url, site)


def reset_role_cache() -> None:
    """Forget every kept role map (tests, and a process that changed its binding)."""
    global _ROLE_EPOCH
    with _ROLE_LOCK:
        _ROLE_EPOCH += 1
        _ROLE_CACHE.clear()
        _ROLE_INFLIGHT.clear()


def wait_for_role_reads(timeout: float = 30.0) -> None:
    """Block until the role reads in flight have finished (tests)."""
    with _ROLE_LOCK:
        pending = list(_ROLE_INFLIGHT.values())
    for future in pending:
        try:
            future.result(timeout=timeout)
        except Exception:  # noqa: BLE001 - the read's own failure is already kept as a note
            pass


def _fill_roles(key, ctx, site: str, anchor, keep_s: float, epoch: int):
    try:
        try:
            found, note = _read_role_map(ctx, site, anchor)
        except Exception as exc:  # noqa: BLE001 - kept as a note, never raised into a listing
            found, note = {}, f"roles not read ({type(exc).__name__})"
        with _ROLE_LOCK:
            if epoch == _ROLE_EPOCH:
                _ROLE_CACHE[key] = (time.monotonic() + keep_s, found, note)
        return found, note
    finally:
        with _ROLE_LOCK:
            if epoch == _ROLE_EPOCH:
                _ROLE_INFLIGHT.pop(key, None)


def _site_role_map(ctx, site: str, anchor) -> tuple[dict[tuple[Any, Any], str], str | None]:
    """The site's role map: kept for the configured period, waited for only as long as configured.

    A read that failed is kept as well, with its note, so a listing does not
    pay for the same failing read again until the period has passed.
    """
    keep_s = _role_setting(ROLE_CACHE_SECONDS_KEY, _ROLE_CACHE_SECONDS)
    if keep_s <= 0:
        return _read_role_map(ctx, site, anchor)
    wait_s = _role_setting(ROLE_WAIT_SECONDS_KEY, _ROLE_WAIT_SECONDS)
    key = _role_key(site)
    global _ROLE_POOL
    with _ROLE_LOCK:
        kept = _ROLE_CACHE.get(key)
        if kept is not None and time.monotonic() < kept[0]:
            return kept[1], kept[2]
        pending = _ROLE_INFLIGHT.get(key)
        if pending is None:
            if _ROLE_POOL is None:
                _ROLE_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="channel-roles")
            # In the caller's context, so the read is scoped to the same sites.
            pending = _ROLE_POOL.submit(
                contextvars.copy_context().run, _fill_roles, key, ctx, site, anchor, keep_s, _ROLE_EPOCH
            )
            _ROLE_INFLIGHT[key] = pending
    try:
        return pending.result(timeout=wait_s)
    except FutureTimeout:
        if kept is not None and kept[1]:
            return kept[1], None  # the last map read, while a newer one is read behind it
        return {}, ROLES_PENDING_NOTE


def _attach_roles(ctx, site: str, rows: list[dict[str, Any]]) -> str | None:
    """Fill ``role`` on each row, best effort. Returns a note when roles could not be read.

    The listing and, on a current node, the roles come from the catalogue, so there is
    nothing to attach (#2683). On a node whose catalogue predates the role column the roles
    come from the readings, through :func:`_site_role_map`. Roles that are not there (yet,
    or because the read failed) are blank and the note says why; this never fails the
    listing.
    """
    if _roles_catalogued(rows):
        return None
    anchor = _anchor(rows)
    if anchor is None:
        return None
    found, note = _site_role_map(ctx, site, anchor)
    if note and not found:
        return note
    for r in rows:
        r["role"] = found.get((r["feed"], r["channel"]))
    return note


def _public(row: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in row.items() if k not in ("first_dt", "last_dt") and not k.startswith("_")}


def _provenance(site: str, method: str, **extra: Any) -> dict[str, Any]:
    return {"source": f"gold.{CATALOGUE}, gold.{SIGNALS}", "method": method, "site": site, **extra}


# ---------------------------------------------------------------------------
# channels
# ---------------------------------------------------------------------------


def _only_role(ctx, site: str, role: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows answering ``role``. An empty answer is "no such role" until the role list says otherwise."""
    members = {(c["feed"], c["channel"]) for c in _role_channels(ctx, site, role, _anchor(rows), rows)}
    if not members:
        raise _unknown_role(ctx, site, role, rows)
    kept = [r for r in rows if (r["feed"], r["channel"]) in members]
    for r in kept:
        r["role"] = role
    return kept


def channels(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Each channel at a site with its feed, unit, role, and first and last reading."""
    try:
        site, rows = _resolve_site(params, ctx)
        role = str(params.get("role") or "").strip()
        note = None
        if role:
            rows = _only_role(ctx, site, role, rows)
        else:
            note = _attach_roles(ctx, site, rows)
    except _Refused as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    return SkillResult(
        ok=True,
        value={
            "data": {"site": site, "role": role or None, "channels": [_public(r) for r in rows]},
            "provenance": _provenance(
                site,
                "channels and their roles from the signal catalogue",
                rows=len(rows),
                **({"note": note} if note else {}),
            ),
        },
    )


# ---------------------------------------------------------------------------
# deposits
# ---------------------------------------------------------------------------

DEPOSITS = "deposit_status"
_DEPOSIT_KEYS = "site,file_name,outcome,reason,readings,channels,first_ts,last_ts"
_OUTCOMES = ("landed", "declined", "failed")


def _deposit_site(params: dict[str, Any]) -> str:
    named = str(params.get("site") or "").strip()
    if named:
        return named
    from ..read_target import current_binding

    bound = current_binding()
    if bound and bound[0]:
        return bound[0]
    raise _Refused("which site? pass --site")


def deposits(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """What became of each file a site delivered: landed, declined or failed, and why."""
    try:
        site = _deposit_site(params)
        outcome = str(params.get("outcome") or "").strip().lower()
        if outcome and outcome not in _OUTCOMES:
            raise _Refused(f"outcome is one of {', '.join(_OUTCOMES)}; not {outcome!r}")
        flt = f"site = {_lit(site)}"
        groups = _agg(
            ctx, table=DEPOSITS, column="read_at", fn="max", filter=flt, group_by=_DEPOSIT_KEYS
        )
    except _Refused as exc:
        if DEPOSITS in str(exc):
            return SkillResult(
                ok=False,
                errors=["this node has no deposit status yet; it is written by the conform pass"],
            )
        return SkillResult(ok=False, errors=[str(exc)])
    files = [
        {
            "file": g.get("file_name"),
            "outcome": g.get("outcome"),
            "reason": g.get("reason"),
            "readings": g.get("readings"),
            "channels": g.get("channels"),
            "first_ts": g.get("first_ts"),
            "last_ts": g.get("last_ts"),
            "read_at": g.get("value"),
        }
        for g in groups
    ]
    files.sort(key=lambda f: str(f["read_at"] or ""), reverse=True)
    summary = {name: sum(1 for f in files if f["outcome"] == name) for name in _OUTCOMES}
    landed = [f["last_ts"] for f in files if f["outcome"] == "landed" and f["last_ts"]]
    shown = [f for f in files if not outcome or f["outcome"] == outcome]
    return SkillResult(
        ok=True,
        value={
            "data": {
                "site": site,
                "summary": summary,
                "newest_reading": max(map(str, landed)) if landed else None,
                "files": shown,
            },
            "provenance": _provenance(
                site,
                "the conform pass's record of each delivered file",
                rows=len(shown),
                source=f"gold.{DEPOSITS}",
                note=(
                    "Only files the conform pass has read are listed. A delivered file that is "
                    "absent here is waiting, or its source is held."
                ),
            ),
        },
    )


# ---------------------------------------------------------------------------
# latest
# ---------------------------------------------------------------------------


def _fetch_latest(ctx, site: str, rows: list[dict[str, Any]]) -> None:
    """Fill ``ts`` and ``value`` (and ``role``) on each row: the reading at its channel's last timestamp."""
    for cluster, groups in _sweep(
        ctx,
        site,
        rows,
        span_s=_LATEST_SPAN_S,
        column="value",
        fn="max",
        group_by="channel,unit,ts,role",
        max_queries=_MAX_LATEST_QUERIES,
    ):
        best: dict[Any, tuple[Any, Any, Any, Any]] = {}
        for g in groups:
            ts = fr.parse_instant(g.get("ts"))
            name = g.get("channel")
            if ts is not None and (name not in best or ts > best[name][0]):
                best[name] = (ts, g.get("value"), g.get("role"), g.get("uncertainty"))
        for r in cluster:
            if r["channel"] in best:
                r["ts_dt"], r["value"], found_role, r["uncertainty"] = best[r["channel"]]
                r["role"] = r["role"] or found_role


def _reading_uncertainty(row: dict[str, Any]) -> dict[str, Any] | None:
    """The served bound for one reading, with absence stated rather than dropped (ADR-265 D7).

    A node older than per-group uncertainty answers without the key, so a read value
    with no bound says so in the envelope's own words instead of leaving a gap that
    reads like "nothing to report". An unread channel has no value and no bound.
    """
    if row.get("ts_dt") is None:
        return None
    served = row.get("uncertainty")
    if served is not None:
        return served
    from axiom.uncertainty.serving import Served

    return Served(fn="max", note="the node's answer carried no uncertainty for this reading").payload()


def latest(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """The most recent value of each channel at a site, optionally one role or one channel."""
    try:
        site, rows = _resolve_site(params, ctx)
        role = str(params.get("role") or "").strip()
        channel = str(params.get("channel") or "").strip()
        if role and channel:
            raise _Refused("pass --role or --channel, not both")
        if role:
            rows = _only_role(ctx, site, role, rows)
        elif channel:
            names = sorted({r["channel"] for r in rows if r["channel"]})
            rows = [r for r in rows if r["channel"] == channel]
            if not rows:
                raise _Refused(
                    fr.unknown_message(
                        "channel",
                        channel,
                        site,
                        names,
                        listing=f"see: {fr.cli_name()} data channels --site {site}",
                    )
                )
        note = None
        if not role:
            note = _attach_roles(ctx, site, rows)
        _fetch_latest(ctx, site, rows)
    except _Refused as exc:
        return SkillResult(ok=False, errors=[str(exc)])
    out = []
    for r in rows:
        ts = r.get("ts_dt")
        out.append(
            {
                "feed": r["feed"],
                "channel": r["channel"],
                "unit": r["unit"],
                "role": r["role"],
                "ts": fr.iso(ts) if ts else None,
                "value": r.get("value"),
                "uncertainty": _reading_uncertainty(r),
                "last_ts": r["last_ts"],
            }
        )
    unfetched = sum(1 for o in out if o["ts"] is None)
    return SkillResult(
        ok=True,
        value={
            "data": {
                "site": site,
                "role": role or None,
                "channel": channel or None,
                "readings": out,
                "unfetched": unfetched,
            },
            "provenance": _provenance(
                site,
                "reading at each channel's last timestamp in the signal catalogue",
                rows=len(out),
                **(
                    {
                        "note": "; ".join(
                            n
                            for n in (
                                f"{unfetched} channel(s) not read; narrow with --role or --channel"
                                if unfetched
                                else "",
                                note or "",
                            )
                            if n
                        )
                    }
                    if (unfetched or note)
                    else {}
                ),
            ),
        },
    )


# ---------------------------------------------------------------------------
# show
# ---------------------------------------------------------------------------


def _flatten(series_value: dict[str, Any], fallback: dict[str, Any]) -> list[dict[str, Any]]:
    data = series_value.get("data")
    if not isinstance(data, dict):
        return []
    rows: list[dict[str, Any]] = []

    def _point(p: dict[str, Any], key: dict[str, Any]) -> dict[str, Any]:
        # A served point's bound and quality ride with it (ADR-265 D7): dropping them
        # here is how every surface downstream of `show` lost the ±.
        out = {"t": p.get("t"), "value": p.get("value"), "uncertainty": p.get("uncertainty"), **key}
        if "quality" in p:
            out["quality"] = p["quality"]
        return out

    for item in data.get("series") or []:
        if isinstance(item, dict) and "points" in item:
            key = item.get("key") or {}
            for p in item["points"]:
                rows.append(_point(p, key))
        elif isinstance(item, dict):
            rows.append(_point(item, fallback))
    for r in rows:
        if r.get("t") is not None:
            dt = fr.parse_instant(r["t"])
            r["t"] = fr.iso(dt) if dt else str(r["t"])
    return rows


def _stored(value: dict[str, Any], points: list[dict[str, Any]], *, channels: int, bucket: str,
            fn: str) -> tuple[dict[str, Any] | None, str | None]:
    """What the stored readings behind a bucketed series are, and the sentence that says so.

    A point is the bucket's aggregate of whatever the feed stores, and a feed need not store means:
    it may store one reading a minute, taken at one moment of it. Both facts are said, from what the
    read itself reported (how many stored rows carried each derivation label), and how often a
    reading is stored is measured from the window and labelled as measured. Nothing is said when the
    read did not report its composition (an older node).
    """
    from ..window_stats import derivation_words

    comp = (value.get("provenance") or {}).get("composition") or {}
    counts = comp.get("derivation") or comp.get("unit") or {}
    rows = sum(int(n or 0) for n in counts.values())
    if not rows or not points:
        return None, None
    labels = {str(k): int(n) for k, n in (comp.get("derivation") or {}).items() if k}
    stamps = [dt for dt in (fr.parse_instant(p.get("t")) for p in points) if dt is not None]
    bucket_s = fr.interval_seconds(bucket.replace(" ", ""))
    covered = (max(stamps) - min(stamps)).total_seconds() + bucket_s if stamps else 0.0
    gap = covered * max(channels, 1) / rows if covered else None
    stored = {"derivation": labels, "readings": rows, "seconds_per_reading": gap,
              "basis": "measured from this window"}
    if rows == len(points):
        lead = (f"Each point is one stored reading: a {bucket} bucket holds no more than one, "
                f"so no {fn} was taken.")
    else:
        lead = f"Each point is the {fn} of the stored readings in its {bucket}."
    if gap is None:
        rate = "readings at a rate that could not be measured from this window"
    elif gap >= 1.0:
        rate = f"one reading every {gap:.4g} s ({stored['basis']})"
    else:
        rate = f"{1.0 / gap:.4g} readings a second ({stored['basis']})"
    return stored, f"{lead} The feed stores {rate}; {derivation_words(labels)}."


def _which(ctx, site: str, rows: list[dict[str, Any]], target: str, anchor, *, _alias: bool = True):
    """``(kind, target, role members)``: a channel if it is one here, else a role if it has readings."""
    names = {r["channel"] for r in rows if r["channel"]}
    if target in names:
        return "channel", target, []
    lowered = {n.lower(): n for n in names}
    members = _role_channels(ctx, site, target, anchor, rows)
    if members:
        return "role", target, members
    if target.lower() in lowered:
        return "channel", lowered[target.lower()], []
    roles = _site_roles(ctx, site, rows)
    for r in roles:
        if r.lower() == target.lower():
            found = _role_channels(ctx, site, r, anchor, rows)
            if found:
                return "role", r, found
    if _alias:
        # A name the site declares as another name for a role or a channel (``role_aliases``).
        from ..role_aliases import resolve as _alias_of

        meant = _alias_of(site, target)
        if meant and meant != target:
            return _which(ctx, site, rows, meant, anchor, _alias=False)
    raise _Refused(
        fr.unknown_message(
            "role or channel",
            target,
            site,
            roles + sorted(names),
            listing=f"see: {fr.cli_name()} data roles; {fr.cli_name()} data channels --site {site}",
        )
    )


def show(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """A series for a role or a channel, with the site, window and bucket worked out."""
    target = str(params.get("target") or "").strip()
    if not target:
        return SkillResult(
            ok=False,
            errors=[
                f"show what? name a role or a channel; see them with: {fr.cli_name()} data roles"
            ],
        )
    try:
        site, rows = _resolve_site(params, ctx)
        feed_arg = str(params.get("feed") or "").strip()
        anchor = _anchor(rows)
        kind, target, members = _which(ctx, site, rows, target, anchor)

        if kind == "role":
            last_dt = max((m["last_dt"] for m in members if m["last_dt"]), default=None)
            feeds = sorted({m["feed"] for m in members if m["feed"]})
            names = sorted({m["channel"] for m in members})
            units = sorted({m["unit"] for m in members if m["unit"]})
            filt = f"site = {_lit(site)} and role = {_lit(target)}"
            if feeds:
                filt += (
                    f" and feed = {_lit(feeds[0])}"
                    if len(feeds) == 1
                    else f" and feed in ({', '.join(_lit(f) for f in feeds)})"
                )
            group_by = "feed,channel,unit"
            fallback: dict[str, Any] = {}
        else:
            hits = [
                r
                for r in rows
                if r["channel"] == target and (not feed_arg or r["feed"] == feed_arg)
            ]
            if not hits:
                feeds = sorted({r["feed"] for r in rows if r["channel"] == target})
                raise _Refused(
                    f"channel {target!r} is not in feed {feed_arg!r} at {site}; "
                    f"its feed is {', '.join(feeds)}"
                )
            if len({h["feed"] for h in hits}) > 1:
                raise _Refused(
                    f"channel {target!r} exists in more than one feed at {site} "
                    f"({', '.join(sorted({h['feed'] for h in hits}))}); pass --feed"
                )
            hit = hits[0]
            last_dt = hit["last_dt"]
            feeds, names, units = [hit["feed"]], [target], [hit["unit"]] if hit["unit"] else []
            filt = (
                f"site = {_lit(site)} and feed = {_lit(hit['feed'])} and channel = {_lit(target)}"
            )
            group_by = None
            fallback = {"feed": hit["feed"], "channel": target, "unit": hit["unit"]}

        # A day a person names is the site's calendar day, not a UTC one (chat study item 4).
        from ..site_names import site_timezone

        tz = site_timezone(site)
        zone = fr.zone_of(tz)
        win = fr.resolve_window(
            start=params.get("start"),
            end=params.get("end"),
            day=params.get("day"),
            last=params.get("last"),
            yesterday=bool(params.get("yesterday")),
            tz=tz,
        )
        defaulted = win is None
        if win is None:
            if last_dt is None:
                raise _Refused(f"{target!r} at {site} has no readings to show")
            win = fr.resolve_window(day=last_dt.astimezone(zone).date().isoformat(), tz=tz)
        every = str(params.get("every") or "").strip()
        bucket = (
            fr.interval_words(every)
            if every
            else fr.choose_bucket(fr.window_seconds(win.start, win.end) or 3600)
        )

        series_params: dict[str, Any] = {
            "table": SIGNALS,
            "column": "value",
            "time_column": "ts",
            "bucket": bucket,
            "fn": str(params.get("fn") or "mean"),
            "filter": filt,
            "window": {"column": "ts", "start": win.start, "end": win.end},
        }
        if group_by:
            series_params["group_by"] = group_by
        for passthrough in ("allow_mixed", "allow_mixed_units", "include_synthetic", "include_bad"):
            if params.get(passthrough):
                series_params[passthrough] = True
        value = _call(gold.series, series_params, ctx)
        points = _flatten(value, fallback)
        if not points:
            last_day = last_dt.astimezone(zone).date().isoformat() if last_dt else None
            between = f"between {win.start or '...'} and {win.end or '...'}"
            tail = (
                f"; its last reading was {last_day}; try --day {last_day}"
                if last_day
                else "; it has no readings on record"
            )
            raise _Refused(f"no readings at {site} for {kind} {target} {between}{tail}")
    except (_Refused, fr.WindowError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])

    day = ""
    s, e = fr.parse_instant(win.start), fr.parse_instant(win.end)
    if s and e:
        ls = s.astimezone(zone)
        if ls.hour == ls.minute == ls.second == 0 and fr.day_bounds(ls.date().isoformat(), tz) == (s, e):
            day = ls.date().isoformat()
    out: dict[str, Any] = {
        "data": {
            "site": site,
            "kind": kind,
            "target": target,
            "channels": names,
            "feeds": feeds,
            "window": {"start": win.start, "end": win.end},
            "day": day,
            "timezone": fr.zone_name(tz),
            "defaulted_window": defaulted,
            "bucket": bucket,
            "fn": series_params["fn"],
            "units": units,
            "series": points,
        },
        "provenance": {**(value.get("provenance") or {}), "site": site},
    }
    stored, said = _stored(value, points, channels=len(names), bucket=bucket, fn=series_params["fn"])
    if stored is not None:
        out["data"]["stored"] = stored
        out["data"]["what_a_reading_is"] = said
    if value.get("served"):
        out["served"] = value["served"]
    if len(units) == 1:
        out["unit"] = {"value": units[0]}
    return SkillResult(ok=True, value=out)


__all__ = ["channels", "latest", "show"]
