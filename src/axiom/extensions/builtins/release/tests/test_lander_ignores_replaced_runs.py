# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A run a newer one replaced says nothing about the head.

Two events seconds apart start CI twice and the first run is cancelled. Jobs it had listed under a
name the second run never uses (``Unit Shard`` before the matrix expands to ``Unit Shard (1)``)
stayed in the list as cancelled, so #2995 was reported with six failing checks and none had failed.
"""

from __future__ import annotations

from axiom.extensions.builtins.release.lander.adapters import (
    checks_from_rollup,
    failing_checks_from_rollup,
)
from axiom.extensions.builtins.release.lander.checks import check_verdict


def _row(name, run, conclusion="", workflow="CI", at="2026-12-29T20:37:22Z"):
    return {
        "name": name,
        "workflowName": workflow,
        "status": "COMPLETED" if conclusion else "IN_PROGRESS",
        "conclusion": conclusion,
        "startedAt": at,
        "completedAt": at if conclusion else "",
        "detailsUrl": f"https://github.com/o/r/actions/runs/{run}/job/{run}{len(name)}",
    }


OLD = [_row(n, 100, "CANCELLED") for n in ("Lint", "Unit Shard", "Unit Tests", "Build Wheel")]


def test_jobs_of_a_replaced_run_are_not_failing_once_the_newer_run_passes():
    rollup = [*OLD, _row("Lint", 101, "SUCCESS"), _row("Unit Shard (1)", 101, "SUCCESS")]
    assert failing_checks_from_rollup(rollup) == ()
    assert checks_from_rollup(rollup) == "passing"
    assert check_verdict(rollup, ()).state == "success"


def test_while_the_newer_run_is_going_a_job_it_has_not_listed_yet_is_waited_for():
    rollup = [*OLD, _row("Lint", 101, "SUCCESS"), _row("Unit Shard (1)", 101)]
    assert failing_checks_from_rollup(rollup) == ()
    found = check_verdict(rollup, ("Lint", "Unit Tests"))
    assert (found.state, found.pending, found.missing) == ("pending", ("Unit Tests",), ())


def test_a_newer_run_that_skipped_every_job_replaces_nothing():
    """It tested nothing, so the cancelled run is still the last word: never green."""
    rollup = [*OLD, _row("Changed Paths", 101, "SKIPPED"), _row("Docs", 101, "SKIPPED")]
    assert check_verdict(rollup, ()).state == "pending"


def test_a_required_check_the_newer_run_never_reported_still_holds():
    rollup = [*OLD, _row("Lint", 101, "SUCCESS")]
    assert check_verdict(rollup, ("Lint", "Unit Tests")).state == "pending"


def test_a_cancelled_newest_run_and_another_workflows_run_change_nothing():
    assert check_verdict(OLD, ()).state == "pending"
    rollup = [*OLD, _row("Guards", 200, "SUCCESS", workflow="Guards")]
    assert check_verdict(rollup, ()).state == "pending"


def test_a_real_failure_in_the_older_run_is_kept():
    rollup = [_row("Old Only", 100, "FAILURE"), _row("Lint", 101, "SUCCESS")]
    assert [c.name for c in failing_checks_from_rollup(rollup)] == ["Old Only"]
