# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What a repository's CI costs, job by job (#3051), and which tests pass only on a second try (#2393).

A bill says how much. It does not say why: on 2027-01-02, after the tests had moved to our own
machines, the day's total still looked as before, and only a price on every job showed a build
that held a paid machine for 40 minutes to watch something else.

GitHub rounds each job up to a minute, and so does this. It is the list price, before any
included minutes; our own machines are an estimate. A test is listed when its job left the
warning ``Flaky test`` (``scripts/retry_failed_tests.py`` and its like do).
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from .repo_align import Gh, Unread, gh
from .runners import OWN_USD, _minutes, _when

#: GitHub's list price per started minute, by what the label contains. The first match counts.
HOSTED = (("slim", 0.002), ("macos", 0.062), ("windows", 0.010), ("", 0.006))
MAX_RUNS = 600
MAX_NOTES = 120
TOP = 12
#: A job this long on GitHub's machines is worth a look at its steps.
LONG_MINUTES = 15
_WAITS = re.compile(r"\b(wait|watch|poll|refresh)", re.I)
_TESTS = re.compile(r"test|unit|shard|check|ci\b", re.I)
_RUNS = "{total: .total_count, runs: [.workflow_runs[] | {id, name, event, sha: .head_sha, conclusion, created_at}]}"
_JOBS = (
    "[.jobs[] | {id, name, url: .html_url, conclusion, labels, runner: .runner_name, started_at, completed_at, "
    "steps: [.steps[]? | {name, started_at, completed_at}]}]"
)


def price(labels: Iterable[str], minutes: float) -> tuple[str, float]:
    """(whose machine, dollars) of one job."""
    names = [str(x).lower() for x in labels]
    if "self-hosted" in names:
        size = next((s for s in OWN_USD if s in names), None)
        cloud = size or ("gcp-8" if any("gcp" in x for x in names) else None)
        return "own", (math.ceil(minutes) + 1) * OWN_USD[cloud] if cloud else 0.0
    rate = next(usd for part, usd in HOSTED if part in " ".join(names))
    return "github", max(math.ceil(minutes), 1) * rate


def _longest(job: Mapping[str, Any]) -> tuple[str, float]:
    steps = [(str(s["name"]), _minutes(_when(s.get("started_at")), _when(s.get("completed_at")))) for s in job.get("steps") or []]
    return max(steps, key=lambda s: s[1], default=("", 0.0))


def judge(runs: list[Mapping[str, Any]], jobs: Mapping[Any, list[Mapping[str, Any]]], *, hours: float) -> dict[str, Any]:
    """The report from the runs and their jobs. Pure."""
    money: dict[tuple[str, str], float] = defaultdict(float)
    count: Counter[tuple[str, str]] = Counter()
    github = own = 0.0
    waits: dict[tuple[str, str], tuple[str, float]] = {}
    started: Counter[tuple[str, str, str]] = Counter()
    for run in runs:
        real = [j for j in jobs.get(run["id"], []) if j.get("runner") and j.get("completed_at") and j["conclusion"] != "skipped"]
        if real and run["event"] in {"push", "pull_request"}:
            started[(run["name"], run["sha"], run["event"])] += 1
        for job in real:
            took = _minutes(_when(job["started_at"]), _when(job["completed_at"]))
            where, usd = price(job["labels"], took)
            if where == "own":
                own += usd
                continue
            github += usd
            key = (str(run["name"]), str(job["name"]))
            money[key] += usd
            count[key] += 1
            step, long = _longest(job)
            if took >= LONG_MINUTES and long >= took / 2 and _WAITS.search(step) and long > waits.get(key, ("", 0.0))[1]:
                waits[key] = (step, long)
    day = 24 / hours if hours else 0.0
    return {
        "github_usd": round(github, 2),
        "github_usd_per_day": round(github * day, 2),
        "github_usd_per_month": round(github * day * 30),
        "own_usd": round(own, 2),
        "jobs": [
            {"workflow": k[0], "job": k[1], "usd": round(usd, 3), "times": count[k]}
            for k, usd in sorted(money.items(), key=lambda x: -x[1])[:TOP]
        ],
        "only_waiting": [
            {"workflow": k[0], "job": k[1], "step": step, "minutes": round(long)}
            for k, (step, long) in sorted(waits.items(), key=lambda x: -x[1][1])
        ],
        "repeated_runs": sum(n - 1 for n in started.values()),
    }


def flaky(notes: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Test -> how often it failed and then passed alone, from the warnings of the jobs."""
    seen: Counter[str] = Counter()
    for note in notes:
        if note.get("title") == "Flaky test":
            seen[str(note.get("message") or "").split(" failed", 1)[0].strip()] += 1
    return dict(seen.most_common())


def _text(out: Mapping[str, Any]) -> str:
    lines = [
        f"{out['repo']}, the last {out['hours']} h: GitHub ${out['github_usd']:.2f}, about ${out['github_usd_per_day']:.2f} a day "
        f"and ${out['github_usd_per_month']} a month at this pace. Own machines about ${out['own_usd']:.2f}.",
        "List price, before included minutes. Most expensive first:",
    ]
    lines.extend(f"- ${row['usd']:.2f}  {row['times']}x  {row['workflow']} / {row['job']}" for row in out["jobs"])
    lines.extend(
        f"- A paid machine seems only to wait: {row['workflow']} / {row['job']}, step \"{row['step']}\", {row['minutes']} min."
        for row in out["only_waiting"]
    )
    if out["repeated_runs"]:
        lines.append(f"- {out['repeated_runs']} runs repeated a workflow on the same commit.")
    if out["flaky"]:
        lines.append("Failed, then passed alone on the same commit:")
        lines.extend(f"- {times}x {test}" for test, times in list(out["flaky"].items())[:TOP])
    else:
        lines.append("No test needed a second try." if not out["flaky_partial"] else "No test needed a second try in the jobs that were read.")
    if out["partial"]:
        lines.append(f"More runs than could be read (at most {MAX_RUNS}): the totals are too low. Ask for fewer hours.")
    return "\n".join(lines)


def spend(repo: str, *, hours: int = 6, run: Gh = gh, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)

    def read(path: str, jq: str) -> Any:
        return json.loads(run(["api", path, "--jq", jq], None) or "null")

    def window(i: int) -> dict[str, Any]:
        # GitHub lists 100 runs a page; an hour at a time keeps each page complete on a busy day.
        a, b = now - timedelta(hours=i + 1), now - timedelta(hours=i, seconds=1)
        span = f"{a:%Y-%m-%dT%H:%M:%SZ}..{b:%Y-%m-%dT%H:%M:%SZ}"
        pages = [read(f"repos/{repo}/actions/runs?created={span}&per_page=100&page=1", _RUNS)]
        for page in range(2, min(math.ceil(pages[0]["total"] / 100), 5) + 1):
            pages.append(read(f"repos/{repo}/actions/runs?created={span}&per_page=100&page={page}", _RUNS))
        return {"total": pages[0]["total"], "runs": [r for p in pages for r in p["runs"]]}

    with ThreadPoolExecutor(8) as pool:
        lists = list(pool.map(window, range(hours)))
        rows = [r for page in lists for r in page["runs"] if r["conclusion"] != "skipped"]
        chosen = rows[:MAX_RUNS]
        found = pool.map(lambda r: read(f"repos/{repo}/actions/runs/{r['id']}/jobs?filter=all&per_page=100", _JOBS), chosen)
        jobs = {r["id"]: j for r, j in zip(chosen, found, strict=True)}
        tests = [
            j["id"] for js in jobs.values() for j in js
            if j["conclusion"] == "success" and j.get("runner") and _TESTS.search(j["name"])
            and _minutes(_when(j["started_at"]), _when(j["completed_at"])) >= 1
        ]

        def notes(job: Any) -> list[dict[str, Any]]:
            try:
                return read(f"repos/{repo}/check-runs/{job}/annotations?per_page=50", "[.[] | {title, message}]")
            except (Unread, ValueError):
                return []

        warned = [n for found_notes in pool.map(notes, tests[:MAX_NOTES]) for n in found_notes or []]
    out = {
        "repo": repo,
        "hours": hours,
        **judge(chosen, jobs, hours=hours),
        "flaky": flaky(warned),
        "flaky_partial": len(tests) > MAX_NOTES,
        "partial": len(rows) > MAX_RUNS or any(p["total"] > len(p["runs"]) for p in lists),
    }
    return {**out, "text": _text(out)}
