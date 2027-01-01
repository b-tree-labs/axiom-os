# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The issues a red default branch leaves behind: found again, written once, closed when it is green.

Two kinds, each found by a marker in its body. ``auto_revert`` opens one per red spell when it
reverts or asks (label ``auto_revert_labels``); the CI workflow and ``main_watch`` keep one incident
for the branch (label ``incident_labels``), which is where a failure nothing on main caused is
recorded. ``judged`` marks the head an answer was given for, so the hourly watch does not start the
same judgement again.
"""

from __future__ import annotations

import re

from axiom.extensions.builtins.release.ci_health.client import CIClient, CIClientError
from axiom.extensions.builtins.release.ci_health.config import CIHealthConfig
from axiom.extensions.builtins.release.ci_health.main_watch import marker as branch_marker
from axiom.extensions.builtins.release.ci_health.main_watch import open_incidents
from axiom.extensions.builtins.release.ci_health.runs import Run, parse_runs

_SHA = re.compile(r"<!-- loop-auto-revert:sha=([0-9a-zA-Z]+) -->")
_JUDGED = re.compile(r"<!-- loop-auto-revert:judged=([0-9a-zA-Z]+) -->")
_BEGIN, _END = "<!-- rivet-not-ours:begin -->", "<!-- rivet-not-ours:end -->"
_SECTION = re.compile(re.escape(_BEGIN) + r".*?" + re.escape(_END), re.DOTALL)
#: In the title of an issue that waits for a person.
ASKS = "a person decides"


def sha_marker(sha: str) -> str:
    return f"<!-- loop-auto-revert:sha={sha} -->"


def spell_marker(green: str) -> str:
    """One red spell is named by the last green head before it."""
    return f"<!-- loop-auto-revert:green={green} -->"


def judged_marker(head: str) -> str:
    return f"<!-- loop-auto-revert:judged={head} -->"


def _label(config: CIHealthConfig) -> str:
    return config.auto_revert_labels[0] if config.auto_revert_labels else "auto-revert"


def _by_bot(issue: dict) -> bool:
    user = issue.get("user")
    return isinstance(user, dict) and (
        user.get("type") == "Bot" or str(user.get("login") or "").endswith("[bot]")
    )


def find(
    client: CIClient, config: CIHealthConfig, repo: str, *, sha: str, green: str, asking: bool
) -> dict | None:
    """The open auto-revert issue for this commit, or for the same red spell. ``asking``: only one that asks."""
    rows = [
        i
        for i in client.open_issues(repo, _label(config))
        if not asking or ASKS in str(i.get("title") or "")
    ]
    for wanted in (sha_marker(sha), spell_marker(green) if green else ""):
        found = next((i for i in rows if wanted and wanted in str(i.get("body") or "")), None)
        if found is not None:
            return found
    return None


def judged(client: CIClient, config: CIHealthConfig, repo: str, head: str) -> bool:
    """Whether ``head`` already has an answer that only a person or a fix changes."""
    rows = [*client.open_issues(repo, _label(config)), *open_incidents(client, config, repo)]
    return any(judged_marker(head) in str(i.get("body") or "") for i in rows)


def asks(client: CIClient, config: CIHealthConfig, repo: str) -> list[dict]:
    """Open auto-revert issues that wait for a person. One without the judged marker is from before it existed."""
    return [
        i
        for i in client.open_issues(repo, _label(config))
        if ASKS in str(i.get("title") or "") and _JUDGED.search(str(i.get("body") or "")) and _by_bot(i)
    ]


def record_not_ours(
    client: CIClient, config: CIHealthConfig, repo: str, *, head: str, lines: list[str]
) -> dict:
    """Say on the branch's one incident that nothing on main caused this. Written once per head."""
    section = "\n".join(
        [
            _BEGIN,
            judged_marker(head),
            "### Not reverted: nothing that landed caused this",
            "",
            *lines,
            _END,
        ]
    )
    found = next(iter(open_incidents(client, config, repo)), None)
    if found is None:
        made = client.create_issue(
            repo,
            f"🔴 CI incident on `{config.default_branch}` (first: {head[:7]})",
            f"{branch_marker(config.default_branch)}\n\n{section}\n",
            labels=config.incident_labels,
            assignees=config.incident_assignees,
        )
        return {
            "action": "incident_open",
            "number": int(made.get("number") or 0),
            "url": str(made.get("html_url") or ""),
        }
    number, body = int(found.get("number") or 0), str(found.get("body") or "")
    out = {"action": "incident_update", "number": number, "url": str(found.get("html_url") or "")}
    if judged_marker(head) in body:
        return {**out, "action": "incident_known"}
    said = _SECTION.search(body) is not None
    body = (
        _SECTION.sub(lambda _m: section, body, count=1)
        if said
        else f"{body.rstrip()}\n\n{section}\n"
    )
    client.edit_issue(repo, number, body=body)
    if not said:  # an edit notifies nobody, so the first word is also a comment
        client.comment_issue(
            repo, number, "\n".join(["Not reverted: nothing that landed caused this.", "", *lines])
        )
    return out


def _newest(runs: list[Run]) -> Run | None:
    done = [
        r
        for r in runs
        if r.status == "completed"
        and r.event == "push"
        and r.conclusion in ("success", "failure", "timed_out")
    ]
    return max(done, key=lambda r: r.created_at, default=None)


def close_recovered(
    client: CIClient, config: CIHealthConfig, repo: str, *, now, act: bool
) -> list[int]:
    """Close the red-main issues whose branch is green again. Returns their numbers.

    Every required workflow's newest finished run must be green, and the main one must be on a commit
    that contains the one the issue names. An issue a person filed is theirs to close.
    """
    candidates: list[tuple[dict, str]] = []
    for issue in client.open_issues(repo, _label(config)):
        found = _SHA.search(str(issue.get("body") or ""))
        # Without the judged marker the issue is from before reverted work had an issue of its own,
        # so it may be the only record of work that has not landed again. A person closes it.
        if found and _by_bot(issue) and _JUDGED.search(str(issue.get("body") or "")):
            candidates.append((issue, found.group(1)))
    for issue in open_incidents(client, config, repo):
        found = _JUDGED.search(str(issue.get("body") or ""))
        if found and _by_bot(issue):
            candidates.append((issue, found.group(1)))
    if not candidates:
        return []
    green: Run | None = None
    for workflow in dict.fromkeys((config.main_workflow, *config.auto_revert_workflows)):
        try:
            rows = client.workflow_runs(
                repo, workflow, config.default_branch, per_page=config.main_runs_read
            )
        except CIClientError as exc:
            if "HTTP 404" in str(exc):
                continue
            raise
        newest = _newest(parse_runs(rows, repo, now=now))
        if newest is None and workflow != config.main_workflow:
            continue
        if newest is None or newest.conclusion != "success":
            return []
        green = green or newest
    if green is None:
        return []
    closed: list[int] = []
    for issue, sha in candidates:
        if green.head_sha != sha and not client.is_ancestor(repo, sha, green.head_sha):
            continue
        number = int(issue.get("number") or 0)
        if act:
            client.comment_issue(
                repo,
                number,
                f"`{config.default_branch}` is green again at `{green.head_sha[:10]}` ({green.url}). Closing this incident. "
                "Work that was reverted is kept on its own issue.",
            )
            client.close_issue(repo, number)
        closed.append(number)
    return closed


__all__ = [
    "ASKS",
    "asks",
    "close_recovered",
    "find",
    "judged",
    "judged_marker",
    "record_not_ours",
    "sha_marker",
    "spell_marker",
]
