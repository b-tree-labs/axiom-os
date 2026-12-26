# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""RIVET says exactly what a pull request waits on, and who can move it.

A fleet audit (2026-12-15) found ready pull requests that RIVET held or left with
the wrong reason:

- Checks still running were diagnosed as a failing test. With no log to read, the
  repair plan matched nothing, and the pull request was raised to a person as
  "unknown", with "rerun failed checks" recommended when nothing had failed.
- A head with a merge conflict starts no pull-request workflow, so it looked like
  "CI never ran" and went to the close-and-reopen start, which cannot help it. Its
  conflict was never diagnosed, so the fixer never saw it.
- Workflow runs waiting for approval (``action_required``) also looked like
  "CI never ran". A close and reopen only queues more runs for approval.
- A failing check with no known repair was raised as "unknown" instead of naming it.
- A review request Dependabot makes on its own pull request held a patch bump that
  touches only lockfiles, which the owner decided RIVET lands (R9).
- A pull request held for its owner's review was said to "touch paths" with that name.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.release.fixes import Diagnosis, Fix, MechanicalFixProvider
from axiom.extensions.builtins.release.lander import ci_start, owner_hold
from axiom.extensions.builtins.release.lander.actor import run_actor
from axiom.extensions.builtins.release.lander.adapters import GitHubForge
from axiom.extensions.builtins.release.lander.config import LanderConfig, parse_config
from axiom.extensions.builtins.release.lander.model import FailingCheck, OpenPull, PullCommit
from axiom.extensions.builtins.release.lander.verdict import explain
from axiom.infra.orchestrator.approval import ApprovalGate
from axiom.infra.orchestrator.approval_store import InMemoryActionStore

REPO = "owner/name"
HEAD = "c" * 40
NOW = datetime(2026, 1, 10, 12, 0, tzinfo=UTC)
REQUIRED = ("test",)
GRACE = 1800.0


@pytest.fixture(autouse=True)
def _no_ambient_database(monkeypatch):
    monkeypatch.delenv("AXIOM_DB_URL", raising=False)


class Effects:
    def __init__(self) -> None:
        self.started: list[tuple[int, str]] = []
        self.landed: list[int] = []

    def head(self, number: int) -> str:
        del number
        return HEAD

    def apply(self, number: int, fix: Fix, head_sha: str) -> str:
        raise AssertionError("nothing is applied in these tests")

    def rerun(self, number: int, sha: str) -> str:
        """The re-read of a head's checks just before a landing."""
        del number, sha
        return "passing"

    def land(self, number: int, sha: str, method: str) -> None:
        del sha, method
        self.landed.append(number)

    def close(self, number: int, sha: str) -> None:
        raise AssertionError("nothing is closed in these tests")

    def add_label(self, number: int, label: str) -> None:
        del number, label

    def remove_label(self, number: int, label: str) -> None:
        del number, label

    def start_ci(self, number: int, sha: str, *, token_env: str = "") -> None:
        del token_env
        self.started.append((number, sha))


class Watching:
    """A provider that records every diagnosis it is asked for."""

    name = "watching"

    def __init__(self) -> None:
        self.inner = MechanicalFixProvider()
        self.diagnosed: list[int] = []

    def diagnose(self, pull: OpenPull) -> Diagnosis:
        self.diagnosed.append(pull.number)
        return self.inner.diagnose(pull)

    def draft(self, diagnosis: Diagnosis, pull: OpenPull) -> Fix:
        return self.inner.draft(diagnosis, pull)


def _config(*allowed: str) -> LanderConfig:
    return replace(
        LanderConfig(), approvers=("@ada:local",), auto_allowed=tuple(allowed or ("merge",))
    )


def _pull(**kwargs) -> OpenPull:
    base: dict = dict(
        number=7,
        title="change",
        head_sha=HEAD,
        head_ref="topic/one",
        files=("src/a.py",),
        checks="pending",
        mergeable=True,
    )
    base.update(kwargs)
    return OpenPull(**base)


def _act(tmp_path: Path, pulls, *, config=None, provider=None, effects=None):
    effects = effects or Effects()
    provider = provider or Watching()
    result = run_actor(
        pulls,
        repo=REPO,
        config=config or _config("merge", "ci_start"),
        state_dir=tmp_path,
        effects=effects,
        gate=ApprovalGate(InMemoryActionStore()),
        provider=provider,
        environ={},
    )
    return result, effects, provider


# --- checks still running wait; they are not a failure ----------------------


def test_running_checks_wait_with_their_names_and_are_not_diagnosed(tmp_path: Path):
    result, effects, provider = _act(tmp_path, [_pull(pending_checks=("test", "lint"))])
    outcome = result.outcomes[0]
    assert outcome.status == "skipped"
    assert outcome.steps == ("checks-running",)
    assert "test" in outcome.reason and "lint" in outcome.reason
    assert "unknown" not in outcome.reason
    assert provider.diagnosed == [], "a running check is not diagnosed or handed to a fixer"
    assert effects.landed == [] and effects.started == []


def test_running_checks_never_escalate_as_unknown_with_the_real_provider(tmp_path: Path):
    result, _, _ = _act(tmp_path, [_pull()], provider=MechanicalFixProvider())
    outcome = result.outcomes[0]
    assert outcome.status != "escalated"
    assert outcome.reason != "unknown"


def test_a_conflicted_pull_request_with_running_checks_still_gets_its_conflict(tmp_path: Path):
    result, _, provider = _act(tmp_path, [_pull(mergeable=False)])
    assert provider.diagnosed == [7]
    assert "merge_conflict" in result.outcomes[0].reason


# --- a conflict is not "CI never ran" ---------------------------------------


def test_a_conflicted_head_no_run_reported_on_goes_to_its_conflict_not_a_reopen(tmp_path: Path):
    stuck = _pull(mergeable=False, ci_never_ran=True, missing_checks=REQUIRED)
    result, effects, provider = _act(tmp_path, [stuck])
    assert effects.started == [], "a close and reopen starts nothing on a conflicted head"
    assert provider.diagnosed == [7]
    assert "merge_conflict" in result.outcomes[0].reason


def test_a_conflicted_head_with_only_draft_time_runs_goes_to_its_conflict(tmp_path: Path):
    stuck = _pull(
        mergeable=False,
        checks="not_run",
        tests_not_run=REQUIRED,
        tests_not_run_cause="draft_run_only",
    )
    result, _, provider = _act(tmp_path, [stuck])
    assert provider.diagnosed == [7]
    assert "merge_conflict" in result.outcomes[0].reason


# --- runs waiting for approval are named --------------------------------------


def _runner(*, runs, rollup=()):
    def run(args: list[str]) -> str:
        if args[:2] == ["pr", "list"]:
            return json.dumps(
                [
                    {
                        "number": 7,
                        "title": "change",
                        "headRefName": "topic/one",
                        "headRefOid": HEAD,
                        "baseRefName": "main",
                        "isDraft": False,
                        "mergeable": "MERGEABLE",
                        "createdAt": (NOW - timedelta(days=2)).isoformat(),
                        "updatedAt": NOW.isoformat(),
                    }
                ]
            )
        if args[:2] == ["pr", "view"]:
            return json.dumps({"files": [{"path": "src/a.py"}], "statusCheckRollup": list(rollup)})
        if args[0] == "api" and args[1] == "graphql":
            return json.dumps(
                {"data": {"repository": {"pullRequest": {"timelineItems": {"nodes": []}}}}}
            )
        path = args[-1]
        if path.endswith("/protection"):
            raise RuntimeError("404")
        if "/rules/branches/" in path:
            return json.dumps(
                [
                    {
                        "type": "required_status_checks",
                        "parameters": {
                            "required_status_checks": [{"context": name} for name in REQUIRED]
                        },
                    }
                ]
            )
        if "/actions/runs?" in path:
            return json.dumps({"workflow_runs": runs})
        if "/commits/" in path:
            return json.dumps(
                {"commit": {"committer": {"date": (NOW - timedelta(days=2)).isoformat()}}}
            )
        raise AssertionError(f"unexpected call {args}")

    return run


def _listed(**kwargs) -> OpenPull:
    return GitHubForge(_runner(**kwargs), ci_grace_s=GRACE, now=lambda: NOW).list_open(REPO)[0]


def test_the_forge_counts_runs_waiting_for_approval():
    waiting = [
        {"name": "ci", "status": "completed", "conclusion": "action_required"},
        {"name": "snapshots", "status": "completed", "conclusion": "action_required"},
    ]
    pull = _listed(runs=waiting)
    assert pull.ci_never_ran is True
    assert pull.runs_awaiting_approval == ("ci", "snapshots")


def test_the_forge_names_the_checks_still_running():
    rollup = [{"name": "test", "status": "IN_PROGRESS", "conclusion": ""}]
    pull = _listed(runs=[{"name": "ci", "status": "in_progress"}], rollup=rollup)
    assert pull.checks == "pending"
    assert pull.pending_checks == ("test",)


def test_runs_waiting_for_approval_go_to_a_person_who_approves_them_not_a_reopen(tmp_path: Path):
    stuck = _pull(ci_never_ran=True, missing_checks=REQUIRED, runs_awaiting_approval=("ci",))
    plan = ci_start.plan(
        stuck, _config("merge", "ci_start"), state_dir=tmp_path, repo=REPO, environ={}
    )
    assert plan.next == ci_start.PERSON
    assert "approv" in plan.why and "ci" in plan.why
    result, effects, _ = _act(tmp_path, [stuck])
    assert effects.started == []
    assert "approv" in result.outcomes[0].reason


def test_approval_is_named_even_where_starting_ci_is_not_allowed(tmp_path: Path):
    stuck = _pull(ci_never_ran=True, missing_checks=REQUIRED, runs_awaiting_approval=("ci",))
    plan = ci_start.plan(stuck, _config("merge"), state_dir=tmp_path, repo=REPO, environ={})
    assert "approv" in plan.why
    assert "auto_allowed" not in plan.why


# --- a failing check with no known repair is named ------------------------------


def test_a_failing_check_with_no_known_repair_is_named_not_unknown():
    pull = _pull(
        checks="failing",
        failing_checks=(FailingCheck("test", "https://forge.example/run/1/job/2"),),
        failure_log="AssertionError: expected 3, got 4",
    )
    provider = MechanicalFixProvider()
    fix = provider.draft(provider.diagnose(pull), pull)
    assert fix.needs_human
    assert fix.reason != "unknown"
    assert "test" in fix.reason


# --- Dependabot's own review request does not hold an R9 pull request -----------

_PATCH = (
    "build(deps): bump the npm group with 1 update\n\n---\nupdated-dependencies:\n"
    "- dependency-name: vite\n  dependency-version: 8.4.2\n  dependency-type: indirect\n"
    "  update-type: version-update:semver-patch\n...\n"
)


def _dependabot(**kwargs) -> OpenPull:
    base: dict = dict(
        number=9,
        title="build(deps): bump vite",
        head_sha=HEAD,
        head_ref="dependabot/npm_and_yarn/web/vite-8.4.2",
        author="app/dependabot",
        files=("web/package-lock.json",),
        checks="passing",
        mergeable=True,
        commits=(PullCommit(_PATCH, ("dependabot[bot]",)),),
        pending_human_reviewers=("owner",),
    )
    base.update(kwargs)
    return OpenPull(**base)


def _hold_config(on: bool = True):
    text = (
        'mode = "warn"\nlanguage = "python"\n[raci]\napprovers = ["@ada:local"]\nauto_allowed = ["merge"]\n'
        '[hold]\nowner_review_request = true\nowners = ["owner"]\n'
        f"[dependabot]\nland_patch_lockfile = {'true' if on else 'false'}\n"
    )
    return parse_config(text)


def test_dependabots_own_review_request_does_not_hold_a_pull_request_r9_admits():
    assert owner_hold.hold_for(_dependabot(), _hold_config(), repo=REPO) is None


def test_the_review_request_still_holds_what_r9_does_not_admit():
    manifest = _dependabot(files=("pyproject.toml",))
    assert owner_hold.hold_for(manifest, _hold_config(), repo=REPO) is not None
    assert owner_hold.hold_for(_dependabot(), _hold_config(on=False), repo=REPO) is not None
    labelled = _dependabot(labels=("hold: owner review",))
    assert owner_hold.hold_for(labelled, _hold_config(), repo=REPO) is not None


def test_an_r9_pull_request_with_dependabots_own_review_request_lands_end_to_end(tmp_path: Path):
    result, effects, _ = _act(tmp_path, [_dependabot()], config=_hold_config())
    assert effects.landed == [9], result.outcomes[0]


def test_a_changes_requested_review_still_stops_an_r9_pull_request(tmp_path: Path):
    asked = _dependabot(changes_requested_by=("owner",))
    _, effects, _ = _act(tmp_path, [asked], config=_hold_config())
    assert effects.landed == []


# --- the held note says why it is held ------------------------------------------


def test_an_owner_review_hold_is_not_described_as_a_path():
    sentence = explain(owner_hold.HELD_FOR_OWNER_REVIEW)
    assert "paths" not in sentence
    assert "owner" in sentence


# --- ci lint names the two workflow gaps that made green pull requests wait ----------
#
# A required check whose workflow does not run on ``ready_for_review`` never gets a run
# that counts after a draft is marked ready, so RIVET waited for its close-and-reopen
# (about an hour). A lander workflow with no ``workflow_run`` trigger wakes only on a pull
# request event, while CI is still running, and on its schedule (every three hours).

from axiom.extensions.builtins.release.ci_health.lint import lint_dir, lint_workflow  # noqa: E402

_SEMGREP = """
name: Semgrep
on:
  pull_request:
    branches: [main]
concurrency:
  group: s-${{ github.ref }}
  cancel-in-progress: true
jobs:
  semgrep:
    name: Semgrep
    runs-on: ubuntu-latest
    steps: [{run: echo}]
"""

_UNIT = """
name: CI
on:
  pull_request:
    types: [opened, synchronize, reopened]
concurrency:
  group: c-${{ github.ref }}
  cancel-in-progress: true
jobs:
  unit:
    name: Unit Tests (${{ matrix.python }})
    runs-on: ubuntu-latest
    strategy: {matrix: {python: ["3.13"]}}
    steps: [{run: echo}]
"""

_LANDER = """
name: rivet-lander
on:
  pull_request:
    types: [opened, synchronize, reopened, ready_for_review]
  schedule:
    - cron: "17 */3 * * *"
concurrency:
  group: r-${{ github.ref }}
  cancel-in-progress: true
jobs:
  land:
    runs-on: ubuntu-latest
    steps:
      - uses: example-org/platform/actions/rivet-land@rivet-land-v1
"""


def _rules(findings) -> list[str]:
    return [finding.rule for finding in findings]


def test_a_required_checks_workflow_that_ignores_ready_for_review_is_named():
    findings = lint_workflow("semgrep.yml", _SEMGREP, required=("Semgrep",))
    assert "ready-trigger" in _rules(findings)
    line = next(f for f in findings if f.rule == "ready-trigger").line()
    assert "Semgrep" in line and "ready_for_review" in line


def test_a_matrix_job_matches_its_required_check_name():
    assert "ready-trigger" in _rules(
        lint_workflow("ci.yml", _UNIT, required=("Unit Tests (3.13)",))
    )


def test_ready_trigger_is_quiet_when_the_type_is_listed_or_the_check_is_not_required():
    listed = _SEMGREP.replace(
        "branches: [main]",
        "branches: [main]\n    types: [opened, synchronize, reopened, ready_for_review]",
    )
    assert "ready-trigger" not in _rules(
        lint_workflow("semgrep.yml", listed, required=("Semgrep",))
    )
    assert "ready-trigger" not in _rules(lint_workflow("semgrep.yml", _SEMGREP, required=("Lint",)))
    assert "ready-trigger" not in _rules(lint_workflow("semgrep.yml", _SEMGREP))


def test_a_lander_nothing_wakes_when_ci_finishes_is_named():
    findings = lint_workflow("rivet-lander.yml", _LANDER)
    assert "lander-wake" in _rules(findings)
    woken = _LANDER.replace(
        "  schedule:", "  workflow_run:\n    workflows: [ci]\n    types: [completed]\n  schedule:"
    )
    assert "lander-wake" not in _rules(lint_workflow("rivet-lander.yml", woken))


def test_lint_dir_passes_the_required_checks_through(tmp_path: Path):
    (tmp_path / "semgrep.yml").write_text(_SEMGREP, encoding="utf-8")
    assert "ready-trigger" in _rules(lint_dir(tmp_path, required=("Semgrep",)))


def test_the_land_run_reads_the_required_checks_for_its_lint(tmp_path: Path):
    from axiom.extensions.builtins.release.lander.skill import _ci_lint_warnings

    (tmp_path / "semgrep.yml").write_text(_SEMGREP, encoding="utf-8")

    class Client:
        def get(self, path: str):
            if path.endswith("/protection"):
                raise RuntimeError("404")
            return [
                {
                    "type": "required_status_checks",
                    "parameters": {"required_status_checks": [{"context": "Semgrep"}]},
                }
            ]

    rows = _ci_lint_warnings({"workflows": str(tmp_path), "_client": Client()}, repo=REPO)
    assert "ready-trigger" in [row["rule"] for row in rows]


def test_the_report_does_not_list_an_r9_pull_request_as_waiting_on_its_owner(tmp_path: Path):
    from axiom.extensions.builtins.release.lander.report import build_report
    from axiom.extensions.builtins.release.selectors import Selection

    class All:
        def select(self, paths, base, head):
            del paths, base, head
            return Selection(True, (), "all")

    report = build_report(
        [_dependabot()],
        repo=REPO,
        config=_hold_config(),
        state_dir=tmp_path,
        tier_map=None,
        selector=All(),
    )
    assert 9 not in [item.number for item in report.needs_human]
