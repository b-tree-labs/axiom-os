"""Cancelled checks are not failures, and a key-limit log is an org quota hold.

A concurrency group cancels a superseded workflow run. Counting that cancel as
a failed check blocked pull requests whose real CI had passed. An OpenRouter
``403 Key limit exceeded`` is an org billing problem: rerunning the pull
request spends minutes and cannot succeed until the key limit is raised.
"""

from __future__ import annotations

from axiom.extensions.builtins.release.lander.adapters import (
    checks_from_rollup,
    failing_checks_from_rollup,
)
from axiom.extensions.builtins.release.lander.checks import (
    FAILURE,
    SUCCESS,
    check_verdict,
    ci_never_ran,
    split_failing,
)
from axiom.extensions.builtins.release.lander.model import FailingCheck, OpenPull
from axiom.extensions.builtins.release.fixes import MechanicalFixProvider
from axiom.extensions.builtins.release.pr_check_watcher import CheckRow, classify_failure


def _run(name: str, conclusion: str, at: str, workflow: str = "CI") -> dict:
    return {
        "name": name,
        "workflowName": workflow,
        "status": "COMPLETED",
        "conclusion": conclusion,
        "completedAt": at,
    }


REQUIRED = ("Lint", "Unit Tests")

PASSED_WITH_CONCURRENCY_CANCELS = [
    _run("Lint", "SUCCESS", "2026-12-25T14:00:00Z"),
    _run("Unit Tests", "SUCCESS", "2026-12-25T14:10:00Z"),
    _run("rivet", "CANCELLED", "2026-12-25T13:31:55Z", workflow="rivet"),
    _run("rivet", "SUCCESS", "2026-12-25T13:33:25Z", workflow="rivet"),
    _run("PR batching check", "CANCELLED", "2026-12-25T13:36:56Z", workflow="PR batching"),
    _run("PR batching check", "SKIPPED", "2026-12-25T13:36:57Z", workflow="PR batching"),
    _run(
        "Re-check the author's queued PRs",
        "CANCELLED",
        "2026-12-25T14:11:44Z",
        workflow="PR batching",
    ),
    _run(
        "Re-check the author's queued PRs",
        "SKIPPED",
        "2026-12-25T14:11:46Z",
        workflow="PR batching",
    ),
]


def test_superseded_cancelled_runs_do_not_fail_required_ci():
    assert checks_from_rollup(PASSED_WITH_CONCURRENCY_CANCELS) == "passing"
    assert failing_checks_from_rollup(PASSED_WITH_CONCURRENCY_CANCELS) == ()
    verdict = check_verdict(PASSED_WITH_CONCURRENCY_CANCELS, REQUIRED)
    assert verdict.state == SUCCESS
    assert verdict.failing == ()
    split = split_failing(PASSED_WITH_CONCURRENCY_CANCELS, REQUIRED, "required")
    assert split.required == () and split.advisory == ()


def test_non_required_cancelled_run_is_not_a_ci_failure():
    rows = [
        _run("Lint", "SUCCESS", "2026-12-25T14:00:00Z"),
        _run("Unit Tests", "SUCCESS", "2026-12-25T14:10:00Z"),
        _run("PR batching check", "CANCELLED", "2026-12-25T14:11:45Z", workflow="PR batching"),
    ]
    verdict = check_verdict(rows, REQUIRED)
    assert verdict.state == SUCCESS
    assert verdict.failing == ()
    split = split_failing(rows, REQUIRED, "required")
    assert "PR batching check" not in split.required
    assert split.advisory == ()


def test_cancelled_is_not_classified_as_failure():
    rows = [
        _run("Lint", "SUCCESS", "2026-12-25T14:00:00Z"),
        _run("Unit Tests", "CANCELLED", "2026-12-25T14:10:00Z"),
    ]
    verdict = check_verdict(rows, REQUIRED)
    assert verdict.state != FAILURE
    assert "Unit Tests" not in verdict.failing
    assert checks_from_rollup(rows) != "failing"


def test_cancelled_runs_are_not_ci_never_ran():
    rows = [
        _run("Lint", "CANCELLED", "2026-12-25T14:00:00Z"),
        _run("Unit Tests", "CANCELLED", "2026-12-25T14:10:00Z"),
    ]
    verdict = check_verdict(rows, REQUIRED)
    assert verdict.seen > 0
    assert not ci_never_ran(verdict, active_runs=0, head_age_s=600, grace_s=60)


def test_a_real_failure_still_fails():
    rows = [
        _run("Lint", "SUCCESS", "2026-12-25T14:00:00Z"),
        _run("Unit Tests", "FAILURE", "2026-12-25T14:10:00Z"),
    ]
    assert check_verdict(rows, REQUIRED).state == FAILURE
    assert checks_from_rollup(rows) == "failing"


OPENROUTER_403 = (
    'HTTP 403: {"error":{"message":"Key limit exceeded (monthly limit).", "code":403}}'
)


def test_openrouter_key_limit_is_detected_in_a_failed_check_log():
    from axiom.extensions.builtins.release.fixes import is_quota_limit

    assert is_quota_limit(OPENROUTER_403)
    assert is_quota_limit("Error: 403 Key limit exceeded")
    assert is_quota_limit("provider refused: insufficient_quota")
    assert not is_quota_limit("AssertionError: expected 3, got 4")
    assert not is_quota_limit("HTTP 403: Resource not accessible by integration")


def test_quota_log_is_diagnosed_as_org_quota_not_a_test_failure():
    from axiom.extensions.builtins.release.fixes import quota_reason

    pull = OpenPull(
        number=9,
        title="change",
        head_sha="abc",
        head_ref="topic/change",
        checks="failing",
        failure_log=OPENROUTER_403,
        failing_checks=(FailingCheck("Chat tool contracts", conclusion="FAILURE"),),
        files=("src/a.py",),
    )
    diagnosis = MechanicalFixProvider().diagnose(pull)
    assert diagnosis.kind == "quota"
    fix = MechanicalFixProvider().draft(diagnosis, pull)
    assert fix.needs_human
    assert "quota" in fix.reason.lower()
    assert "rerun failed checks" not in fix.reason.lower()
    assert "will not help" in fix.reason.lower()
    reason = quota_reason(OPENROUTER_403)
    assert "org" in reason.lower()
    assert "quota" in reason.lower()
    assert "\u2014" not in reason


def test_watcher_classifies_key_limit_as_infra():
    row = CheckRow(name="Chat tool contracts", bucket="fail", state="failure", description="", link="")
    assert classify_failure(row, log_excerpt=OPENROUTER_403) == "infra"
