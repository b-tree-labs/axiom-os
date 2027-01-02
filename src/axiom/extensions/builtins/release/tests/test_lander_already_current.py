# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A branch that is already up to date is not a decision for a person.

On 2026-12-26 three pull requests of one repository waited on their owner
with "There are no new commits on the base branch (HTTP 422)". RIVET had tried to refresh a
stale red result, GitHub answered that the branch already had everything on main, and the
answer was raised as a blocker. A refresh cannot help such a branch. Its failed jobs are run
again, once per head, which also costs less than a whole new run.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.release.ci_health.budget import landing_policy
from axiom.extensions.builtins.release.ci_health.config import CIHealthConfig
from axiom.extensions.builtins.release.fixes import MechanicalFixProvider
from axiom.extensions.builtins.release.lander.actor import AlreadyCurrent, GitEffects, run_actor
from axiom.extensions.builtins.release.lander.config import LanderRefused, parse_config
from axiom.extensions.builtins.release.lander.model import FailingCheck, OpenPull
from axiom.infra.orchestrator.approval import ApprovalGate
from axiom.infra.orchestrator.approval_store import InMemoryActionStore

NOW = datetime.now(UTC)
REFUSAL = "gh: There are no new commits on the base branch. (HTTP 422)"


def _pull(number: int = 4, conclusion: str = "CANCELLED", **kw) -> OpenPull:
    done = (NOW - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = OpenPull(
        number=number, title="change", head_sha=f"sha{number}", head_ref=f"topic/{number}",
        files=("src/a.py",), checks="failing", failure_log="", mergeable=True,
        failing_checks=(FailingCheck("Unit Tests", conclusion=conclusion, completed_at=done),),
    )
    return replace(base, **kw)


class _Effects:
    def __init__(self, reran: int = 1) -> None:
        self.reran, self.asked = reran, []

    def main_green_at(self, base: str):
        return NOW - timedelta(hours=1)

    def head(self, number: int) -> str:
        return f"sha{number}"

    def update_branch(self, number: int, sha: str) -> str:
        raise AlreadyCurrent(REFUSAL)

    def rerun_failed_once(self, sha: str) -> int:
        self.asked.append(sha)
        return self.reran

    def add_label(self, *a):
        pass

    remove_label = add_label


def _run(tmp_path: Path, effects, pulls=None, *, auto=("merge", "update_branch", "rerun"), budget=None):
    config = replace(parse_config('mode = "warn"\n'), approvers=("@ada:local",), auto_allowed=auto)
    return run_actor(
        pulls or [_pull()], repo="o/r", config=config, state_dir=tmp_path, effects=effects,
        gate=ApprovalGate(InMemoryActionStore()), provider=MechanicalFixProvider(), budget=budget,
    ).outcomes


@pytest.mark.parametrize("conclusion", ["CANCELLED", "FAILURE"])
def test_ac1_failed_jobs_run_again_and_nobody_is_asked(tmp_path: Path, conclusion: str):
    effects = _Effects()
    [out] = _run(tmp_path, effects, [_pull(conclusion=conclusion)])
    assert out.status == "reran"
    assert effects.asked == ["sha4"]
    assert "422" not in out.reason and "up to date" in out.reason


def test_ac2_a_second_failure_on_the_same_head_asks_the_fixer(tmp_path: Path):
    [out] = _run(tmp_path, _Effects(reran=0), [_pull(conclusion="FAILURE")])
    assert "422" not in out.reason
    assert "run again" not in out.reason
    assert "diagnose" in out.steps


def test_ac3_without_rerun_allowed_nothing_starts(tmp_path: Path):
    effects = _Effects()
    [out] = _run(tmp_path, effects, auto=("merge", "update_branch"))
    assert effects.asked == [] and out.status == "waiting" and "rerun" in out.reason


def test_ac4_a_tight_budget_starts_nothing(tmp_path: Path):
    effects = _Effects()
    [out] = _run(tmp_path, effects, budget=landing_policy("warn", CIHealthConfig()))
    assert effects.asked == [] and out.status == "waiting"


def test_ac5_reruns_share_the_cap_of_three_per_pass(tmp_path: Path):
    effects = _Effects()
    out = _run(tmp_path, effects, [_pull(n) for n in range(10, 15)])
    assert len(effects.asked) == 3
    assert [o.status for o in out].count("waiting") == 2


def test_ac6_a_green_branch_said_to_be_behind_but_current_waits_for_the_next_look(tmp_path: Path):
    effects = _Effects()
    [out] = _run(tmp_path, effects, [_pull(checks="passing", failing_checks=(), merge_state="BEHIND")])
    assert out.status == "waiting" and effects.asked == []


def _git(answers):
    calls: list[list[str]] = []

    def run(command, **kw):
        calls.append(command)
        text = " ".join(command)
        for key, value in answers.items():
            if key in text:
                if isinstance(value, Exception):
                    raise value
                return value
        return ""

    effects = GitEffects(repo="o/r", token_env="X")
    effects._run = run  # type: ignore[method-assign]
    return effects, calls


def test_ac7_only_that_refusal_reads_as_already_current():
    effects, _ = _git({"update-branch": LanderRefused(REFUSAL)})
    with pytest.raises(AlreadyCurrent):
        effects.update_branch(4, "sha4")
    effects, _ = _git({"update-branch": LanderRefused("gh: merge conflict (HTTP 422)")})
    with pytest.raises(LanderRefused) as caught:
        effects.update_branch(4, "sha4")
    assert not isinstance(caught.value, AlreadyCurrent)


def test_ac8_each_workflows_newest_failed_run_is_run_again_only_on_its_first_attempt():
    runs = [
        {"id": 1, "workflow_id": 7, "event": "pull_request", "status": "completed", "conclusion": "failure", "run_attempt": 1, "created_at": "2026-12-26T01:00:00Z"},
        {"id": 2, "workflow_id": 7, "event": "pull_request", "status": "completed", "conclusion": "cancelled", "run_attempt": 1, "created_at": "2026-12-26T02:00:00Z"},
        {"id": 3, "workflow_id": 8, "event": "pull_request", "status": "completed", "conclusion": "failure", "run_attempt": 2, "created_at": "2026-12-26T02:00:00Z"},
        {"id": 4, "workflow_id": 9, "event": "pull_request", "status": "completed", "conclusion": "success", "run_attempt": 1, "created_at": "2026-12-26T02:00:00Z"},
        {"id": 5, "workflow_id": 10, "event": "schedule", "status": "completed", "conclusion": "failure", "run_attempt": 1, "created_at": "2026-12-26T02:00:00Z"},
    ]
    effects, calls = _git({"actions/runs?head_sha=": json.dumps({"workflow_runs": runs})})
    assert effects.rerun_failed_once("a" * 40) == 1
    assert [c for c in calls if "POST" in c] == [
        ["gh", "api", "-X", "POST", "repos/o/r/actions/runs/2/rerun-failed-jobs"]
    ]
