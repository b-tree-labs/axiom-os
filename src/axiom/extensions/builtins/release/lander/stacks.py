# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Stacked pull requests: a child waits for its parent, then is retargeted (#2352).

A pull request based on another one's branch, once green, was merged into that branch: it
read as landed and its change was not on the default branch. RIVET lands only into the
default branch. A child waits while its parent is open, is retargeted to the parent's base
and brought up to date once the parent landed, and goes to a person when the parent closed
without merging or no pull request lands its base.

``plan`` is the same rule as ``stack_plan`` in the shared action's ``rivet_queue.py``, which
runs without this package; a test keeps the two in step.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace

from axiom.extensions.builtins.release.lander.model import OpenPull

#: How the two reasons start. The decision ledger and the report read these.
WAITS = "stacked on"
WRONG_BASE = "wrong base:"

#: The label that lets a pull request land alone while main is red (#2760).
FIXES_MAIN = "fixes-main"


@dataclass(frozen=True)
class StackPlan:
    action: str  # land, wait, retarget, hold
    reason: str = ""
    new_base: str = ""
    parent: int = 0


def plan(base: str, default: str, parents: Sequence[Mapping[str, object]]) -> StackPlan:
    """What to do with a pull request based on ``base``. ``parents`` are the pull requests
    whose head is that branch, in any order."""
    if base == default:
        return StackPlan("land")
    rows = sorted(parents, key=lambda row: int(row.get("number") or 0), reverse=True)  # type: ignore[call-overload]
    for wanted in ("OPEN", "MERGED"):
        for parent in rows:
            if str(parent.get("state") or "").upper() != wanted:
                continue
            number = int(parent.get("number") or 0)  # type: ignore[call-overload]
            if wanted == "OPEN":
                return StackPlan(
                    "wait",
                    f"{WAITS} #{number} ({base}): RIVET retargets this to {default} once #{number} lands",
                    parent=number,
                )
            new_base = str(parent.get("baseRefName") or default)
            return StackPlan(
                "retarget",
                f"{WAITS} #{number}, which landed: RIVET retargets this to {new_base}",
                new_base=new_base,
                parent=number,
            )
    if rows:
        number = int(rows[0].get("number") or 0)  # type: ignore[call-overload]
        return StackPlan(
            "hold",
            f"{WRONG_BASE} {base} is the branch of #{number}, which closed without merging; "
            f"retarget this to {default} if its changes still belong",
            parent=number,
        )
    return StackPlan(
        "hold", f"{WRONG_BASE} it targets {base} and no pull request lands {base}; retarget it to {default}"
    )


def annotate(repo: str, pulls: list[OpenPull], run: Callable[[list[str]], str]) -> list[OpenPull]:
    """``pulls`` with ``stack_reason`` and ``stack_new_base`` set on those not based on the
    default branch. ``run`` calls ``gh`` without its name.

    Nothing is read when every pull request targets ``main``. A parent that cannot be read
    leaves its child waiting: the wait costs a pass, a wrong landing strands the change.
    """
    if all(pull.base_ref == "main" for pull in pulls):
        return pulls
    try:
        found = json.loads(run(["repo", "view", repo, "--json", "defaultBranchRef"]))
        default = str((found.get("defaultBranchRef") or {}).get("name") or "")
    except Exception:  # noqa: BLE001 - unreadable: judged against the usual name
        default = ""
    default = default or "main"
    plans: dict[str, StackPlan] = {default: StackPlan("land")}
    out = []
    for pull in pulls:
        base = pull.base_ref
        if base not in plans:
            try:
                rows = json.loads(
                    run(["pr", "list", "--repo", repo, "--head", base, "--state", "all", "--limit", "5",
                         "--json", "number,state,baseRefName"])
                )
                plans[base] = plan(base, default, [row for row in rows if isinstance(row, dict)])
            except Exception:  # noqa: BLE001
                plans[base] = StackPlan("wait", f"{WAITS} {base}: RIVET could not read its pull request; it looks again")
        chosen = plans[base]
        out.append(replace(pull, stack_reason=chosen.reason, stack_new_base=chosen.new_base))
    return out


def main_fixers(pulls: Sequence[OpenPull]) -> list[OpenPull]:
    """The pull requests that may land while main is red: labelled, not drafts, oldest first."""
    return sorted(
        (p for p in pulls if not p.draft and FIXES_MAIN in {label.lower() for label in p.labels}),
        key=lambda p: p.number,
    )


__all__ = ["FIXES_MAIN", "WAITS", "WRONG_BASE", "StackPlan", "annotate", "main_fixers", "plan"]
