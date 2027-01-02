#!/usr/bin/env python3
"""The lines of RIVET's run summary, and the clean-up of comments that say nothing to act on.

A pull request's state is in one place, its RIVET check (#2381). A comment is written only when
somebody has to decide something (``rivet_remind``). The status note this module used to keep
said the same thing as the check a little later, so the two disagreed: every pass removes the
ones still there, and the comments that only say an earlier question is settled.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import rivet_charts
import rivet_note
from rivet_hold_check import Comment, parse_time, resolve_hold

MARKER = "<!-- rivet-lander-warn -->"
_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
_BAD_CHECKS = {"FAILURE", "TIMED_OUT", "ACTION_REQUIRED"}


def redact(text: str, secrets: list[str]) -> str:
    redacted = text
    for secret in secrets:
        if secret:
            redacted = redacted.replace(secret, "[redacted]")
    return redacted


def short_date(value: date) -> str:
    return f"{_MONTHS[value.month - 1]} {value.day}"


def extract_json(text: str) -> dict | None:
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        payload = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def outcome_for(payload: dict | None, number: int | None) -> dict | None:
    if not payload or number is None:
        return None
    for item in payload.get("outcomes") or []:
        if isinstance(item, dict) and item.get("number") == number:
            return item
    return None


def _sentence(text: str) -> str:
    text = str(text or "").strip().rstrip(".")
    return f"{text[:1].upper()}{text[1:]}." if text else ""


def note_text(*, outcome: dict | None, facts: rivet_note.Facts, hold: dict | None = None, labels: list[str] | None = None) -> str:
    """This pull request's note, from the lander's outcome and what its checks say now."""
    if (outcome or {}).get("status") == "landed" and facts.state == "open":
        return rivet_note.compose("merged", "Merged by RIVET.", replace(facts, failing=[]))
    if facts.state != "open":
        return rivet_note.finished(replace(facts, failing=[]))
    reason, status = str((outcome or {}).get("reason") or ""), str((outcome or {}).get("status") or "")
    plain = _sentence(rivet_charts.plain_reason(reason).replace("_", " "))

    def say(state: str, headline: str, **more) -> str:
        return rivet_note.compose(state, headline, facts, **more)

    if hold or "do-not-merge" in (labels or []) or "do-not-merge" in reason:
        hold = hold or {}
        by = str(hold.get("review_by_text") or "")
        # The release line is a person's own words, a name or a sentence: quoted, never built on.
        releases = str(hold.get("releases") or "").strip().rstrip(".")
        why = re.sub(r"^(?:kept )?held:?\s+", "", str(hold.get("reason") or "it carries the do-not-merge label"), flags=re.I).rstrip(". ")
        return say("held", f"Held: {why}.",
                   why=f"Review by {by}." if by else "",
                   steps=(f"{releases}, then remove the do-not-merge label." if releases else "Remove the do-not-merge label.",))
    if reason == "conflict":
        return say("failing", "It conflicts with main.", who="the author", steps=("merge main into the branch and resolve the conflict.",))
    if facts.failing:
        many = len(facts.failing)
        return say("failing", f"{many} check{'s are' if many > 1 else ' is'} failing.", who="the author",
                   steps=("fix it and push. RIVET says here if it repairs it first.",))
    if reason == "draft":
        return say("author", "This is a draft.", who="the author", steps=("mark it ready for review when it is done.",))
    if reason.startswith("waiting on ") and " " not in reason.removeprefix("waiting on "):
        who = reason.removeprefix("waiting on ")
        return say("person", f"Waiting for {who}'s review.", who=who, steps=("review it on GitHub.",))
    if reason == "human_route" or reason.startswith("protected"):
        kind = reason.partition(":")[2]
        return say("person", "An owner has to approve this.", who="an owner",
                   why=f"It changes a protected path{f' ({kind})' if kind else ''}.",
                   steps=("comment `Approved: <reason>`. RIVET lands it once its checks pass.",))
    if reason.startswith("changes requested"):
        return say("person", _sentence(reason), who="the author", steps=("address the review and push.",))
    if facts.running:
        return say("checks", "Its checks are still running.")
    if reason in {"checks not green", "checks_unknown", "pending"} or not (facts.passed or outcome):
        return say("checks", "Waiting for its checks.")
    if reason and status == "escalated":
        return say("person", "This needs a person.", why=plain)
    if reason and status in {"waiting", "skipped", "invalidated"}:
        return say("checks", "Not landing yet.", why=plain)
    return say("lands", "Ready: RIVET merges this on its next pass.")


def fleet_lines(payload: dict | None) -> tuple[str, list[str], str]:
    outcomes = (payload or {}).get("outcomes") or []
    landed = [
        item for item in outcomes if isinstance(item, dict) and item.get("status") == "landed"
    ]
    if landed:
        numbers = ", ".join(f"#{item.get('number')}" for item in landed)
        lead = f"Landed: {numbers}."
    else:
        lead = "No pull request was landed on this run."
    # Every non-draft pull request gets its own line: those are the ones a person
    # can act on. Drafts fold into one line. A fixed row cap once let drafts push
    # a green, held pull request off the list.
    bullets = []
    drafts: list[str] = []
    for item in outcomes:
        if not isinstance(item, dict) or item.get("status") == "landed":
            continue
        why = str(item.get("reason") or item.get("status") or "held").replace("_", " ")
        if why == "draft":
            drafts.append(f"#{item.get('number')}")
            continue
        bullets.append(f"- #{item.get('number')}: {why}.")
    if drafts:
        bullets.append(f"- Drafts ({len(drafts)}): {', '.join(drafts)}.")
    return (
        lead,
        bullets,
        "Next step: open one pull request to see its checks and its hold.",
    )


def visible_body(*, output: str, number: int | None, context: dict) -> str:
    """The run summary: one pull request's note, or a line for each on a pass over all of them."""
    payload = extract_json(output)
    if number is None:
        lead, bullets, nxt = fleet_lines(payload)
        return "\n".join(["## RIVET", "", lead, "", *bullets, *([""] if bullets else []), nxt, ""])
    return note_text(outcome=outcome_for(payload, number), facts=context["facts"], hold=context["hold"], labels=context["labels"])


def _latest_rollup(rollup: object) -> list[dict]:
    """Each check's newest run. A run that a newer one replaced is not the result."""
    return rivet_charts._latest_rows(rollup)


def _facts(repo: str, number: int, row: dict) -> rivet_note.Facts:
    """What is true of a pull request now, from ``gh pr view``'s shape."""
    rollup = row.get("statusCheckRollup")
    failing = [
        rivet_note.Check(str(c.get("name") or c.get("context") or "check"), str(c.get("detailsUrl") or c.get("targetUrl") or ""))
        for c in _latest_rollup(rollup)
        if str(c.get("conclusion") or c.get("state") or "").upper() in _BAD_CHECKS
    ]
    passed, _, running = rivet_charts.check_counts(rollup)
    merged = str(row.get("mergedAt") or "")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    return rivet_note.Facts(
        repo=repo, number=number, now=datetime.now(UTC), state=str(row.get("state") or "OPEN").lower(),
        run_url=f"https://github.com/{repo}/actions/runs/{run_id}" if run_id else "",
        failing=failing, passed=passed, running=running,
        merged_at=parse_time(merged) if merged else None,
        merged_by=str((row.get("mergedBy") or {}).get("login") or ""),
        merge_sha=str((row.get("mergeCommit") or {}).get("oid") or ""),
    )


def _hold_from_comments(labels: list[str], comments: object) -> dict | None:
    if "do-not-merge" not in labels:
        return None
    parsed_comments: list[Comment] = []
    if isinstance(comments, list):
        for item in comments:
            if not isinstance(item, dict):
                continue
            created = str(item.get("createdAt") or item.get("created_at") or "")
            if not created:
                continue
            parsed_comments.append(Comment(str(item.get("body") or ""), parse_time(created)))
    parsed, _err = resolve_hold(tuple(parsed_comments))
    if not parsed:
        return {
            "reason": "no Hold: comment yet",
            "releases": "someone who adds a Hold: comment",
            "review_by_text": "",
        }
    reason, releases, review_by, _at = parsed
    return {
        "reason": reason,
        "releases": releases,
        "review_by_text": short_date(review_by),
    }


def context_of(repo: str, number: int, row: dict) -> dict:
    labels = [str(i["name"]) for i in row.get("labels") or [] if isinstance(i, dict) and i.get("name")]
    return {"labels": labels, "facts": _facts(repo, number, row), "hold": _hold_from_comments(labels, row.get("comments"))}


def load_pr_context(repo: str, number: int) -> dict:
    fields = "state,labels,comments,statusCheckRollup,mergedAt,mergedBy,mergeCommit"
    result = _gh(["pr", "view", str(number), "--repo", repo, "--json", fields])
    try:
        row = json.loads(result.stdout or "{}") if result.returncode == 0 else {}
    except json.JSONDecodeError:
        row = {}
    return context_of(repo, number, row)


def _gh(args: list[str]) -> subprocess.CompletedProcess[str]:
    # Fixed gh argv. The token comes from GH_TOKEN, not from these arguments.
    return subprocess.run(  # noqa: S603
        ["gh", *args],
        check=False,
        capture_output=True,
        text=True,
    )


#: The comments of every open pull request and the last few finished ones: one read.
_NOTES = """
query($owner: String!, $name: String!) {
  repository(owner: $owner, name: $name) {
    open: pullRequests(states: OPEN, first: 50, orderBy: {field: UPDATED_AT, direction: DESC}) { nodes { ...pr } }
    done: pullRequests(states: [MERGED, CLOSED], first: 15, orderBy: {field: UPDATED_AT, direction: DESC}) { nodes { ...pr } }
  }
}
fragment pr on PullRequest {
  number comments(first: 100) { nodes { databaseId body author { __typename } } }
}
"""
SETTLED = "## Rivet: the earlier hold cleared"


def _says_nothing(comment: dict) -> bool:
    """RIVET's own, and nothing in it is for a person to act on. Nobody else's is ever touched."""
    body = str(comment.get("body") or "")
    ours = (comment.get("author") or {}).get("__typename") == "Bot"
    return ours and (body.startswith(MARKER) or (body.startswith("<!-- rivet-needs-") and SETTLED in body))


def tidy(repo: str) -> int:
    """Remove RIVET's comments that say nothing to act on. A failure is printed and waits for the next pass."""
    owner, _, name = repo.partition("/")
    read = _gh(["api", "graphql", "-f", f"query={_NOTES}", "-f", f"owner={owner}", "-f", f"name={name}"])
    try:
        found = json.loads(read.stdout or "{}")["data"]["repository"]
        nodes = [*found["open"]["nodes"], *found["done"]["nodes"]]
    except (ValueError, KeyError, TypeError):
        print("::warning::RIVET's comments could not be read; the next pass looks again")
        return 0
    gone = 0
    for comment in (c for node in nodes for c in node["comments"]["nodes"] if _says_nothing(c)):
        done = _gh(["api", "-X", "DELETE", f"repos/{repo}/issues/comments/{comment['databaseId']}"])
        gone += done.returncode == 0
    if gone:
        print(f"RIVET removed {gone} comment{'' if gone == 1 else 's'} that asked for nothing")
    return gone


def main() -> int:
    output_path = os.environ.get("LANDER_OUTPUT_FILE", "")
    output = ""
    if output_path and Path(output_path).is_file():
        output = Path(output_path).read_text(encoding="utf-8", errors="replace")
    output = redact(output, [os.environ.get("RELEASE_FIX_WEBHOOK_KEY", ""), os.environ.get("RELEASE_FIX_WEBHOOK_URL", "")])
    repo = (os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    token = bool(os.environ.get("GH_TOKEN"))
    if "--refresh" in sys.argv:
        if repo and token:
            tidy(repo)
        return 0
    raw = (os.environ.get("PR_NUMBER") or "").strip()
    number = int(raw) if raw.isdigit() else None
    context = {"labels": [], "hold": None, "facts": None}
    if number is not None:
        context = load_pr_context(repo, number) if repo and token else context_of(repo, number, {})
    text = visible_body(output=output, number=number, context=context)
    if "--stdout-only" in sys.argv:
        print(text)
        return 0
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
