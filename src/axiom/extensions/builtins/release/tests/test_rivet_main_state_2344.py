# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""One line about the tip of main, and a killed job is not a code failure (#2344).

Acceptance rows:

MS-1  a head whose own run passed is ``green``
MS-2  a head whose own run failed on a real job is ``red``; the line names the failing
      checks and the merged pull request that started the red spell
MS-3  a head whose run is queued or in progress is ``running`` with its age in minutes
MS-4  a head with no run of its own that reached a result is ``no conclusive run``
MS-5  a failed job that the infrastructure killed (exit 137, runner lost, timed out) is
      classified ``infrastructure``; a run that failed only that way is not red
MS-6  replay of the recorded exit-137 run: infrastructure, not reported as a code failure
MS-7  a real failure beside a killed job is still red, and only the real one is "failing"
MS-8  the digest opens with the line
MS-9  a forge that cannot be read claims nothing and raises nothing
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from axiom.extensions.builtins.release.ci_health.client import CIClientError
from axiom.extensions.builtins.release.ci_health.config import CIHealthConfig
from axiom.extensions.builtins.release.ci_health.main_state import (
    FAILURE,
    GREEN,
    INFRASTRUCTURE,
    NO_CONCLUSIVE_RUN,
    RED,
    RUNNING,
    UNKNOWN,
    classify_job,
    main_state,
    read_main_state,
)
from axiom.extensions.builtins.release.ci_health.report import CIHealthReport, render_text
from axiom.extensions.builtins.release.ci_health.runs import parse_runs

REPO = "example-org/app"
NOW = datetime(2026, 11, 10, 21, 0, tzinfo=UTC)
FIX = Path(__file__).parent / "fixtures" / "rivet_c1"


def _row(run_id: int, sha: str, status: str, conclusion: str, *, minute: int, message: str = "", attempt: int = 1) -> dict:
    stamp = f"2026-11-10T20:{minute:02d}:00Z"
    return {
        "id": run_id,
        "name": "CI",
        "path": ".github/workflows/ci.yml",
        "event": "push",
        "status": status,
        "conclusion": conclusion,
        "head_branch": "main",
        "head_sha": sha,
        "run_attempt": attempt,
        "created_at": stamp,
        "run_started_at": stamp,
        "updated_at": stamp,
        "head_commit": {"message": message or f"change {sha}"},
    }


def _runs(*rows: dict):
    return parse_runs(list(rows), REPO, now=NOW)


def _job(job_id: int, name: str, conclusion: str) -> dict:
    return {"id": job_id, "name": name, "conclusion": conclusion}


# -- MS-1 ----------------------------------------------------------------------


def test_ms_1_a_head_whose_own_run_passed_is_green():
    state = main_state(_runs(_row(1, "aaaaaaa1", "completed", "success", minute=0)), sha="aaaaaaa1", now=NOW)
    assert state.state == GREEN
    assert state.line() == "main @ aaaaaaa: green"


def test_ms_1_green_is_read_from_the_heads_own_run_not_the_newest_completed_one():
    runs = _runs(
        _row(1, "old0000", "completed", "success", minute=0),
        _row(2, "new0000", "completed", "cancelled", minute=5),
    )
    assert main_state(runs, sha="new0000", now=NOW).state == NO_CONCLUSIVE_RUN


# -- MS-2 ----------------------------------------------------------------------


def test_ms_2_red_names_the_failing_checks_and_the_pull_request_that_started_it():
    runs = _runs(
        _row(1, "g000000", "completed", "success", minute=0, message="fine (#10)"),
        _row(2, "r100000", "completed", "failure", minute=10, message="feat: a thing (#11)"),
        _row(3, "r200000", "completed", "failure", minute=20, message="Merge pull request #12 from example-org/b"),
    )
    jobs = {3: [_job(30, "Lint", "success"), _job(31, "Unit Tests (3.13)", "failure")]}
    state = main_state(runs, jobs, sha="r200000", now=NOW)
    assert state.state == RED
    assert state.failing == ("Unit Tests (3.13)",)
    assert state.introduced_by == 11 and state.first_red_sha == "r100000"
    assert state.line() == "main @ r200000: red; failing: Unit Tests (3.13); red since #11 (r100000)"


def test_ms_2_a_merge_commit_names_its_pull_request_too():
    runs = _runs(_row(3, "r200000", "completed", "failure", minute=20, message="Merge pull request #12 from example-org/b"))
    state = main_state(runs, {3: [_job(31, "Lint", "failure")]}, sha="r200000", now=NOW)
    assert state.introduced_by == 12
    assert "red since #12" in state.line()


def test_ms_2_a_failed_run_whose_jobs_were_not_read_is_still_red():
    runs = _runs(_row(2, "r100000", "completed", "failure", minute=10))
    state = main_state(runs, sha="r100000", now=NOW)
    assert state.state == RED and state.failing == ()
    assert "red; failing: checks not named in the run" in state.line()


# -- MS-3 ----------------------------------------------------------------------


def test_ms_3_a_run_in_progress_is_running_with_its_age():
    runs = _runs(_row(4, "p000000", "in_progress", "", minute=19))
    state = main_state(runs, sha="p000000", now=NOW)
    assert state.state == RUNNING and state.age_minutes == 41
    assert state.line() == "main @ p000000: running 41 min"


def test_ms_3_a_re_run_in_progress_outranks_the_earlier_failed_attempt():
    runs = _runs(
        _row(5, "p000000", "completed", "failure", minute=0),
        _row(6, "p000000", "queued", "", minute=50),
    )
    assert main_state(runs, sha="p000000", now=NOW).state == RUNNING


# -- MS-4 ----------------------------------------------------------------------


def test_ms_4_no_run_and_a_cancelled_run_are_no_conclusive_run():
    assert main_state([], sha="n000000", now=NOW).line() == "main @ n000000: no conclusive run"
    cancelled = _runs(_row(7, "n000000", "completed", "cancelled", minute=5))
    state = main_state(cancelled, sha="n000000", now=NOW)
    assert state.state == NO_CONCLUSIVE_RUN
    assert state.line() == "main @ n000000: no conclusive run"


# -- MS-5 ----------------------------------------------------------------------


def test_ms_5_what_counts_as_an_infrastructure_kill_is_pure_and_narrow():
    failed = _job(1, "Unit Tests", "failure")
    assert classify_job(failed, ["Process completed with exit code 137."]).kind == INFRASTRUCTURE
    lost = "The self-hosted runner lost communication with the server."
    assert classify_job(failed, [lost]).kind == INFRASTRUCTURE
    assert classify_job(failed, ["The runner has received a shutdown signal."]).kind == INFRASTRUCTURE
    assert classify_job(_job(2, "Unit Tests", "timed_out"), []).kind == INFRASTRUCTURE
    assert classify_job(failed, ["Process completed with exit code 1."]).kind == FAILURE
    assert classify_job(failed, []).kind == FAILURE
    assert classify_job(_job(3, "Never started", "startup_failure"), []).kind == FAILURE


def test_ms_5_a_run_that_failed_only_by_a_kill_is_not_red():
    runs = _runs(_row(8, "k000000", "completed", "failure", minute=0))
    jobs = {8: [_job(80, "Lint", "success"), _job(81, "Unit Tests (3.13)", "failure")]}
    notes = {81: ["Process completed with exit code 137."]}
    state = main_state(runs, jobs, notes, sha="k000000", now=NOW)
    assert state.state == NO_CONCLUSIVE_RUN
    assert state.failing == () and state.killed == ("Unit Tests (3.13)",)
    assert state.line() == (
        "main @ k000000: no conclusive run (Unit Tests (3.13) killed by infrastructure, not a code failure)"
    )


# -- MS-6 ----------------------------------------------------------------------


def test_ms_6_replay_of_the_recorded_exit_137_run_is_infrastructure_not_a_code_failure():
    run_id = 45465920350
    row = json.loads((FIX / f"run_{run_id}.json").read_text(encoding="utf-8"))
    row["run_attempt"] = 1
    jobs = json.loads((FIX / f"run_{run_id}_attempt1.jobs.json").read_text(encoding="utf-8"))["jobs"]
    recorded = json.loads((FIX / f"run_{run_id}_attempt1.annotations.json").read_text(encoding="utf-8"))
    notes = {138721184589: [a["message"] for a in recorded]}
    state = main_state(parse_runs([row], REPO, now=NOW), {run_id: jobs}, notes, sha=row["head_sha"], now=NOW)
    assert state.state == NO_CONCLUSIVE_RUN
    assert [(f.name, f.kind) for f in state.findings] == [("Unit Tests (3.13)", INFRASTRUCTURE)]
    assert "exit code 137" in state.findings[0].detail
    line = state.line()
    assert "red" not in line and "killed by infrastructure, not a code failure" in line


# -- MS-7 ----------------------------------------------------------------------


def test_ms_7_a_real_failure_beside_a_killed_job_is_red_and_only_the_real_one_is_failing():
    runs = _runs(_row(9, "x000000", "completed", "failure", minute=0, message="both (#20)"))
    jobs = {
        9: [
            _job(90, "Lint", "failure"),
            _job(91, "Unit Tests (3.13)", "failure"),
            _job(92, "Smoke", "cancelled"),
        ]
    }
    state = main_state(runs, jobs, {91: ["Process completed with exit code 137."]}, sha="x000000", now=NOW)
    assert state.state == RED
    assert state.failing == ("Lint",) and state.killed == ("Unit Tests (3.13)",)
    assert state.line() == (
        "main @ x000000: red; failing: Lint; killed by infrastructure: Unit Tests (3.13); red since #20 (x000000)"
    )


# -- MS-8, MS-9 ------------------------------------------------------------------


class _Forge:
    def __init__(self, rows: list[dict], *, head: str, fail: bool = False) -> None:
        self.rows, self.head, self.fail = rows, head, fail
        self.asked: list[str] = []

    def workflow_runs(self, repo, workflow, branch, *, per_page=30):
        if self.fail:
            raise CIClientError("HTTP 500")
        return self.rows

    def branch_head(self, repo, branch):
        return self.head

    def jobs(self, repo, run_id):
        self.asked.append(f"jobs:{run_id}")
        return [_job(81, "Unit Tests (3.13)", "failure")]

    def annotations(self, repo, job_id):
        self.asked.append(f"notes:{job_id}")
        return ["Process completed with exit code 137."]


def test_ms_8_the_reader_asks_for_jobs_and_notes_only_for_a_failed_run_of_the_head():
    green = _Forge([_row(1, "aaaaaaa1", "completed", "success", minute=0)], head="aaaaaaa1")
    assert read_main_state(green, CIHealthConfig(), REPO, now=NOW).state == GREEN
    assert green.asked == []
    killed = _Forge([_row(8, "k000000", "completed", "failure", minute=0)], head="k000000")
    state = read_main_state(killed, CIHealthConfig(), REPO, now=NOW)
    assert state.state == NO_CONCLUSIVE_RUN and killed.asked == ["jobs:8", "notes:81"]


def test_ms_8_the_digest_opens_with_the_line():
    report = CIHealthReport(
        checked_at=NOW.isoformat(), org="example-org", repos=(REPO,), window_days=7, spend=None,
        budget_state="ok", previous_state="ok", run_minutes=0.0,
    )
    state = main_state(_runs(_row(4, "p000000", "in_progress", "", minute=19)), sha="p000000", now=NOW)
    report.main_states[REPO] = state
    text = render_text(report)
    assert text.splitlines()[0] == "main @ p000000: running 41 min"
    assert report.to_dict()["main_states"][REPO]["line"] == "main @ p000000: running 41 min"


def test_ms_9_a_forge_that_cannot_be_read_claims_nothing():
    state = read_main_state(_Forge([], head="", fail=True), CIHealthConfig(), REPO, now=NOW)
    assert state.state == UNKNOWN
    assert state.line().startswith("main @ ?: unknown")
