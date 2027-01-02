"""Slow landing down while the month's CI budget runs out, so it never runs out (#2395).

When a GitHub Actions budget is used up, every job stops: checks, landings and deploys. A
repository can run a daily check that keeps one open issue labelled ``ci-budget`` with
``<!-- ci-budget month=YYYY-MM ... -->`` and "**$spent** of a **$budget** budget". This reads it.

* **warn:** past 80% and on course to pass 100% before the month ends. A landing starts only
  for three ready pull requests, or when one has waited 12 hours, and branches that are merely
  behind are not brought up to date (each update runs every check again).
* **stop:** past 97%. Only urgent pull requests land.

A pull request with an urgent label always lands, and the rest that are ready go with it at
warn: they share its run. No issue, an old one, last month's or an unreadable one: nothing
slows down. It never touches a batch that is already being tested.
"""

from __future__ import annotations

import calendar
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

LABEL = "ci-budget"
WRITER = "github-actions[bot]"
_MONTH = re.compile(r"<!-- ci-budget month=(\d{4}-\d{2})\b")
#: The repository's own daily cap uses the same line, with the day in the marker.
_DAILY = " daily="
_SPEND = re.compile(r"\*\*\$([\d,]+(?:\.\d+)?)\*\* of a \*\*\$([\d,]+(?:\.\d+)?)\*\* budget")
_FRESH = timedelta(hours=36)


@dataclass(frozen=True)
class Budget:
    state: str = "ok"
    text: str = ""


def month_gone(now: datetime) -> float:
    days = calendar.monthrange(now.year, now.month)[1]
    return (now.day - 1 + (now.hour + now.minute / 60) / 24) / days


def judge(issues: object, *, now: datetime, warn_pct: float, stop_pct: float) -> Budget:
    """The budget state the open issue describes. Anything unclear is ``ok``."""
    now = now.astimezone(UTC)
    for item in issues if isinstance(issues, list) else []:
        if not isinstance(item, Mapping) or item.get("by") != WRITER:
            continue
        body = str(item.get("body") or "")
        month, spend = _MONTH.search(body), _SPEND.search(body)
        try:
            updated = datetime.fromisoformat(str(item.get("updated")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if not month or not spend or month[1] != f"{now:%Y-%m}" or now - updated > _FRESH:
            continue
        spent, limit = (float(text.replace(",", "")) for text in spend.groups())
        if limit <= 0:
            continue
        pct = 100 * spent / limit
        said = f"${spent:,.0f} of {'today' if _DAILY in body else 'this month'}'s ${limit:,.0f} CI budget is used"
        if pct >= stop_pct:
            return Budget("stop", said)
        if pct >= warn_pct and pct / max(month_gone(now), 0.01) > 100:
            return Budget("warn", said)
        return Budget()
    return Budget()


def ready_since(row: Mapping[str, object]) -> datetime | None:
    """When its last real check finished."""
    ends = []
    for item in row.get("statusCheckRollup") or []:
        if not isinstance(item, Mapping) or str(item.get("name") or "").upper().startswith("RIVET"):
            continue
        try:
            ends.append(datetime.fromisoformat(str(item.get("completedAt")).replace("Z", "+00:00")))
        except ValueError:
            continue
    return max(ends, default=None)


def waits(
    ready: Mapping[int, Mapping[str, object]], urgent: Iterable[int], budget: Budget, *,
    now: datetime, batch_min: int, max_wait: timedelta,
) -> dict[int, str]:
    """The ready pull requests that do not start a landing now, each with the reason."""
    urgent = set(urgent)
    rest = [number for number in ready if number not in urgent]
    if budget.state == "stop":
        why = f"{budget.text}, so only urgent pull requests land"
    elif budget.state != "warn" or urgent or len(rest) >= batch_min:
        return {}
    else:
        since = [when for when in (ready_since(ready[n]) for n in rest) if when]
        if len(since) < len(rest) or (since and now - min(since) >= max_wait):
            return {}
        by = min(since) + max_wait if since else now
        why = (
            f"{budget.text}, so it lands with others: {len(rest)} of {batch_min} ready, "
            f"or by {by.astimezone(UTC):%H:%M} UTC on its own"
        )
    return {number: f"{why}; label it urgent to land it now" for number in rest}
