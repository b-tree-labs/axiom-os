# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``data.stats``: statistics over a window of readings, for a role or for named channels.

One read skill behind the terminal verb, the model's tool, the MCP tool and the "/" menu entry
(ADR-056). It works out the site, the channels and their feeds the way ``data.show`` does, reads
the stored readings of those channels over one bounded span from gold, and hands them to
:mod:`..window_stats`, which computes everything and says what it withheld.

Why its own skill: ``data.aggregate`` answers one number for one column, ``data.series`` answers
buckets that never overlap and computes them in the database, and ``data.show`` is ``series`` asked
the short way. None of them can return a slope, overlapping rolling windows, the spread of several
channels around their mean, or a ranking of windows, and none of them sees how many stored readings
a statistic rests on. This one reads the readings themselves, bounded, and computes in one place.

The read always names the site, each channel's feed, the channels and both ends of the span, so it
uses the readings' index; a call without a span is refused before anything is read. A bound install
sends the whole verb to its node (``read_target.FOLLOWS_THE_BINDING``): the readings never leave it.
"""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

from .. import friendly as fr
from .. import gold_query as gq
from .. import role_aliases
from .. import window_stats as ws
from . import friendly, gold

VERB = "data.stats"
#: Most candidates a "did you mean" offers.
MAX_CANDIDATES = 6


class _DidYouMean(Exception):
    """A name this site does not have, with the real names it could be."""

    def __init__(self, message: str, asked: str, candidates: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.asked, self.candidates = asked, candidates


def _forwarded(params: dict[str, Any]) -> SkillResult | None:
    """The node's answer when this install is bound to one; ``None`` when the readings are here."""
    from ..read_target import ask, resolve_read_target

    target = resolve_read_target()
    if target.where != "binding":
        return None
    return ask(target, verb=VERB, params={k: v for k, v in params.items() if k != "dsn"})


def _read(params: dict[str, Any], ctx: SkillContext, query: dict[str, Any]) -> dict[str, Any]:
    """The stored readings for ``query``, through the one door every gold read passes."""
    from axiom.infra.site_authority import read_scope

    result = gold._run(
        params, ctx,
        lambda cur: gq.window_readings(
            cur, feeds=query["feeds"], channels=query["channels"], start=query["start"],
            end=query["end"], limit=query["limit"], site_scope=read_scope(query["site"]),
            access_tiers=gold._access_tiers(params, ctx), restricted_tables=gold._restricted(params),
            include_synthetic=bool(params.get("include_synthetic")),
        ),
        verb=VERB, cost_class="series",
    )
    if not result.ok:
        raise friendly._Refused("; ".join(result.errors) or "the read failed")
    return result.value


def _candidate(name: str, kind: str, rows: list[dict[str, Any]], members: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": name, "kind": kind,
        "units": sorted({m["unit"] for m in members if m.get("unit")}),
        "feeds": sorted({m["feed"] for m in members if m.get("feed")}),
    }
    if kind == "role":
        out["channels"] = sorted({m["channel"] for m in members})
    out["call"] = {"target": name}
    return out


def _unknown(ctx, site: str, rows: list[dict[str, Any]], asked: str, anchor) -> _DidYouMean:
    """The refusal for a name the site does not have: the words, and the candidates as data."""
    roles = friendly._site_roles(ctx, site, rows)
    names = sorted({r["channel"] for r in rows if r["channel"]})
    message = fr.unknown_message(
        "role or channel", asked, site, roles + names,
        listing=f"see: {fr.cli_name()} data roles; {fr.cli_name()} data channels --site {site}")
    guesses = fr.close_matches(asked, roles + names) or (roles + names)
    candidates = []
    for guess in guesses[:MAX_CANDIDATES]:
        if guess in roles:
            candidates.append(_candidate(
                guess, "role", rows, friendly._role_channels(ctx, site, guess, anchor, rows)))
        else:
            candidates.append(_candidate(guess, "channel", rows, [r for r in rows if r["channel"] == guess]))
    return _DidYouMean(message, asked, candidates)


def _one(ctx, site: str, rows: list[dict[str, Any]], name: str, anchor, feed: str):
    """``(kind, name, members)`` for one name: a channel, a role, or neither (``None``)."""
    channels = {r["channel"] for r in rows if r["channel"]}
    lowered = {c.lower(): c for c in channels}
    if name not in channels:
        members = friendly._role_channels(ctx, site, name, anchor, rows)
        if members:
            return "role", name, [{**m, "role": name} for m in members]
        for role in friendly._site_roles(ctx, site, rows):
            if role.lower() == name.lower():
                found = friendly._role_channels(ctx, site, role, anchor, rows)
                if found:
                    return "role", role, [{**m, "role": role} for m in found]
        if name.lower() not in lowered:
            return None
        name = lowered[name.lower()]
    hits = [r for r in rows if r["channel"] == name and (not feed or r["feed"] == feed)]
    if not hits:
        feeds = sorted({r["feed"] for r in rows if r["channel"] == name})
        raise friendly._Refused(
            f"channel {name!r} is not in feed {feed!r} at {site}; its feed is {', '.join(feeds)}")
    if len({h["feed"] for h in hits}) > 1:
        raise friendly._Refused(
            f"channel {name!r} exists in more than one feed at {site} "
            f"({', '.join(sorted({h['feed'] for h in hits}))}); pass --feed")
    return "channel", name, [dict(hits[0])]


def resolve(ctx, site: str, rows: list[dict[str, Any]], target: str, feed: str = ""):
    """``(kind, target, members, resolved)`` for what was asked for.

    One name is a channel, a role, or an alias the site declares for one of those
    (:mod:`..role_aliases`). Several names, separated by commas, are channels. A name the site does
    not have raises :class:`_DidYouMean` with the real names it could be; nothing is guessed.
    """
    anchor = friendly._anchor(rows)
    names = [n.strip() for n in str(target).split(",") if n.strip()]
    resolved: dict[str, Any] | None = None
    found = []
    for name in names:
        hit = _one(ctx, site, rows, name, anchor, feed)
        if hit is None:
            meant = role_aliases.resolve(site, name)
            hit = _one(ctx, site, rows, meant, anchor, feed) if meant else None
            if hit is None:
                raise _unknown(ctx, site, rows, name, anchor)
            resolved = {"asked": name, "as": hit[1], "by": role_aliases.RESOLVED_BY}
        found.append(hit)
    if len(found) == 1:
        kind, name, members = found[0]
        return kind, name, members, resolved
    members = []
    for _kind, _name, part in found:
        members += [m for m in part if (m["feed"], m["channel"]) not in {(x["feed"], x["channel"]) for x in members}]
    return "channels", ", ".join(name for _k, name, _m in found), members, resolved


def _seconds(text: Any, flag: str) -> float | None:
    if text is None or str(text).strip() == "":
        return None
    try:
        return fr.parse_duration(str(text)).total_seconds()
    except (fr.WindowError, ValueError):
        raise ws.StatsError(f"cannot read {text!r} as a length of time for {flag}; use 60s, 10m or 1h") from None


def _members_with_readings(members, read: dict[str, Any], include_bad: bool):
    """Each channel with its readings, its derivation labels, and how many bad readings were left out."""
    terms: dict[Any, list[tuple[str, float, bool]]] = {}
    for t in read.get("terms") or ():
        terms.setdefault(t["key"], []).append((t["symbol"], t["coefficient"], t["independent"]))
    by: dict[tuple[Any, Any], list[ws.Reading]] = {}
    labels: dict[tuple[Any, Any], dict[str, int]] = {}
    left_out = 0
    for r in read.get("readings") or ():
        if not include_bad and r.get("quality") == gq.BAD_QUALITY:
            left_out += 1
            continue
        key = (r["feed"], r["channel"])
        ts = r["ts"] if hasattr(r["ts"], "timestamp") else fr.parse_instant(r["ts"])
        by.setdefault(key, []).append(ws.Reading(
            t=ts.timestamp(), value=float(r["value"]),
            u=None if r.get("uncertainty") is None else float(r["uncertainty"]),
            terms=tuple(terms.get(r.get("key"), ()))))
        if r.get("derivation"):
            label = labels.setdefault(key, {})
            label[str(r["derivation"])] = label.get(str(r["derivation"]), 0) + 1
    out = [({"channel": m["channel"], "feed": m["feed"], "unit": m.get("unit"), "role": m.get("role")},
            by.get((m["feed"], m["channel"]), []), labels.get((m["feed"], m["channel"]), {}))
           for m in members]
    return out, left_out


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Statistics of a role's channels, or of named channels, over a span and over rolling windows."""
    forwarded = _forwarded(params)
    if forwarded is not None:
        return forwarded
    target = str(params.get("target") or "").strip()
    if not target:
        return SkillResult(ok=False, errors=[
            f"statistics of what? name a role, a channel, or channels separated by commas; "
            f"see them with: {fr.cli_name()} data roles"])
    try:
        site, rows = friendly._resolve_site(params, ctx)
        kind, target, members, resolved = resolve(ctx, site, rows, target, str(params.get("feed") or "").strip())

        from ..site_names import site_timezone

        tz = site_timezone(site)
        win = fr.resolve_window(
            start=params.get("start"), end=params.get("end"), day=params.get("day"),
            last=params.get("last"), yesterday=bool(params.get("yesterday")), tz=tz)
        if win is None or not (win.start and win.end):
            raise friendly._Refused(
                "refused: name the span to read with start and end (or day, last, or yesterday); "
                "a read of the readings with no bounded span does not use the index and is not run")
        start, end = fr.parse_instant(win.start), fr.parse_instant(win.end)
        window_s, step_s = _seconds(params.get("window"), "--window"), _seconds(params.get("step"), "--step")
        min_readings = int(params.get("min_readings") or ws.MIN_READINGS_DEFAULT)
        if min_readings < ws.MIN_READINGS_FLOOR:
            raise ws.StatsError(
                f"min_readings is at least {ws.MIN_READINGS_FLOOR}: a standard deviation or a rate of "
                "change from fewer readings is not one")
        span_s = (end - start).total_seconds()
        if span_s <= 0:
            raise ws.StatsError("the span ends before it starts; pass a start earlier than the end")
        # Everything that can be refused is refused before the readings are read.
        ws.check_windows(span_s, window_s, step_s)
        rule = ws.check_rank(params.get("rank"))

        query = {"site": site, "feeds": sorted({m["feed"] for m in members}),
                 "channels": sorted({m["channel"] for m in members}),
                 "start": start, "end": end, "limit": ws.MAX_READINGS}
        read = _read(params, ctx, query)
        if len(read.get("readings") or ()) > ws.MAX_READINGS:
            raise ws.StatsError(
                f"refused: the span holds more than {ws.MAX_READINGS:,} readings for these channels, the "
                "limit for one call, and none are left out to fit; narrow the span or name fewer channels")
        with_readings, left_out = _members_with_readings(members, read, bool(params.get("include_bad")))
        if not any(readings for _m, readings, _d in with_readings):
            last = max((m.get("last_dt") for m in members if m.get("last_dt")), default=None)
            tail = (f"; its last reading was {fr.iso(last)}" if last else "; it has no readings on record")
            raise friendly._Refused(
                f"no readings at {site} for {target} between {win.start} and {win.end}{tail}")
        data = ws.compute(
            with_readings, start=start.timestamp(), end=end.timestamp(), window_s=window_s, step_s=step_s,
            min_readings=min_readings, population=bool(params.get("population")), rank=rule)
    except _DidYouMean as exc:
        meant = {"asked": exc.asked, "site": site, "candidates": exc.candidates}
        fix = ("call again with target set to one of: " + ", ".join(c["name"] for c in exc.candidates)
               if exc.candidates else f"list the names with {fr.cli_name()} data roles")
        return SkillResult(
            ok=False, errors=[str(exc)], value={"did_you_mean": meant},
            unmet=[{"id": "name.unknown", "why": str(exc), "fix": fix, "hints": exc.candidates}])
    except (friendly._Refused, fr.WindowError, ws.StatsError) as exc:
        return SkillResult(ok=False, errors=[str(exc)])

    extra = {"kind": kind, "resolved": resolved, "timezone": fr.zone_name(tz),
             "left_out": {"bad_quality": left_out}}
    value = ws.present(data, site=site, target=target, source=str(read.get("source") or "gold.signals"),
                       method=str(read.get("method") or ""), extra=extra)
    if left_out:
        line = (f"{left_out} reading(s) the data checks marked bad were left out; "
                "include_bad puts them back.")
        value["summary"].append(line)
        value["text"] += "\n" + line
    return SkillResult(ok=True, value=value)


__all__ = ["VERB", "resolve", "run"]
