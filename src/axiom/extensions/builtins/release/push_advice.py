# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Before a push: push now, or wait, and why (#2402).

``AGENTS.md`` reaches an assistant that reads it. This reaches any harness with the MCP server
configured, and answers with what is true now: one GitHub query for the branch's pull request,
its checks, the batch under test, the default branch and the CI budget.

It advises. Nothing here stops a push: the pre-push hook and CI's own rules do that. When GitHub
cannot be read it says so and gives the rules, never a guess.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from .repo_align import RULES, Gh, Unread, gh

PUSH, WAIT, UNKNOWN = "push", "wait", "unknown"
_URGENT = frozenset({"urgent", "hotfix", "release", "fixes-main"})
_BAD = frozenset({"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED"})
_RECORD = re.compile(r"^Rivet-Batch: (\{.*\})$", re.M)

QUERY = """query($owner:String!,$name:String!,$branch:String!){repository(owner:$owner,name:$name){
 defaultBranchRef{name target{... on Commit{statusCheckRollup{contexts(first:100){nodes{... on CheckRun{name status conclusion startedAt}}}}}}}
 pullRequests(headRefName:$branch,first:1,orderBy:{field:CREATED_AT,direction:DESC}){nodes{number url state isDraft mergeable
  labels(first:30){nodes{name}}
  commits(last:1){nodes{commit{committedDate statusCheckRollup{contexts(first:100){nodes{... on CheckRun{name status conclusion startedAt}}}}}}}}}
 issues(labels:["ci-budget"],states:OPEN,first:5){nodes{author{login} updatedAt body}}
 queue:refs(refPrefix:"refs/heads/rivet-queue/",first:20){nodes{target{... on Commit{message}}}}
 lander:object(expression:"HEAD:.github/workflows/rivet-lander.yml"){oid}
 push_check:object(expression:"HEAD:scripts/ci/push_check.py"){oid}
 pre_commit:object(expression:"HEAD:.pre-commit-config.yaml"){oid}}}"""

# ---- the budget. The landing action reads the same issue with its own copy (it ships without
# this package): actions/rivet-land/scripts/rivet_budget.py. A test holds the two together.

_MONTH = re.compile(r"<!-- ci-budget month=(\d{4}-\d{2})\b")
DAILY = " daily="
_SPEND = re.compile(r"\*\*\$([\d,]+(?:\.\d+)?)\*\* of a \*\*\$([\d,]+(?:\.\d+)?)\*\* budget")


def budget(issues: list[Mapping[str, Any]], *, now: datetime) -> tuple[str, str]:
    """(``ok`` | ``warn`` | ``stop``, what to say) from the repository's open budget issue."""
    import calendar

    for item in sorted(issues, key=lambda i: DAILY not in str(i.get("body") or "")):
        login = str((item.get("author") or {}).get("login") or "").removesuffix("[bot]")
        body = str(item.get("body") or "")
        month, spend = _MONTH.search(body), _SPEND.search(body)
        updated = _when(item.get("updatedAt"))
        if login != "github-actions" or not month or not spend or updated is None:
            continue
        if month[1] != f"{now:%Y-%m}" or now - updated > timedelta(hours=36):
            continue
        spent, limit = (float(text.replace(",", "")) for text in spend.groups())
        if limit <= 0:
            continue
        days = calendar.monthrange(now.year, now.month)[1]
        gone = (now.day - 1 + (now.hour + now.minute / 60) / 24) / days
        pct = 100 * spent / limit
        said = f"${spent:,.0f} of {'today' if DAILY in body else 'this month'}'s ${limit:,.0f} CI budget is used"
        if pct >= 97:
            return "stop", said
        return ("warn", said) if pct >= 80 and pct / max(gone, 0.01) > 100 else ("ok", "")
    return "ok", ""


def _when(text: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def _checks(commit: Mapping[str, Any] | None) -> dict[str, str]:
    """Each real check's newest state: ``running``, ``failed``, ``passed`` or ``skipped``."""
    rollup = (commit or {}).get("statusCheckRollup") or {}
    rows = [r for r in (rollup.get("contexts") or {}).get("nodes") or [] if r and r.get("name")]
    out: dict[str, str] = {}
    for row in sorted(rows, key=lambda r: str(r.get("startedAt") or "")):
        if str(row["name"]).upper().startswith("RIVET"):
            continue
        end = str(row.get("conclusion") or "").upper()
        if str(row.get("status") or "").upper() != "COMPLETED":
            out[row["name"]] = "running"
        else:
            out[row["name"]] = "failed" if end in _BAD else "passed" if end == "SUCCESS" else "skipped"
    return out


def _named(checks: Mapping[str, str], state: str) -> list[str]:
    return sorted(name for name, found in checks.items() if found == state)


def _some(names: list[str]) -> str:
    return ", ".join(names[:4]) + (f" and {len(names) - 4} more" if len(names) > 4 else "")


def _batched(queue: Mapping[str, Any] | None, number: int) -> list[int]:
    for ref in (queue or {}).get("nodes") or []:
        text = _RECORD.search(str((ref.get("target") or {}).get("message") or ""))
        try:
            members = [int(m[0]) for m in json.loads(text[1])["members"]] if text else []
        except (KeyError, TypeError, ValueError, IndexError):
            continue
        if number in members:
            return members
    return []


def advise(repo: Mapping[str, Any], branch: str, *, now: datetime) -> dict[str, Any]:
    """The advice from one answer of :data:`QUERY`. Pure."""
    main = repo.get("defaultBranchRef") or {}
    trunk = str(main.get("name") or "main")
    why: list[str] = []
    then: list[str] = []
    advice = PUSH
    pulls = (repo.get("pullRequests") or {}).get("nodes") or []
    pull = pulls[0] if pulls else None
    lands = bool(repo.get("lander"))
    if branch == trunk:
        advice = WAIT
        why.append(f"{trunk} is the default branch: work on a branch and open a pull request")
        pull = None
    elif pull is None:
        why.append("there is no pull request for this branch yet")
        then.append("Finish the change, push once, and open the pull request as a draft.")
    elif pull["state"] == "MERGED":
        advice = WAIT
        why.append(f"#{pull['number']} already landed, so a push here reaches nobody")
        then.append(f"Start a new branch from {trunk}.")
    elif pull["state"] == "CLOSED":
        advice = WAIT
        why.append(f"#{pull['number']} was closed without landing")
        then.append("Ask why before you reopen it.")
    else:
        advice = _open(repo, pull, main, trunk, lands, now, why, then)
    labels = {str(x["name"]).lower() for x in ((pull or {}).get("labels") or {}).get("nodes") or []}
    state, said = budget((repo.get("issues") or {}).get("nodes") or [], now=now)
    if state != "ok":
        why.append(said)
        if state == "stop" and advice == PUSH and not labels & _URGENT:
            advice = WAIT
            then.insert(0, "Keep the work local until the budget is raised or the month ends, unless a person says it is urgent.")
        elif advice == PUSH:
            then.append("Make this one push count: every push spends from what is left.")
    if advice == PUSH:
        if repo.get("push_check"):
            then.insert(0, "Run `python3 scripts/ci/push_check.py` first.")
        elif repo.get("pre_commit"):
            then.insert(0, f"Run `pre-commit run --from-ref origin/{trunk} --to-ref HEAD` first.")
        else:
            then.insert(0, "Run the tests AGENTS.md names first.")
    return {
        "advice": advice, "why": why, "next": then, "rules": list(RULES if lands else RULES[:4]),
        "pull_request": {"number": pull["number"], "url": pull["url"], "draft": bool(pull["isDraft"]),
                         "state": str(pull["state"]).lower()} if pull else None,
        "budget": state,
    }


def _open(repo, pull, main, trunk: str, lands: bool, now: datetime, why: list[str], then: list[str]) -> str:
    """An open pull request: say why, and what to do next."""
    number = pull["number"]
    commit = ((pull.get("commits") or {}).get("nodes") or [{}])[-1].get("commit") or {}
    checks = _checks(commit)
    failed, running = _named(checks, "failed"), _named(checks, "running")
    members = _batched(repo.get("queue"), number)
    if members:
        others = ", ".join(f"#{n}" for n in members)
        why.append(f"RIVET is testing {others} together now; a push throws that result away for all of them")
        then.append("Wait for the batch. Push only if this change must not land as it is.")
        return WAIT
    if failed:
        same = sorted(set(failed) & set(_named(_checks(main.get("target")), "failed")))
        if same and len(same) == len(failed):
            why.append(f"{_some(same)} also fails on {trunk}, so it is probably not this change")
            then.append(f"Wait for {trunk} to be fixed, or fix it there.")
            return WAIT
        why.append(f"failed on the last push: {_some(failed)}")
        then.append("Read why they failed, fix all of them, and push once.")
        if running:
            then.append(f"{len(running)} checks are still running and may fail too: let them end first.")
        return PUSH
    if running:
        pushed = _when(commit.get("committedDate"))
        ago = f", from a commit {int((now - pushed).total_seconds() // 60)} minutes old" if pushed else ""
        why.append(f"{len(running)} checks are still running on the last push{ago}")
        then.append("Let them finish, then push everything they and you found at once.")
        return WAIT
    if pull.get("mergeable") == "CONFLICTING":
        why.append(f"it conflicts with {trunk}")
        then.append(f"Merge {trunk} into the branch, fix the conflict, and push once.")
        return PUSH
    if pull["isDraft"]:
        why.append(f"#{number} is a draft with nothing running")
        then.append("Mark it ready once, when it is finished.")
        return PUSH
    if "passed" in checks.values():
        why.append(f"#{number} is ready and its checks pass; a push starts them again")
        then.append("RIVET lands it. Push only if the change is not finished." if lands else "Push only if the change is not finished.")
        return WAIT
    why.append(f"#{number} is ready and no check has reported yet")
    then.append("Wait for its checks to start.")
    return WAIT


def push_advice(repo: str, branch: str, *, run: Gh = gh, now: datetime | None = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    owner, _, name = repo.partition("/")
    try:
        raw = json.loads(run(["api", "graphql", "-f", f"query={QUERY}", "-f", f"owner={owner}",
                              "-f", f"name={name}", "-f", f"branch={branch}"], None))
        found = (raw.get("data") or {}).get("repository")
        if not found:
            raise Unread(f"{repo}: not found, or not readable with this sign-in")
        out = advise(found, branch, now=now)
    except (Unread, OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        out = {"advice": UNKNOWN, "why": [f"GitHub could not be read: {exc}"], "next": ["Follow the rules below."],
               "rules": list(RULES), "pull_request": None, "budget": "unknown"}
    out["text"] = "\n".join([
        f"{out['advice'].upper()}: {'; '.join(out['why']).rstrip('.')}.", *(f"- {step}" for step in out["next"])])
    return out
