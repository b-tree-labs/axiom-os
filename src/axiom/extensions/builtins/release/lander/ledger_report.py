# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The four numbers RIVET is judged by, per repository and across the fleet (R1, #2390).

A pure function from decision records to a report: no clock, no database, no forge. The
skill ``release.ledger_report`` reads the records from the gold view (``release.gold``) and
hands them here.

- **Ready to main:** for each pull request's first landing, landing time minus the time it
  became ready; the median and p90 (nearest rank), for every landing and split by who landed
  it (RIVET, or a person by hand; ingest reads hand merges from the forge).
- **Holds by reason:** pull requests held per reason code, how long they were held (a hold
  lasts until the pull request's next record, or the end of the window when none came), and
  how many of them were held with green checks.
- **Fixer:** pull requests that got a fix, how many of those then landed, the hand-offs to a
  person, and the spend against the cap. Spend is the sum of the records' ``cost_usd``.
- **Revert rate:** landings later reverted, over landings.

Beside them: the pass-level stops by reason (how often and for how long landing stopped),
and the slow landings, each with what the ledger holds about why it waited. A number with
nothing under it is ``None`` and renders as "no data", never as zero.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from axiom.extensions.builtins.release.lander.decisions import BY_PERSON, PASS, DecisionRecord

#: The default window, and what "slow" means for a landing.
DEFAULT_DAYS = 14
DEFAULT_SLOW_MINUTES = 15.0
#: The fixer's monthly spend cap in dollars, unless the caller names another.
DEFAULT_CAP_USD = 50.0
#: Check states that mean green.
GREEN = frozenset({"passing", "success", "green"})
#: Hold reasons that mean the fixer handed the pull request to a person.
FIXER_HANDOFFS = frozenset({"fixer-handoff", "fixer-unavailable"})


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _minutes(start: datetime, end: datetime) -> float:
    return max(0.0, (end - start).total_seconds() / 60.0)


def _p90(values: Sequence[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]


def _spread(values: Sequence[float]) -> dict[str, Any]:
    return {
        "count": len(values),
        "p50_minutes": round(float(statistics.median(values)), 1) if values else None,
        "p90_minutes": round(float(_p90(values)), 1) if values else None,
    }


def lander_of(record: DecisionRecord) -> str:
    """``rivet`` for a landing RIVET made, ``person`` for one a person made by hand."""
    return "person" if record.reason_code == BY_PERSON or (record.actor or "rivet") != "rivet" else "rivet"


def _timed(records: Iterable[DecisionRecord]) -> list[tuple[datetime, DecisionRecord]]:
    out = [(moment, record) for record in records if (moment := _when(record.decided_at)) is not None]
    out.sort(key=lambda item: item[0])
    return out


def _intervals(
    timed: Sequence[tuple[datetime, DecisionRecord]], until: datetime
) -> list[tuple[datetime, datetime, DecisionRecord]]:
    """Each record with the time it lasted: to the next record of the same key, or ``until``."""
    by_key: dict[tuple[str, int], list[tuple[datetime, DecisionRecord]]] = {}
    for moment, record in timed:
        by_key.setdefault(record.key, []).append((moment, record))
    spans = []
    for items in by_key.values():
        for index, (moment, record) in enumerate(items):
            end = items[index + 1][0] if index + 1 < len(items) else max(until, moment)
            spans.append((moment, end, record))
    spans.sort(key=lambda item: item[0])
    return spans


def numbers(
    records: Iterable[DecisionRecord],
    *,
    until: datetime,
    slow_minutes: float = DEFAULT_SLOW_MINUTES,
    cap_usd: float | None = DEFAULT_CAP_USD,
) -> dict[str, Any]:
    """The report's numbers for one set of records (one repository, or the whole fleet)."""
    timed = _timed(records)
    spans = _intervals(timed, until)
    pulls = [(start, end, r) for start, end, r in spans if r.pr != PASS]
    passes = [(start, end, r) for start, end, r in spans if r.pr == PASS]

    # Landings: each pull request's first, by whoever landed it.
    lands: dict[tuple[str, int], tuple[datetime, DecisionRecord]] = {}
    for moment, record in timed:
        if record.decision == "land" and record.pr != PASS:
            lands.setdefault(record.key, (moment, record))
    waits: dict[str, list[float]] = {"all": [], "rivet": [], "person": []}
    lands_by = {"rivet": 0, "person": 0}
    for moment, record in lands.values():
        who = lander_of(record)
        lands_by[who] += 1
        ready = _when(record.ready_at)
        if ready is not None and moment >= ready:
            waits["all"].append(_minutes(ready, moment))
            waits[who].append(_minutes(ready, moment))

    # Holds: pull requests per reason, time held, and how many were green while held.
    holds: dict[str, dict[str, Any]] = {}
    for start, end, record in pulls:
        if record.decision != "hold":
            continue
        code = record.reason_code or "unknown"
        row = holds.setdefault(code, {"pulls": set(), "spans": [], "open": set(), "green": set()})
        row["pulls"].add(record.key)
        row["spans"].append(_minutes(start, end))
        if end >= until and record.key not in lands:
            row["open"].add(record.key)
        if (record.checks or "").lower() in GREEN:
            row["green"].add(record.key)
    holds_by_reason = {
        code: {
            "pulls": len(row["pulls"]),
            "minutes": round(sum(row["spans"]), 1),
            "median_minutes": round(float(statistics.median(row["spans"])), 1),
            "still_held": len(row["open"]),
            "green_pulls": len(row["green"]),
        }
        for code, row in sorted(holds.items(), key=lambda item: (-len(item[1]["pulls"]), item[0]))
    }

    # Pass-level stops: how often landing stopped, and for how long.
    stops: dict[str, dict[str, Any]] = {}
    for start, end, record in passes:
        if record.decision != "stop":
            continue
        row = stops.setdefault(record.reason_code or "unknown", {"count": 0, "minutes": 0.0})
        row["count"] += 1
        row["minutes"] = round(row["minutes"] + _minutes(start, end), 1)

    # The fixer: a pull request that got a fix, and whether it then landed.
    first_fix: dict[tuple[str, int], datetime] = {}
    spend = [r.cost_usd for _, r in timed if r.cost_usd is not None]
    for moment, record in timed:
        if record.decision == "fix":
            first_fix.setdefault(record.key, moment)
    fixed_then_landed = sum(1 for key, at in first_fix.items() if key in lands and lands[key][0] >= at)
    handoffs = {r.key for _, r in timed if r.decision == "hold" and r.reason_code in FIXER_HANDOFFS}
    spent = round(float(sum(spend)), 2) if spend else None
    fixer = {
        "fixed_pulls": len(first_fix),
        "landed_after_fix": fixed_then_landed,
        "success_rate": (fixed_then_landed / len(first_fix)) if first_fix else None,
        "handed_to_person": len(handoffs),
        "spend_usd": spent,
        "cap_usd": cap_usd,
        "share_of_cap": (spent / cap_usd) if spent is not None and cap_usd else None,
    }

    # Reverts.
    reverted = {r.key for _, r in timed if r.decision == "revert"}
    reverted_lands = len(reverted & set(lands))

    # Slow landings, with what the ledger says about the wait.
    stop_spans = [(s, e, r) for s, e, r in passes if r.decision == "stop"]
    slow = []
    for moment, record in lands.values():
        ready = _when(record.ready_at)
        if ready is None or _minutes(ready, moment) <= slow_minutes:
            continue
        held = []
        for start, end, other in pulls:
            if other.key != record.key or other.decision != "hold" or start >= moment or end <= ready:
                continue
            held.append(
                {
                    "code": other.reason_code or "unknown",
                    "minutes": round(_minutes(max(start, ready), min(end, moment)), 1),
                    "checks": other.checks,
                    "reason": other.reason,
                }
            )
        stopped = []
        for start, end, other in stop_spans:
            if other.repo != record.repo or start >= moment or end <= ready:
                continue
            stopped.append(
                {"code": other.reason_code or "unknown", "minutes": round(_minutes(max(start, ready), min(end, moment)), 1)}
            )
        slow.append(
            {
                "repo": record.repo,
                "pr": record.pr,
                "landed_by": lander_of(record),
                "who": record.actor,
                "ready_at": ready.isoformat(),
                "landed_at": moment.isoformat(),
                "minutes": round(_minutes(ready, moment), 1),
                "holds": held,
                "stops": stopped,
                "explained": bool(held or stopped),
            }
        )
    slow.sort(key=lambda item: -item["minutes"])

    moments = [moment for moment, _ in timed]
    return {
        "records": len(timed),
        "window": {
            "first": moments[0].isoformat() if moments else None,
            "last": moments[-1].isoformat() if moments else None,
        },
        "lands": len(lands),
        "lands_by": lands_by,
        "ready_to_main": {who: _spread(values) for who, values in waits.items()},
        "held_pulls": len({key for row in holds.values() for key in row["pulls"]}),
        "holds_by_reason": holds_by_reason,
        "stops_by_reason": stops,
        "fixer": fixer,
        "reverts": len(reverted),
        "reverted_lands": reverted_lands,
        "revert_rate": (reverted_lands / len(lands)) if lands else None,
        "slow_minutes": slow_minutes,
        "slow_landings": slow,
    }


def build(
    records: Iterable[DecisionRecord],
    *,
    until: datetime,
    since: datetime | None = None,
    repos: Sequence[str] = (),
    slow_minutes: float = DEFAULT_SLOW_MINUTES,
    cap_usd: float | None = DEFAULT_CAP_USD,
) -> dict[str, Any]:
    """The report: the fleet's numbers, each repository's, and the repositories with no data.

    ``repos`` names repositories that should be there; one with no record in the window is
    listed under ``no_data`` rather than left out.
    """
    chosen = []
    for record in records:
        moment = _when(record.decided_at)
        if moment is None or (since is not None and moment < since) or moment > until:
            continue
        chosen.append(record)
    by_repo: dict[str, list[DecisionRecord]] = {}
    for record in chosen:
        by_repo.setdefault(record.repo, []).append(record)
    options = {"until": until, "slow_minutes": slow_minutes, "cap_usd": cap_usd}
    return {
        "since": since.isoformat() if since else None,
        "until": until.isoformat(),
        "fleet": numbers(chosen, **options),
        "repos": {repo: numbers(rows, **options) for repo, rows in sorted(by_repo.items())},
        "no_data": sorted(set(repos) - set(by_repo)),
    }


# --- text --------------------------------------------------------------------------------


def _span(minutes: float | None) -> str:
    if minutes is None:
        return "no data"
    whole = int(round(minutes))
    return f"{whole // 60}h {whole % 60:02d}m" if whole >= 60 else f"{whole}m"


def _rate(value: float | None) -> str:
    return "no data" if value is None else f"{value:.0%}"


def _timing(spread: Mapping[str, Any]) -> str:
    if not spread["count"]:
        return "no data"
    return f"p50 {_span(spread['p50_minutes'])}, p90 {_span(spread['p90_minutes'])} ({spread['count']})"


def render_numbers(name: str, n: Mapping[str, Any], *, slow_limit: int = 10) -> list[str]:
    """The lines for one repository or the fleet."""
    if not n["records"]:
        return [f"{name}: no data in this window."]
    lines = [f"{name}: {n['records']} records, {str(n['window']['first'])[:16]} to {str(n['window']['last'])[:16]} UTC"]
    lines.append(
        f"  Ready to main: {_timing(n['ready_to_main']['all'])}; "
        f"by RIVET {_timing(n['ready_to_main']['rivet'])}; by hand {_timing(n['ready_to_main']['person'])}"
    )
    lines.append(f"  Landed: {n['lands']} ({n['lands_by']['rivet']} by RIVET, {n['lands_by']['person']} by hand)")
    if n["holds_by_reason"]:
        lines.append(f"  Held: {n['held_pulls']} pull requests")
        for code, row in n["holds_by_reason"].items():
            extra = []
            if row["green_pulls"]:
                extra.append(f"{row['green_pulls']} green")
            if row["still_held"]:
                extra.append(f"{row['still_held']} still held")
            tail = f"; {', '.join(extra)}" if extra else ""
            lines.append(
                f"    {code}: {row['pulls']} pull requests, {_span(row['minutes'])} in all, "
                f"median {_span(row['median_minutes'])}{tail}"
            )
    else:
        lines.append("  Held: no data (no hold recorded)")
    if n["stops_by_reason"]:
        stops = "; ".join(f"{code} {row['count']}x, {_span(row['minutes'])}" for code, row in n["stops_by_reason"].items())
        lines.append(f"  Landing stopped: {stops}")
    fixer = n["fixer"]
    if fixer["fixed_pulls"]:
        lines.append(
            f"  Fixer: {fixer['landed_after_fix']} of {fixer['fixed_pulls']} fixed pull requests landed "
            f"({_rate(fixer['success_rate'])}); {fixer['handed_to_person']} handed to a person"
        )
    else:
        lines.append(f"  Fixer: no data (no fix recorded); {fixer['handed_to_person']} handed to a person")
    cap = f"${fixer['cap_usd']:.0f} cap" if fixer["cap_usd"] else "no cap set"
    if fixer["spend_usd"] is None:
        lines.append(f"  Fixer spend: no data (no record carries a cost) against the {cap}")
    else:
        share = f" ({_rate(fixer['share_of_cap'])})" if fixer["share_of_cap"] is not None else ""
        lines.append(f"  Fixer spend: ${fixer['spend_usd']:.2f} against the {cap}{share}")
    if n["revert_rate"] is None:
        lines.append(f"  Revert rate: no data (nothing landed); reverts recorded: {n['reverts']}")
    else:
        lines.append(f"  Revert rate: {n['reverted_lands']} of {n['lands']} landings ({_rate(n['revert_rate'])})")
    slow = n["slow_landings"]
    if slow:
        unexplained = sum(1 for item in slow if not item["explained"])
        lines.append(
            f"  Waited over {_span(n['slow_minutes'])} from ready to main: {len(slow)} "
            f"({unexplained} with no hold or stop recorded)"
        )
        for item in slow[:slow_limit]:
            why = [f"{h['code']} {_span(h['minutes'])}" + (" (green)" if (h["checks"] or "").lower() in GREEN else "") for h in item["holds"]]
            why += [f"landing stopped: {s['code']} {_span(s['minutes'])}" for s in item["stops"]]
            lines.append(
                f"    {item['repo']}#{item['pr']}: {_span(item['minutes'])}, landed by "
                f"{'RIVET' if item['landed_by'] == 'rivet' else item['who'] or 'a person'}; "
                + ("; ".join(why) if why else "no lander decision recorded while it waited")
            )
        if len(slow) > slow_limit:
            lines.append(f"    ... {len(slow) - slow_limit} more (--format json lists them all)")
    return lines


def render(report: Mapping[str, Any], *, where: str = "") -> str:
    """The report as plain text: the fleet first, then each repository."""
    lines = []
    window = f"since {str(report['since'])[:16]} UTC" if report.get("since") else "all records"
    repos = report["repos"]
    if not repos:
        lines.append(f"No decisions recorded ({window}).")
    else:
        lines.append(f"RIVET decision ledger, {window}, {len(repos)} repositories with data")
        if len(repos) > 1:
            lines.extend(render_numbers("Fleet", report["fleet"], slow_limit=10))
            lines.append("")
            lines.append("By repository: landed (RIVET / by hand), ready to main p50 / p90, most-held reason, revert rate")
            for repo, n in repos.items():
                top = next(iter(n["holds_by_reason"]), "none")
                p = n["ready_to_main"]["all"]
                lines.append(
                    f"  {repo}: {n['lands']} ({n['lands_by']['rivet']} / {n['lands_by']['person']}), "
                    f"{_span(p['p50_minutes'])} / {_span(p['p90_minutes'])}, {top}, {_rate(n['revert_rate'])}"
                )
        else:
            for repo, n in repos.items():
                lines.extend(render_numbers(repo, n))
    for repo in report.get("no_data") or ():
        lines.append(f"  {repo}: no data in this window")
    if where:
        lines.append(f"Read from: {where}")
    return "\n".join(lines)


__all__ = [
    "DEFAULT_CAP_USD",
    "DEFAULT_DAYS",
    "DEFAULT_SLOW_MINUTES",
    "build",
    "lander_of",
    "numbers",
    "render",
    "render_numbers",
]
