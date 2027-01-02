# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What CI costs, job by job, and which tests pass only on a second try."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.release import spend as s
from axiom.extensions.builtins.release.skills import spend as skill

NOW = datetime(2027, 1, 2, 8, 0, tzinfo=UTC)
LINUX, SLIM, OURS = ["ubuntu-24.04"], ["ubuntu-slim"], ["self-hosted", "gcp-4"]


def job(name="build", *, minutes=10, labels=LINUX, conclusion="success", runner="r1", steps=(), id=1):
    return {
        "id": id, "name": name, "url": "u", "conclusion": conclusion, "labels": labels, "runner": runner,
        "started_at": "2027-01-02T07:00:00Z", "completed_at": f"2027-01-02T07:{minutes:02d}:00Z",
        "steps": [
            {"name": n, "started_at": "2027-01-02T07:00:00Z", "completed_at": f"2027-01-02T07:{m:02d}:00Z"}
            for n, m in steps
        ],
    }


def run(id=1, name="CI", event="push", sha="a", conclusion="success"):
    return {"id": id, "name": name, "event": event, "sha": sha, "conclusion": conclusion, "created_at": "2027-01-02T07:00:00Z"}


@pytest.mark.parametrize(
    ("labels", "minutes", "where", "usd"),
    [
        (LINUX, 10, "github", 0.06),
        (LINUX, 0.2, "github", 0.006),  # a started minute is a minute
        (SLIM, 2.1, "github", 0.006),
        (OURS, 9, "own", 0.012),
        (["self-hosted", "macOS"], 9, "own", 0.0),  # a person's own computer, not GitHub's Mac
    ],
)
def test_a_job_is_priced_by_its_machine(labels, minutes, where, usd):
    got = s.price(labels, minutes)
    assert got[0] == where
    assert got[1] == pytest.approx(usd)


def test_the_most_expensive_job_comes_first_and_our_machines_stay_apart():
    jobs = {1: [job("small", minutes=1), job("big", minutes=50), job("ours", minutes=9, labels=OURS)]}
    out = s.judge([run()], jobs, hours=6)
    assert [row["job"] for row in out["jobs"]] == ["big", "small"]
    assert out["github_usd"] == 0.31
    assert out["own_usd"] == 0.01
    assert out["github_usd_per_day"] == 1.22


def test_a_job_that_never_got_a_machine_costs_nothing():
    jobs = {1: [job(conclusion="skipped"), job(runner=None)]}
    assert s.judge([run()], jobs, hours=6)["github_usd"] == 0


def test_a_paid_machine_that_only_waits_is_named():
    jobs = {1: [job("build", minutes=50, steps=[("Refresh and wait", 40)]), job("tests", minutes=50, steps=[("Run tests", 45)])]}
    found = s.judge([run()], jobs, hours=6)["only_waiting"]
    assert [(row["job"], row["minutes"]) for row in found] == [("build", 40)]


def test_our_own_machine_may_wait():
    jobs = {1: [job(minutes=50, labels=OURS, steps=[("wait", 40)])]}
    assert s.judge([run()], jobs, hours=6)["only_waiting"] == []


def test_only_runs_that_started_a_job_count_as_repeated():
    runs = [run(1), run(2), run(3), run(4, sha="b"), run(5, event="schedule"), run(6, event="schedule")]
    jobs = {i: [job()] for i in (1, 2, 4, 5, 6)} | {3: [job(conclusion="skipped", runner=None)]}
    assert s.judge(runs, jobs, hours=6)["repeated_runs"] == 1


def test_flaky_tests_are_counted_by_name():
    notes = [
        {"title": "Flaky test", "message": "tests/a.py::t failed, then passed alone"},
        {"title": "Flaky test", "message": "tests/a.py::t failed, then passed alone"},
        {"title": "Node 20 is old", "message": "x"},
    ]
    assert s.flaky(notes) == {"tests/a.py::t": 2}


def _gh(annotations='[{"title": "Flaky test", "message": "tests/a.py::t failed, then passed alone"}]', total=1):
    def call(args, _input):
        path = args[1]
        if "/annotations" in path:
            if isinstance(annotations, Exception):
                raise annotations
            return annotations
        if "/jobs" in path:
            return json.dumps([job("unit tests", id=7)])
        return json.dumps({"total": total, "runs": [run()]})

    return call


def test_the_report_reads_as_text():
    out = s.spend("o/n", hours=1, run=_gh(), now=NOW)
    assert "GitHub $0.06" in out["text"]
    assert "1x tests/a.py::t" in out["text"]
    assert not out["partial"]


def test_an_unreadable_warning_does_not_lose_the_report():
    out = s.spend("o/n", hours=1, run=_gh(annotations=s.Unread("403")), now=NOW)
    assert out["flaky"] == {}
    assert out["github_usd"] == 0.06


def test_it_says_when_it_did_not_read_everything():
    out = s.spend("o/n", hours=1, run=_gh(total=900), now=NOW)
    assert out["partial"]
    assert "too low" in out["text"]


@pytest.mark.parametrize("params", [{}, {"repo": "x"}, {"repo": "o/n", "hours": 25}, {"repo": "o/n", "hours": "x"}])
def test_the_skill_asks_for_what_is_missing(params):
    assert not skill(params, None).ok


def test_the_skill_reports_github_being_away():
    def away(*_):
        raise s.Unread("no network")

    got = skill({"repo": "o/n", "hours": 1, "_gh": away}, None)
    assert not got.ok
    assert "no network" in got.errors[0]
