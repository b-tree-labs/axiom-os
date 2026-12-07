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
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

#: Grades. ``ungraded`` is a real outcome, not a missing one.
FRESH, STALE, UNGRADED, DORMANT = "fresh", "stale", "ungraded", "dormant"

#: The shortest limit an OBSERVED cadence can set. A feed that arrives in bursts has a
#: measured gap of seconds, and four times that called it stale a minute after a burst.
#: The check runs daily, so no limit below an hour can be acted on anyway. A declared
#: expectation is not floored: a person asked for it.
FLOOR_HOURS = 1.0
#: A feed quiet for longer than this is dormant: said once a week, not in every alert.
DORMANT_HOURS = 14 * 24.0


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


def _day(last_ts: str | None) -> str:
    """The day data last arrived, as ``Nov 26``: short and stable while the feed stays quiet."""
    if not last_ts:
        return "the start"
    return datetime.fromisoformat(str(last_ts).replace("Z", "+00:00")).strftime("%b %d").replace(" 0", " ")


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
        sql = text(
            "SELECT site, feed, points AS n, last_ts, "
            "EXTRACT(EPOCH FROM typical_gap) AS typical_gap_s, model_ref "
            "FROM gold.ingest_freshness WHERE site = ANY(:sites) ORDER BY 1, 2"
        )
    else:
        binds = {}
        sql = text(
            "SELECT site, feed, points AS n, last_ts, "
            "EXTRACT(EPOCH FROM typical_gap) AS typical_gap_s, model_ref "
            "FROM gold.ingest_freshness WHERE TRUE ORDER BY 1, 2"
        )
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
            rows = conn.execute(sql, binds).fetchall()
    except Exception as exc:  # noqa: BLE001 — an unreachable store is a report
        from ..query_timeout import note_if_timeout

        note_if_timeout(exc, verb="data.ingest_freshness", elapsed_s=time.monotonic() - started,
                        source="gold.ingest_freshness")
        return SkillResult(
            ok=False, errors=[f"could not read gold.ingest_freshness: {type(exc).__name__}: {exc}"]
        )

    expect = params.get("expect_hours")

    def _declared_for(feed: str) -> float | None:
        if isinstance(expect, dict):
            v = expect.get(feed)
            return float(v) if v is not None else None
        return float(expect) if expect is not None else None

    feeds: list[dict[str, Any]] = []
    for r in rows:
        last = r.last_ts.isoformat() if r.last_ts else None
        age = _age_hours(last, now)

        # A declared cadence overrides; otherwise the feed's OWN observed
        # cadence, four times over, which is `gold.ingest_stale`'s rule
        # stated in the same terms. This used to refuse to grade anything
        # undeclared — which is how a site sat four months stale with nothing
        # said, because nobody had declared a cadence for it.
        declared = _declared_for(r.feed)
        observed = getattr(r, "typical_gap_s", None)
        if declared is not None:
            limit, basis = declared, "declared"
        elif observed:
            limit, basis = max(float(observed) / 3600.0 * 4, FLOOR_HOURS), "observed cadence"
        else:
            limit, basis = None, "no cadence"

        if age is None or limit is None:
            grade = UNGRADED
        else:
            grade = STALE if age > limit else FRESH
        feeds.append(
            {
                "basis": basis,
                # The CANONICAL id, not the one the row is stored under. A site
                # reported under both its names reads as two sites, and the
                # count in the summary line below would say so.
                "site": registry.resolve(r.site),
                "feed": r.feed,
                "rows": int(r.n),
                "last_ts": last,
                "age_hours": round(age, 2) if age is not None else None,
                "expect_hours": limit,
                "typical_gap_s": float(observed) if observed else None,
                "grade": grade,
            }
        )

    stale = [s for s in feeds if s["grade"] == STALE]
    # Dormant is a subset of stale: still a failed check, but said once a week.
    dormant = [s for s in stale if (s["age_hours"] or 0) > DORMANT_HOURS]
    recent = [s for s in stale if s not in dormant]
    ungraded = [s for s in feeds if s["grade"] == UNGRADED]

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

    # --- telling someone ----------------------------------------------------
    # Off by default: the skill is read-only and an operator inspecting
    # freshness should not page anyone by looking. The scheduled cadence turns
    # it on; a human at a terminal does not.
    alerted = None
    if params.get("alert") and stale:
        from .. import _herald

        def _subject(f: dict[str, Any]) -> str:
            # Stable while the feed stays quiet, so a repeat folds; a feed that resumes
            # and stops again is a new subject, which is a new outage.
            return f"{f['site']} / {f['feed']} quiet since {_day(f['last_ts'])}"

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
                ),
            )

    return SkillResult(
        ok=not stale,
        value={
            "feeds": feeds,
            "stale": len(stale),
            "dormant": len(dormant),
            "ungraded": len(ungraded),
            "checked_at": now.isoformat(),
            "alert_receipt": alerted,
        },
        actions_taken=actions,
        errors=[
            f"{s['site']}/{s['feed']}: last data {_when(s['last_ts'])}, "
            f"{plain_duration(s['age_hours'] or 0)} ago (expected within {plain_duration(s['expect_hours'])})"
            for s in stale
        ],
    )


__all__ = ["DORMANT", "FRESH", "STALE", "UNGRADED", "plain_duration", "run"]
