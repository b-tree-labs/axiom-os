#!/usr/bin/env python3
# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0
"""Move `rivet-land-v1` back when the version it points at crashes.

Every repo that runs RIVET follows that tag. When a new version of the action goes live,
scripts/rivet_land_tag_sync.py keeps the one before it as `rivet-land-previous`. For two
days this script reads the lander runs that repos made anyway. It starts no run.

It moves the tag back when the action itself crashed the same way in three failed runs
and that crash is not in the runs from before the change. A failure that is not a crash
does not count (a red check, a hold without its comment), and neither does a GitHub or
network error: the older version would fail the same way.

    rivet_land_rollback.py <mirror owner/repo> <owner/repo,...>

GH_TOKEN reads the runs. RIVET_OTHER_TOKEN, when set, reads the repos of another owner.
MIRROR_TOKEN moves the tag and ISSUE_TOKEN opens the issue in GITHUB_REPOSITORY; without
MIRROR_TOKEN nothing is moved. Exit 1 when the tag was moved back, so the run is red.
"""

from __future__ import annotations

import os
import re
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import rivet_land_tag_sync as tags  # noqa: E402

WATCH = timedelta(hours=48)
CRASHES = 3
LOGS_PER_REPO = 5
WORKFLOW = "rivet-lander.yml"

_STAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ")
_COLOR = re.compile(r"\x1b\[[\d;]*m")
_OURS = re.compile(r'File "[^"]*(?:rivet-land|/axiom/)[^"]*", line \d+')
_FILE = re.compile(r'^\s*File "')
_ERROR = re.compile(r"^((?:\w+\.)*\w*(?:Error|Exception|Expired|Interrupt))(?::\s*(.*))?$")
_NOT_OURS = re.compile(
    r"HTTP (?:429|5\d\d)|rate limit|timed out|timeout|connection|temporary failure|bad gateway"
    r"|service unavailable|name resolution|remote end closed",
    re.IGNORECASE,
)


def crashes(log: str) -> set[str]:
    """Each crash inside the action, as its error line with the numbers taken out."""
    found: set[str] = set()
    ours = False
    for raw in log.splitlines():
        line = _COLOR.sub("", _STAMP.sub("", raw))
        if _FILE.match(line):
            ours = ours or bool(_OURS.search(line))
            continue
        error = _ERROR.match(line)
        if error:
            if ours and not _NOT_OURS.search(line):
                found.add(re.sub(r"\d+", "N", line)[:200])
            ours = False
    return found


class _Bare(urllib.request.HTTPRedirectHandler):
    """The log store refuses a request that still carries GitHub's token, and must not see it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return urllib.request.Request(newurl)


def _job_log(url: str, token: str) -> str:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.build_opener(_Bare).open(req, timeout=30) as answer:
            return answer.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code not in (404, 410):
            raise
        print(f"no log is kept for {url.rsplit('/repos/', 1)[-1]}")
        return ""


class Reader:
    """The lander runs of one owner's repos, read only."""

    def __init__(self, token: str) -> None:
        self.token = token

    def runs(self, repo: str, created: str, limit: int) -> list[dict]:
        url = (f"https://api.github.com/repos/{repo}/actions/workflows/{WORKFLOW}/runs"
               f"?status=completed&created={created}&per_page={limit}")
        return tags._call(url, self.token)["workflow_runs"]

    def log(self, repo: str, run_id: int) -> str:
        jobs = tags._call(f"https://api.github.com/repos/{repo}/actions/runs/{run_id}/jobs", self.token)
        text = []
        for job in jobs["jobs"]:
            if job["conclusion"] in ("skipped", None):
                continue
            text.append(_job_log(f"https://api.github.com/repos/{repo}/actions/jobs/{job['id']}/logs", self.token))
        return "\n".join(text)


def judge(
    repos: Iterable[str], since: datetime, until: datetime, reader: Callable[[str], Reader]
) -> dict[str, list[str]]:
    """New crashes since the change: the error line, and the runs that show it."""
    seen: dict[str, list[str]] = {}
    for repo in repos:
        read = reader(repo)
        try:
            after = read.runs(repo, f"{since:%Y-%m-%dT%H:%M:%SZ}..{until:%Y-%m-%dT%H:%M:%SZ}", 100)
            failed = [run for run in after if run["conclusion"] == "failure"][:LOGS_PER_REPO]
            if not failed:
                continue
            found = {run["html_url"]: crashes(read.log(repo, run["id"])) for run in failed}
            if not any(found.values()):
                continue
            week = since - timedelta(days=7)
            before = read.runs(repo, f"{week:%Y-%m-%dT%H:%M:%SZ}..{since:%Y-%m-%dT%H:%M:%SZ}", 30)
            # Its last failures, and one good run for an error the log shows and survives.
            old = [run for run in before if run["conclusion"] == "failure"][:LOGS_PER_REPO]
            old += [run for run in before if run["conclusion"] == "success"][:1]
            known = set().union(*(crashes(read.log(repo, run["id"])) for run in old))
        except OSError as exc:
            print(f"::warning::{repo} could not be read: {exc}")
            continue
        for url, errors in found.items():
            for error in errors - known:
                seen.setdefault(error, []).append(url)
    return seen


def move_back(repo: str, bad: str, good: str, token: str) -> None:
    api = f"https://api.github.com/repos/{repo}/git"
    # The tag first: that is what repairs every repo.
    tags.put_ref(api, tags.TAG, good, token)
    tags.put_ref(api, tags.REJECTED, bad, token)


def issue(bad: str, good: str, error: str, runs: list[str]) -> dict:
    listed = "\n".join(f"- {url}" for url in runs)
    return {
        "title": f"RIVET moved itself back: version {bad[:9]} of its action crashes",
        "body": (
            f"`{tags.TAG}` is back at {good[:9]}, the version before. Repos use it from their next run.\n\n"
            f"The crash, in {len(runs)} runs since the change and in none before it:\n\n```\n{error}\n```\n\n{listed}\n\n"
            "Next: fix `actions/rivet-land` on main. The next mirror moves the tag again once the action "
            "has changed; it does not return to the version that crashed.\n"
        ),
    }


def main(argv: list[str]) -> int:
    mirror, repos = argv[1], [name.strip() for name in argv[2].split(",") if name.strip()]
    read_token, move_token = os.environ["GH_TOKEN"], os.environ.get("MIRROR_TOKEN", "")
    other = os.environ.get("RIVET_OTHER_TOKEN", "")
    own = os.environ.get("GITHUB_REPOSITORY", "").partition("/")[0]
    now = datetime.now(UTC)
    api = f"https://api.github.com/repos/{mirror}/git"
    kept = tags.previous(api, move_token or read_token)
    if not kept or now - kept[1] > WATCH:
        print("no new version of the action in the last two days: nothing to watch")
        return 0
    good, since = kept
    bad = tags.ref_sha(api, tags.TAG, move_token or read_token) or ""
    if bad == good:
        print(f"{tags.TAG} is already back at {good[:9]}")
        return 0

    def reader(repo: str) -> Reader:
        return Reader(other if other and repo.partition("/")[0] != own else read_token)

    seen = judge(repos, since, now, reader)
    for error, runs in seen.items():
        print(f"{len(runs)} runs crashed since {since:%Y-%m-%d %H:%M}Z: {error}")
    worst = max(seen, key=lambda error: len(seen[error]), default="")
    if len(seen.get(worst, [])) < CRASHES:
        print(f"{tags.TAG} stays at {bad[:9]}")
        return 0
    if not move_token:
        print(f"::warning::{tags.TAG} should go back to {good[:9]}, but there is no MIRROR_TOKEN")
        return 1
    move_back(mirror, bad, good, move_token)
    print(f"::error::{tags.TAG} moved back {bad[:9]} -> {good[:9]}: {worst}")
    home, issue_token = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("ISSUE_TOKEN", "")
    if home and issue_token:
        made = tags._call(f"https://api.github.com/repos/{home}/issues", issue_token, "POST",
                          issue(bad, good, worst, seen[worst]))
        print(f"opened {made['html_url']}")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
