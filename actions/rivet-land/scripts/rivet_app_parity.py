#!/usr/bin/env python3
"""Check that RIVET's GitHub Apps keep the same permissions and events.

An organization that runs RIVET under its own GitHub App has to repeat every
permission change in each App's settings, and GitHub has no API to do it.
This check makes a forgotten change visible instead of silent: it reads each
App's public record, compares them with each other and with what the lander
needs, and opens one issue while they differ (closing it when they match).

Usage: ``rivet_app_parity.py <slug>[,<slug>...]`` or ``RIVET_APP_SLUGS``.
``--repo owner/name`` opens and closes the issue there; without it the
check only prints and exits 1 on drift.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass

# What the rivet-land action uses: it merges and updates branches, re-runs
# workflows, posts check runs, reads check runs and commit statuses, and
# comments on pull requests and issues.
REQUIRED: dict[str, str] = {
    "actions": "write",
    "checks": "write",
    "contents": "write",
    "issues": "write",
    "metadata": "read",
    "pull_requests": "write",
    "statuses": "read",
    "workflows": "write",
}

_LEVEL = {"none": 0, "read": 1, "write": 2, "admin": 3}
ISSUE_TITLE = "RIVET's GitHub Apps differ"
ISSUE_LABEL = "rivet"


@dataclass(frozen=True)
class App:
    slug: str
    permissions: dict[str, str]
    events: tuple[str, ...]


def parse_slugs(raw: str) -> list[str]:
    out: list[str] = []
    for part in raw.split(","):
        slug = part.strip()
        if slug and slug not in out:
            out.append(slug)
    return out


def compare(apps: list[App]) -> list[str]:
    """Every difference between the Apps, and every need an App doesn't meet."""
    findings: list[str] = []
    names = sorted({k for a in apps for k in a.permissions})
    if len(apps) > 1:
        for perm in names:
            values = [a.permissions.get(perm, "none") for a in apps]
            if len(set(values)) > 1:
                findings.append(
                    f"{perm}: "
                    + ", ".join(f"{a.slug}={v}" for a, v in zip(apps, values, strict=True))
                )
        event_sets = [tuple(sorted(a.events)) for a in apps]
        if len(set(event_sets)) > 1:
            findings.append(
                "events: "
                + ", ".join(
                    f"{a.slug}={','.join(e) or '(none)'}"
                    for a, e in zip(apps, event_sets, strict=True)
                )
            )
    for app in apps:
        for perm, need in REQUIRED.items():
            have = app.permissions.get(perm, "none")
            if _LEVEL.get(have, 0) < _LEVEL[need]:
                findings.append(f"{app.slug} lacks {perm}: {need}, which the lander needs")
    return findings


def issue_action(open_issue: int | None, findings: list[str]) -> str | None:
    if findings:
        return "update" if open_issue else "open"
    return "close" if open_issue else None


def report_markdown(apps: list[App], findings: list[str]) -> str:
    listed = ", ".join(f"`{a.slug}`" for a in apps)
    if not findings:
        return f"RIVET's GitHub Apps ({listed}) match each other and what the lander needs."
    lines = [
        f"RIVET's GitHub Apps ({listed}) differ, or lack what the lander needs:",
        "",
        *(f"- {f}" for f in findings),
        "",
        "Fix it in each App's settings: the owning organization → Settings → Developer settings → "
        "GitHub Apps → the App → Permissions & events. After a permission change, each "
        "organization that installed the App must accept it (Settings → GitHub Apps → Configure). "
        "This issue closes itself on the first daily check that finds them matching.",
    ]
    return "\n".join(lines)


def _gh(args: list[str]) -> str:
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True).stdout


def unreadable_finding(slug: str) -> str:
    return (
        f"cannot read {slug}'s record: GitHub hides an App that only its own organization may "
        'install. In its settings, set "Where can this GitHub App be installed?" to "Any '
        "account\" (that grants nothing on the owner's repositories), or remove it from "
        "RIVET_APP_SLUGS"
    )


def gather(slugs: list[str], fetch: Callable[[str], App]) -> tuple[list[App], list[str]]:
    """Read every App; an App that can't be read is a finding, and the rest are compared."""
    apps: list[App] = []
    unreadable: list[str] = []
    for slug in slugs:
        try:
            apps.append(fetch(slug))
        except (LookupError, subprocess.CalledProcessError, ValueError):
            unreadable.append(unreadable_finding(slug))
    return apps, unreadable + compare(apps)


def fetch_app(slug: str) -> App:
    try:
        raw = _gh(["api", f"/apps/{slug}"])
    except subprocess.CalledProcessError as exc:
        raise LookupError(f"{slug}: {(exc.stderr or '').strip()[:200]}") from exc
    data = json.loads(raw)
    return App(
        slug=slug,
        permissions=dict(data.get("permissions") or {}),
        events=tuple(data.get("events") or ()),
    )


def _open_issue(repo: str) -> int | None:
    rows = json.loads(
        _gh(
            [
                "issue",
                "list",
                "-R",
                repo,
                "--state",
                "open",
                "--search",
                f'"{ISSUE_TITLE}" in:title',
                "--json",
                "number,title",
            ]
        )
    )
    for row in rows:
        if row.get("title") == ISSUE_TITLE:
            return int(row["number"])
    return None


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("slugs", nargs="?", default=os.environ.get("RIVET_APP_SLUGS", ""))
    ap.add_argument("--repo", default="")
    ns = ap.parse_args(argv)
    slugs = parse_slugs(ns.slugs)
    if not slugs:
        print("No RIVET App slugs given (argument or RIVET_APP_SLUGS); nothing to check.")
        return 0
    apps, findings = gather(slugs, fetch_app)
    body = report_markdown(apps, findings)
    print(body)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(body + "\n")
    if ns.repo:
        number = _open_issue(ns.repo)
        action = issue_action(number, findings)
        if action == "open":
            _gh(["issue", "create", "-R", ns.repo, "--title", ISSUE_TITLE, "--body", body])
        elif action == "update":
            _gh(["issue", "edit", str(number), "-R", ns.repo, "--body", body])
        elif action == "close":
            _gh(["issue", "close", str(number), "-R", ns.repo, "--comment", body])
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
