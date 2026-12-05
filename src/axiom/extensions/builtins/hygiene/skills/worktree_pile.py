# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""KEEL's daily workspace sweep for piling worktrees (rules W1-W9).

Finds every repo under a workspace root, assesses each linked worktree by what git can
prove (``worktree_disposition``), optionally adds a local-model advisory line, and tells
a person through HERALD when something needs them: work that exists nowhere else, pushed
work with no pull request, work to review, or a repo over its worktree budget.

It only reports. Removing a worktree stays a person's decision (propose, approve).
"""

from __future__ import annotations

import hashlib
import os
import time
from collections import Counter
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.hygiene import worktree_disposition as wd
from axiom.extensions.builtins.hygiene.storage_alerts import Alert, send_alerts
from axiom.extensions.builtins.hygiene.worktrees import discover_repos
from axiom.infra.skills import SkillContext, SkillResult

#: Actions that need a person. ``remove`` is reported but never paged.
NEEDS_PERSON = (wd.PRESERVE, wd.OPEN_PR, wd.REVIEW)


def _recipients(raw: Any) -> tuple[str, ...]:
    if isinstance(raw, str):
        return tuple(p.strip() for p in raw.split(",") if p.strip())
    if isinstance(raw, (list, tuple)):
        return tuple(str(r) for r in raw)
    return ()


def _gh_pr_state(repo: Path):
    """Branch -> PR state via ``gh`` (None when unknown), cached for this repo."""
    from axiom.extensions.builtins.hygiene.worktrees import _pr_state_for_branch

    cache: dict[str, str | None] = {}

    def lookup(branch: str) -> str | None:
        if branch not in cache:
            cache[branch] = _pr_state_for_branch(repo, branch)
        return cache[branch]

    return lookup


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    root = Path(params.get("root") or os.environ.get("AXIOM_WORKSPACE_ROOT") or Path.cwd())
    now = params.get("_now") or time.time()
    pr_state = params.get("_pr_state")
    judge = params.get("judge", True)
    budget = int(params.get("budget") or wd.BUDGET_PER_REPO)

    counts: Counter[str] = Counter()
    repos: list[dict[str, Any]] = []
    flagged: list[str] = []
    over: list[str] = []
    try:
        found = discover_repos(root)
    except Exception as exc:  # a sweep never raises
        return SkillResult(ok=False, errors=[f"could not scan {root}: {exc}"])

    for repo in found:
        lookup = pr_state
        if lookup is None:
            lookup = _gh_pr_state(repo)
        heads = params.get("_pr_head")
        if heads is None and pr_state is None:
            heads = wd.pr_head_lookup(repo)
        try:
            ds = wd.assess_repo(
                repo,
                pr_state=lookup,
                pr_head=heads,
                pr_closed_reason=(
                    params.get("_pr_closed_reason")
                    or (wd.pr_closed_reason_lookup(repo) if pr_state is None else None)
                ),
                in_use=params.get("_in_use"),
                now=now,
            )
            if judge:
                ds = wd.judge_worktrees(ds, repo)
        except Exception as exc:
            repos.append({"repo": repo.name, "error": str(exc), "worktrees": 0})
            continue
        counts.update(d.action for d in ds)
        if len(ds) > budget:
            over.append(f"{repo.name}: {len(ds)} worktrees (budget {budget})")
        flagged += [f"{repo.name}/{d.line()}" for d in ds if d.action in NEEDS_PERSON]
        repos.append({"repo": repo.name, "worktrees": len(ds), "lines": [d.line() for d in ds]})

    need = sum(counts[a] for a in NEEDS_PERSON)
    summary = (
        f"KEEL worktree sweep: {need} need a person "
        f"({counts[wd.PRESERVE]} unpreserved, {counts[wd.OPEN_PR]} pushed without a PR, "
        f"{counts[wd.REVIEW]} to review), {counts[wd.REMOVE]} removable, "
        f"{len(over)} repos over budget."
    )
    keys: list[str] = []
    recipients = _recipients(params.get("recipients"))
    if (flagged or over) and recipients:
        state = hashlib.sha256("\n".join(sorted(flagged + over)).encode()).hexdigest()[:16]
        key = f"keel.worktree_pile.{state}"
        keys.append(key)
        send_alerts(
            [
                Alert(
                    kind="worktree_pile",
                    severity="normal",
                    summary=summary,
                    action_taken="Assessed every linked worktree by git evidence; changed nothing.",
                    decision=(
                        "Push or bundle the unpreserved work, open or close the unlabelled "
                        "branches, then remove the landed worktrees."
                    ),
                    dedup_key=key,
                    detail="\n".join([*flagged, *over]),
                )
            ],
            recipients,
            already_sent=set(params.get("_already_sent") or ()),
            sender=params.get("_sender"),
        )
    return SkillResult(
        ok=True,
        value={"counts": dict(counts), "repos": repos, "over_budget": over, "alert_keys": keys},
        actions_taken=[summary],
    )
