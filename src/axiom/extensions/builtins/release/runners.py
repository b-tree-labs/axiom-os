# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""How a repository's own machines are doing (#3034): working or down, what waits, what they cost.

Everything is read from GitHub, so it works for any self-hosted runner and needs no second
sign-in. Money is an estimate from job times and list prices, never a bill, and says so.

The landing action decides by the same rule whether an urgent fix may leave these machines. It
ships without this package: ``actions/rivet-land/scripts/rivet_own_machines.py``. A test holds
the two together.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from typing import Any

from .repo_align import Gh, Unread, gh

HOSTED_USD = 0.006  # GitHub's ubuntu-24.04, per started minute
#: Spot machine with disk and address, per minute. A person's own computer costs nothing here.
OWN_USD = {"gcp-4": 0.0012, "gcp-8": 0.0021, "gcp-16": 0.004}
DOWN_MINUTES = 20
MAX_RUNS = 120
SWITCH, ALLOWED = "CI_RUNNER", "CI_HOSTED_REFS"
_LABELS = re.compile(r"""fromJSON\(\s*'(\[[^']*"self-hosted"[^']*\])'""")
_FILES = """query($owner:String!,$name:String!){repository(owner:$owner,name:$name){
 object(expression:"HEAD:.github/workflows"){... on Tree{entries{name object{... on Blob{text}}}}}}}"""
_RUNS = "{total: .total_count, runs: [.workflow_runs[] | {id, name, url: .html_url, status, conclusion, created_at}]}"
_JOBS = "[.jobs[] | {name, url: .html_url, status, conclusion, labels, created_at, started_at, completed_at, runner: .runner_name, steps: [.steps[]? | .conclusion]}]"


def _when(text: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def _minutes(start: datetime | None, end: datetime | None) -> float:
    return max((end - start).total_seconds() / 60, 0.0) if start and end else 0.0


def files(entries: list[Mapping[str, Any]]) -> dict[str, set[str]]:
    """Workflow file -> the labels of our own machines that it asks for."""
    found: dict[str, set[str]] = {}
    for entry in entries:
        text = str((entry.get("object") or {}).get("text") or "")
        labels = {str(x).lower() for raw in _LABELS.findall(text) for x in json.loads(raw)}
        if re.search(r"^\s*runs-on:\s*\[?[^\n]*self-hosted", text, re.M):
            labels.add("self-hosted")
        if labels:
            found[str(entry["name"])] = labels
    return found


def judge(
    jobs: list[Mapping[str, Any]], *, now: datetime, down_minutes: float = DOWN_MINUTES
) -> dict[str, Any]:
    """The report from the jobs that asked for one of our own machines. Pure."""
    limit = timedelta(minutes=down_minutes)
    running = [j for j in jobs if j["status"] == "in_progress"]
    waiting = [j for j in jobs if j["status"] == "queued"]
    done = [j for j in jobs if j["status"] == "completed" and j.get("runner")]
    oldest = max((_minutes(_when(j["created_at"]), now) for j in waiting), default=0.0)
    lately = [j for j in done if (at := _when(j["started_at"])) and now - at < limit]
    state = (
        "down"
        if oldest >= down_minutes and not running and not lately
        else ("working" if running or done else "waiting" if waiting else "quiet")
    )
    waits = [_minutes(_when(j["created_at"]), _when(j["started_at"])) for j in [*done, *running]]
    failed = [j for j in done if j.get("conclusion") in {"failure", "timed_out"}]
    # A job that failed though no step did lost its machine.
    lost = [j for j in failed if not {"failure", "timed_out"} & set(j.get("steps") or [])]
    own = hosted = spent = 0.0
    for job in done:
        took = _minutes(_when(job["started_at"]), _when(job["completed_at"]))
        size = next((s for s in OWN_USD if s in job["labels"]), None)
        cloud = size or ("gcp-8" if any("gcp" in x for x in job["labels"]) else None)
        own += took
        hosted += max(math.ceil(took), 1) * HOSTED_USD
        spent += (math.ceil(took) + 1) * OWN_USD[cloud] if cloud else 0.0
    return {
        "state": state,
        "running": len(running),
        "waiting": len(waiting),
        "longest_wait_minutes": round(oldest),
        "finished": len(done),
        "failed": len(failed),
        "lost_machine": [{"job": j["name"], "url": j["url"]} for j in lost],
        "start_minutes": {
            "median": round(statistics.median(waits), 1),
            "longest": round(max(waits), 1),
        }
        if waits
        else None,
        "minutes": round(own),
        "estimated_usd": round(spent, 2),
        "same_on_github_usd": round(hosted, 2),
        "estimated_saving_usd": round(hosted - spent, 2),
    }


def _variable(repo: str, name: str, run: Gh) -> str | None:
    """Its value, "" when it does not exist, None when it may not be read."""
    try:
        return run(
            ["api", f"repos/{repo}/actions/variables/{name}", "--jq", ".value"], None
        ).strip()
    except Unread as exc:
        return "" if "404" in str(exc) else None


def _text(repo: str, out: Mapping[str, Any]) -> str:
    wait = out.get("longest_wait_minutes", 0)
    said = {
        "working": "WORKING",
        "quiet": "QUIET: no job asked for them",
        "waiting": "STARTING: jobs wait for their first machine",
        "down": f"DOWN: a job has waited {wait} minutes and none has started",
        "off": "OFF: jobs go to GitHub's machines",
        "none": "NONE: no workflow here can use its own machines",
    }[out["state"]]
    lines = [f"{repo}, own machines: {said}."]
    if "finished" not in out:
        return lines[0]
    lines.append(
        f"- Now: {out['running']} running, {out['waiting']} waiting"
        + (f" (longest {out['longest_wait_minutes']} min)" if out["waiting"] else "")
        + "."
    )
    tail = (
        f", {len(out['lost_machine'])} of them because the machine went away"
        if out["lost_machine"]
        else ""
    )
    lines.append(
        f"- Last {out['hours']} h: {out['finished']} jobs finished, {out['failed']} failed{tail}."
    )
    if out["start_minutes"]:
        lines.append(
            f"- A job waits {out['start_minutes']['median']} min for its machine (median), {out['start_minutes']['longest']} at most."
        )
    if out["finished"]:
        lines.append(
            f"- Cost about ${out['estimated_usd']:.2f}; the same on GitHub's machines about ${out['same_on_github_usd']:.2f} (estimates)."
        )
    if out["allowed_on_github"]:
        lines.append(
            f"- Urgent fixes on GitHub's machines now: {', '.join(out['allowed_on_github'])}."
        )
    if out["partial"]:
        lines.append(
            f"- More than {MAX_RUNS} runs: only the newest were read, so the totals are too low."
        )
    lines.extend(
        f"- Lost its machine: {row['job']} {row['url']}" for row in out["lost_machine"][:3]
    )
    if out["state"] == "down":
        lines.append(
            "- Ordinary work waits. RIVET moves urgent fixes to GitHub's machines until one of these works again."
        )
    return "\n".join(lines)


def runners(
    repo: str, *, hours: int = 24, run: Gh = gh, now: datetime | None = None
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    owner, _, name = repo.partition("/")
    raw = json.loads(
        run(
            [
                "api",
                "graphql",
                "-f",
                f"query={_FILES}",
                "-f",
                f"owner={owner}",
                "-f",
                f"name={name}",
            ],
            None,
        )
    )
    found = (raw.get("data") or {}).get("repository")
    if not found:
        raise Unread(f"{repo}: not found, or not readable with this sign-in")
    asks = files((found.get("object") or {}).get("entries") or [])
    switch = _variable(repo, SWITCH, run)
    if not asks:
        out: dict[str, Any] = {"repo": repo, "state": "none"}
        return {**out, "text": _text(repo, out)}
    since = (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def listing(file: str) -> dict[str, Any]:
        return json.loads(
            run(
                [
                    "api",
                    f"repos/{repo}/actions/workflows/{file}/runs?created=>{since}&per_page=100",
                    "--jq",
                    _RUNS,
                ],
                None,
            )
        )

    def jobs_of(item: Mapping[str, Any]) -> list[dict[str, Any]]:
        return json.loads(
            run(
                ["api", f"repos/{repo}/actions/runs/{item['id']}/jobs?per_page=100", "--jq", _JOBS],
                None,
            )
        )

    with ThreadPoolExecutor(8) as pool:
        lists = list(pool.map(listing, sorted(asks)))
        rows = sorted(
            (r for page in lists for r in page["runs"] if r["conclusion"] != "skipped"),
            key=lambda r: r["created_at"],
            reverse=True,
        )
        jobs = [j for found_jobs in pool.map(jobs_of, rows[:MAX_RUNS]) for j in found_jobs]
    mine = [
        j
        for j in jobs
        if "self-hosted" in {str(x).lower() for x in j["labels"]} and j["conclusion"] != "skipped"
    ]
    out = {
        "repo": repo,
        "hours": hours,
        "switch": switch,
        "workflows": sorted(asks),
        **judge(mine, now=now),
        "allowed_on_github": [r for r in (_variable(repo, ALLOWED, run) or "").split("|") if r],
        "partial": len(rows) > MAX_RUNS or any(page["total"] > len(page["runs"]) for page in lists),
    }
    if switch == "" and not mine:
        out["state"] = "off"
    return {**out, "text": _text(repo, out)}
