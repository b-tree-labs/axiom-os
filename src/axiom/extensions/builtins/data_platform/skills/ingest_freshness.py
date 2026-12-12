# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``data.ingest_freshness`` — which feeds stopped advancing, and when.

`silence()` and :class:`CreditedGuard` watch a **live producer's** feed and
are excellent at it — but they run inside the producer. They cannot say that
a site's data stopped advancing four months ago, because in that case the
producer is not running to notice. That is a state seen on a live node: 17.4M rows,
last one 2026-05-20, and nothing anywhere said so.

A feed that has stopped looks identical to a healthy one if you only count
rows, and row counts are what people look at.

**This reads `gold.ingest_freshness`.** Silver is the working tier and gold
is what is served; a status report is a serving path, and this one used to
reach past the published surface into the intermediate one — then re-derive,
in Python, an answer the gold view already gave.

It gave a better one. `gold.ingest_freshness` carries ``typical_gap``: the
feed's OWN observed cadence, self-calibrated from its arrivals. So
staleness needs no declaration from anybody — ``gold.ingest_stale`` flags a
lag beyond four times it, and a 1/min feed trips after ~4 min while a daily
one trips after ~4 days, with no per-feed threshold to maintain.

This skill had argued the opposite: that without a declared cadence it must
refuse to grade, because "a threshold invented here would be a number nobody
agreed to". That is right about an INVENTED threshold and wrong about a
MEASURED one — and it is why a site sat four months stale under a report that
was working as designed, because nobody had declared a cadence for it.

A declared expectation now overrides the observed cadence rather than being
a precondition for an answer. ``ungraded`` remains for a feed with neither.

**A feed delivered in batches is graded by its delivery cadence.** ``typical_gap``
is the gap between READINGS. A feed that measures every minute and is delivered
once a night got a one-hour limit from it and was stale every morning while
healthy. Gold also publishes ``delivery_gap``, the usual quiet between deliveries
(conform records when rows land), and the limit is the slower of the two rules:
four reading gaps, or two delivery gaps (the batch being filled and the one that
is due). A declared ``expect_hours`` still overrides both, from the call's params
or, for a node, from the ``data.freshness.expect_hours`` setting; params win.

**A finding is not a failure.** A sweep that read gold and graded the feeds has
succeeded, whatever it found: ``ok`` is true and the stale feeds are in
``value["findings"]``. Returning ``ok=False`` for them made the daily sweep a
failed scheduled job as well, a second alert for the one condition HERALD was
already told about. ``ok=False`` is kept for a check that could not run.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

#: Grades. ``ungraded`` is a real outcome, not a missing one. ``historical`` is a feed the node
#: keeps on purpose and does not expect to deliver (``data.freshness.historical``).
FRESH, STALE, UNGRADED, DORMANT, HISTORICAL = "fresh", "stale", "ungraded", "dormant", "historical"

#: The shortest limit an OBSERVED cadence can set. A feed that arrives in bursts has a
#: measured gap of seconds, and four times that called it stale a minute after a burst.
#: The check runs daily, so no limit below an hour can be acted on anyway. A declared
#: expectation is not floored: a person asked for it.
FLOOR_HOURS = 1.0
#: A feed quiet for longer than this is dormant: said once a week, not in every alert.
DORMANT_HOURS = 14 * 24.0
#: A feed delivered in batches is stale after this many delivery gaps with nothing new: the
#: batch being filled, and the one that is due.
DELIVERY_GAPS = 2.0
#: The node setting that declares cadences, ``{feed: hours}``. A call's ``expect_hours`` wins.
EXPECT_SETTING = "data.freshness.expect_hours"
#: The node setting naming feeds kept on purpose but not expected to deliver: a finished data set,
#: or a source that may come back. A list of ``site/feed`` or ``feed`` names.
HISTORICAL_SETTING = "data.freshness.historical"


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" + ("" if n == 1 else "s")


def plain_duration(hours: float) -> str:
    """A span in words a person reads: ``12 minutes``, ``1 day 9 hours``, ``6 months``."""
    if hours < 1:
        return _plural(max(1, round(hours * 60)), "minute")
    if hours < 24:
        return _plural(int(hours), "hour")
    days, rest = divmod(int(hours), 24)
    if hours < DORMANT_HOURS:
        return _plural(days, "day") + (f" {_plural(rest, 'hour')}" if rest else "")
    if days < 60:
        return _plural(days, "day")
    return _plural(days // 30, "month")


def _when(last_ts: str | None) -> str:
    if not last_ts:
        return "never"
    dt = datetime.fromisoformat(str(last_ts).replace("Z", "+00:00"))
    return dt.strftime("%b %d, %H:%M UTC").replace(" 0", " ")


def _age_hours(last_ts: str | None, now: datetime) -> float | None:
    if not last_ts:
        return None
    try:
        dt = datetime.fromisoformat(str(last_ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        # A naive timestamp cannot be aged against UTC without inventing an
        # offset, and an hour of invented offset is an hour of invented
        # freshness. Report it as unknown rather than guess.
        return None
    return (now - dt).total_seconds() / 3600.0


def _hours_map(raw: Any) -> dict[str, float]:
    """``{feed: hours}`` from a mapping or its JSON text; anything else is nothing declared."""
    if isinstance(raw, str):
        import json

        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, float] = {}
    for feed, hours in raw.items():
        try:
            out[str(feed)] = float(hours)
        except (TypeError, ValueError):
            continue
    return out


def node_declared_hours() -> dict[str, float]:
    """The cadences this node declares in the ``data.freshness.expect_hours`` setting.

    The settings file is TOML, and the store flattens a table to one dotted key per entry, so
    ``[data.freshness.expect_hours]`` with ``"loop.batch" = 72`` reads back as the key
    ``data.freshness.expect_hours.loop.batch``. A feed name may itself hold dots, so everything
    after the prefix is the feed. A map stored whole (JSON text from ``axi settings set``) is
    read too. No settings store is nothing declared, never a failed check.
    """
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        merged = SettingsStore().all()
    except Exception:  # noqa: BLE001 — no settings store is "nothing declared"
        return {}
    declared = _hours_map(merged.get(EXPECT_SETTING))
    prefix = EXPECT_SETTING + "."
    declared.update(_hours_map({k[len(prefix):]: v for k, v in merged.items() if k.startswith(prefix)}))
    return declared


def node_historical() -> set[str]:
    """The ``site/feed`` and ``feed`` names in the ``data.freshness.historical`` setting.

    A list, JSON text of one, or comma-separated text. No settings store is nothing named.
    """
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        raw = SettingsStore().all().get(HISTORICAL_SETTING)
    except Exception:  # noqa: BLE001 — no settings store is "nothing named"
        return set()
    if isinstance(raw, str):
        import json

        try:
            raw = json.loads(raw)
        except ValueError:
            raw = raw.split(",")
    if not isinstance(raw, (list, tuple, set)):
        return set()
    return {str(n).strip() for n in raw if str(n).strip()}


_SELECT = "SELECT site, feed, points AS n, last_ts, EXTRACT(EPOCH FROM typical_gap) AS typical_gap_s, model_ref"
#: ``last_delivery`` and ``delivery_gap`` were added to gold.ingest_freshness with the delivery
#: cadence. A node whose gold has not been brought up to this code yet lacks them, and is graded
#: by readings alone rather than failed. Fixed statements, never assembled from input.
_WITH_DELIVERY = _SELECT + ", last_delivery, EXTRACT(EPOCH FROM delivery_gap) AS delivery_gap_s"
_QUERIES = {
    (True, True): _WITH_DELIVERY + " FROM gold.ingest_freshness WHERE site = ANY(:sites) ORDER BY 1, 2",
    (True, False): _WITH_DELIVERY + " FROM gold.ingest_freshness WHERE TRUE ORDER BY 1, 2",
    (False, True): _SELECT + " FROM gold.ingest_freshness WHERE site = ANY(:sites) ORDER BY 1, 2",
    (False, False): _SELECT + " FROM gold.ingest_freshness WHERE TRUE ORDER BY 1, 2",
}


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Report per-feed freshness for one site, or every site.

    Params: ``site`` (optional — all sites when absent), ``expect_hours``
    (optional dict ``{feed: hours}`` or a single number applied to every
    feed), ``now`` (optional ISO string, for tests).
    """
    from sqlalchemy import text

    from axiom.infra.db import engine_for

    now_param = params.get("now")
    now = (
        datetime.fromisoformat(str(now_param).replace("Z", "+00:00"))
        if now_param
        else datetime.now(UTC)
    )

    site = params.get("site")
    # A site that changed name keeps its history under the old id, so a
    # question about the new one would report a feed as never having
    # arrived while 28 million of its rows sat under the former name. The
    # ids are widened on the way in and the answer is labelled with the
    # canonical one on the way out — otherwise one site reports twice and
    # both halves look stale.
    from axiom.infra.site_identity import identities

    registry = identities()
    if site:
        wanted = list(registry.aliases_of(registry.resolve(str(site)))) or [str(site)]
        binds: dict[str, Any] = {"sites": wanted}
    else:
        binds = {}
    one_site = bool(site)

    # Read the GOLD view, which already computes this — and computes it
    # better. `gold.ingest_freshness` carries `typical_gap`, the feed's
    # OWN observed cadence, so staleness needs no declaration from anyone:
    # `gold.ingest_stale` flags lag beyond four times it. This skill was
    # re-deriving a cruder version in Python against silver and refusing
    # to grade anything without a declared `expect_hours`.
    #
    # Two implementations of one rule drift, and the one in SQL was the
    # better of the two. A declared expectation is now an OVERRIDE of the
    # self-calibrated cadence rather than a precondition for an answer.
    started = time.monotonic()
    try:
        # engine_for is INSIDE the try: building the engine is where an
        # unreachable or misconfigured store fails, and it was outside — so a
        # refused connection raised out of a skill whose whole contract is to
        # report rather than raise. Caught by its own test.
        eng = engine_for("data_platform")
        eng = eng[0] if isinstance(eng, tuple) else eng
        with eng.connect() as conn:
            try:
                rows = conn.execute(text(_QUERIES[(True, one_site)]), binds).fetchall()
            except Exception as exc:  # noqa: BLE001 — only a missing delivery column is retried
                if "delivery" not in str(exc):
                    raise
                conn.rollback()
                rows = conn.execute(text(_QUERIES[(False, one_site)]), binds).fetchall()
    except Exception as exc:  # noqa: BLE001 — an unreachable store is a report
        from ..query_timeout import note_if_timeout

        note_if_timeout(exc, verb="data.ingest_freshness", elapsed_s=time.monotonic() - started,
                        source="gold.ingest_freshness")
        return SkillResult(
            ok=False, errors=[f"could not read gold.ingest_freshness: {type(exc).__name__}: {exc}"]
        )

    expect = params.get("expect_hours")
    # The node's declarations first, the call's over them: a schedule row's params win.
    declared_map = node_declared_hours()
    if isinstance(expect, dict):
        declared_map.update(_hours_map(expect))

    historical = node_historical()

    def _is_historical(site_id: str, feed: str) -> bool:
        return feed in historical or f"{site_id}/{feed}" in historical

    def _declared_for(feed: str) -> float | None:
        if expect is not None and not isinstance(expect, dict):
            return float(expect)
        return declared_map.get(feed)

    feeds: list[dict[str, Any]] = []
    for r in rows:
        last = r.last_ts.isoformat() if r.last_ts else None
        age = _age_hours(last, now)

        # A declared cadence overrides; otherwise the feed's OWN observed
        # cadence, four times over, which is `gold.ingest_stale`'s rule
        # stated in the same terms. This used to refuse to grade anything
        # undeclared — which is how a site sat four months stale with nothing
        # said, because nobody had declared a cadence for it.
        #
        # A feed delivered in batches is judged by the slower of its two cadences: its readings
        # may be a minute apart while it lands once a night, and the reading rule alone made such
        # a feed stale every morning. Two delivery gaps: the batch being filled and the one due.
        declared = _declared_for(r.feed)
        observed = getattr(r, "typical_gap_s", None)
        delivery = getattr(r, "delivery_gap_s", None)
        delivery_limit = float(delivery) / 3600.0 * DELIVERY_GAPS if delivery else None
        if declared is not None:
            limit, basis = declared, "declared"
        elif observed:
            limit, basis = max(float(observed) / 3600.0 * 4, FLOOR_HOURS), "observed cadence"
            if delivery_limit is not None and delivery_limit > limit:
                limit, basis = delivery_limit, "delivery cadence"
        elif delivery_limit is not None:
            limit, basis = max(delivery_limit, FLOOR_HOURS), "delivery cadence"
        else:
            limit, basis = None, "no cadence"
        last_delivery = getattr(r, "last_delivery", None)

        if age is None or limit is None:
            grade = UNGRADED
        else:
            grade = STALE if age > limit else FRESH
        # A feed the node keeps on purpose is not an outage while it is quiet: it is reported, and
        # nobody is told. The data is untouched (still in gold, still queryable, never purged). If
        # it delivers again it is graded like any other feed and the report says it resumed.
        canonical = registry.resolve(r.site)
        named_historical = _is_historical(canonical, r.feed) or _is_historical(r.site, r.feed)
        if named_historical and grade != FRESH:
            grade = HISTORICAL
        feeds.append(
            {
                "basis": basis,
                # The CANONICAL id, not the one the row is stored under. A site
                # reported under both its names reads as two sites, and the
                # count in the summary line below would say so.
                "site": canonical,
                "feed": r.feed,
                "rows": int(r.n),
                "last_ts": last,
                "age_hours": round(age, 2) if age is not None else None,
                "expect_hours": limit,
                "typical_gap_s": float(observed) if observed else None,
                "delivery_gap_s": float(delivery) if delivery is not None else None,
                "last_delivery": last_delivery.isoformat() if last_delivery else None,
                "grade": grade,
                "resumed": named_historical and grade == FRESH,
            }
        )

    stale = [s for s in feeds if s["grade"] == STALE]
    # Dormant is a subset of stale: still a failed check, but said once a week.
    dormant = [s for s in stale if (s["age_hours"] or 0) > DORMANT_HOURS]
    recent = [s for s in stale if s not in dormant]
    ungraded = [s for s in feeds if s["grade"] == UNGRADED]
    kept = [s for s in feeds if s["grade"] == HISTORICAL]
    resumed = [s for s in feeds if s["resumed"]]

    actions = [f"{len(feeds)} feed(s) across {len({s['site'] for s in feeds})} site(s)"]
    for s in feeds:
        age = f"{s['age_hours']:.1f}h" if s["age_hours"] is not None else "age unknown"
        actions.append(
            f"   {s['site']:<16} {s['feed']:<20} {s['grade']:<9} "
            f"{s['rows']:>10,}  last {s['last_ts'] or '?'}  ({age})"
        )
    if ungraded:
        # Named, not silently folded into "fine". A feed nobody declared an
        # expectation for is a feed nobody can be alerted about.
        actions.append(
            f"{len(ungraded)} feed(s) are UNGRADED — no declared cadence, so "
            "age is reported and not judged. Nothing will alert on these."
        )

    for s in kept:
        actions.append(
            f"HISTORICAL {s['site']}/{s['feed']}: kept on purpose, last data {_when(s['last_ts'])}; "
            "no alert is raised for it"
        )
    for s in resumed:
        actions.append(
            f"{s['site']}/{s['feed']} resumed: it is named historical and is delivering again, "
            f"last data {_when(s['last_ts'])}"
        )

    # --- telling someone ----------------------------------------------------
    # Off by default: the skill is read-only and an operator inspecting
    # freshness should not page anyone by looking. The scheduled cadence turns
    # it on; a human at a terminal does not.
    alerted = None
    if params.get("alert") and stale:
        from axiom.infra import tenants as _tenants

        from .. import _herald

        def _subject(f: dict[str, Any]) -> str:
            # The feed's stable key: no date in it, so a feed quiet for a week is one subject
            # that has held for a week, not a new subject each day (prd-notices NT-NM-2).
            return f"{f['site']} / {f['feed']}"

        def _named(f: dict[str, Any]) -> dict[str, Any]:
            # What a person reads instead of the key, and when the quiet began (NT-NM-1).
            since = None
            if f.get("last_ts"):
                try:
                    since = datetime.fromisoformat(str(f["last_ts"]).replace("Z", "+00:00"))
                except ValueError:
                    since = None
            return {"subject_name": f"{f['feed']} at {_tenants.label(f['site'])}", "since": since}

        # One cause for every feed that stopped, so HERALD holds them as one incident,
        # tells a person once, and tells them once more only when another feed joins
        # (ADR-252; the HERALD quality PRD D3). Dormant feeds are a separate, low
        # cause: they wait for the digest and never join an alert about today.
        for f in sorted(recent, key=lambda s: -(s["age_hours"] or 0)):
            receipt = _herald.publish_event(
                "data.ingest.stale",
                "Data has stopped arriving from one or more feeds.",
                priority="high",
                payload={"feed": f, "checked_at": now.isoformat()},
                cause=_herald.condition(
                    "feed_stale",
                    "data.feed",
                    _subject(f),
                    "FeedQuiet",
                    why="no new data has arrived for longer than usual",
                    fix="Check that the source and the collector that feeds it are running",
                    evidence_ref="gold.ingest_freshness",
                    **_named(f),
                ),
            )
            alerted = alerted or receipt
        if recent:
            actions.append(
                f"told HERALD about {len(recent)} feed(s) that stopped arriving (data.ingest.stale)"
                if alerted
                else "HERALD publish was attempted and did not complete"
            )
        for f in dormant:
            _herald.publish_event(
                "data.ingest.dormant",
                f"Feeds have been quiet for more than {int(DORMANT_HOURS // 24)} days.",
                priority="low",
                payload={"feed": f, "checked_at": now.isoformat()},
                cause=_herald.condition(
                    "feed_dormant",
                    "data.feed",
                    _subject(f),
                    "FeedDormant",
                    why=f"nothing has arrived for more than {int(DORMANT_HOURS // 24)} days",
                    fix="If the feed was retired on purpose, no action is needed; otherwise check its source",
                    evidence_ref="gold.ingest_freshness",
                    **_named(f),
                ),
            )

    findings = [
        f"{s['site']}/{s['feed']}: last data {_when(s['last_ts'])}, "
        f"{plain_duration(s['age_hours'] or 0)} ago (expected within {plain_duration(s['expect_hours'])})"
        for s in stale
    ]
    actions.extend(f"STALE {f}" for f in findings)
    # The check ran and graded every feed, so it succeeded, whatever it found. A stale feed is
    # a finding, reported in `findings` and to HERALD; as an error it also made the scheduled
    # sweep a failed job, a second alert for the same condition every day.
    return SkillResult(
        ok=True,
        value={
            "feeds": feeds,
            "stale": len(stale),
            "dormant": len(dormant),
            "ungraded": len(ungraded),
            "historical": len(kept),
            "resumed": [f"{s['site']}/{s['feed']}" for s in resumed],
            "findings": findings,
            "checked_at": now.isoformat(),
            "alert_receipt": alerted,
        },
        actions_taken=actions,
    )


__all__ = [
    "DORMANT",
    "FRESH",
    "HISTORICAL",
    "STALE",
    "UNGRADED",
    "node_declared_hours",
    "node_historical",
    "plain_duration",
    "run",
]
