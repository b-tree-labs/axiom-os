# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""How a repository's own machines are doing (#3034).

Acceptance:
  RN-1 Down only when a job waited past the limit and nothing ran or started in that time.
  RN-2 A failed job in which no step failed lost its machine, and is named.
  RN-3 Money counts the start-up minute, and a person's own computer costs nothing.
  RN-4 Only workflows that can ask for a self-hosted machine are read.
  RN-5 GitHub away is said, never guessed.
  RN-6 The landing action judges "down" the same way.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.release import runners as R
from axiom.extensions.builtins.release import skills as release_skills
from axiom.extensions.builtins.release.repo_align import Unread
from axiom.infra.skills import SkillContext

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
ROUTE = """jobs:
  a:
    runs-on: ${{ vars.CI_RUNNER == 'gcp' && fromJSON('["self-hosted","btl-gcp","gcp-4"]') || 'ubuntu-24.04' }}"""


def job(
    status="completed",
    *,
    ago=60,
    took=5,
    wait=1,
    end="success",
    steps=("success",),
    labels=("self-hosted", "btl-gcp", "gcp-4"),
):
    made = NOW - timedelta(minutes=ago)
    start = made + timedelta(minutes=wait)
    done = status == "completed"
    return {
        "name": "Unit",
        "url": "https://x/1",
        "status": status,
        "conclusion": end if done else None,
        "labels": list(labels),
        "created_at": made.isoformat(),
        "started_at": start.isoformat(),
        "completed_at": (start + timedelta(minutes=took)).isoformat() if done else None,
        "runner": None if status == "queued" else "m1",
        "steps": list(steps),
    }


@pytest.mark.parametrize(
    ("jobs", "state"),
    [
        ([job("queued", ago=40)], "down"),
        ([job("queued", ago=40), job(ago=90)], "down"),
        ([job("queued", ago=40), job("in_progress", ago=90)], "working"),
        ([job("queued", ago=40), job(ago=12)], "working"),
        ([job("queued", ago=5)], "waiting"),
        ([job()], "working"),
        ([], "quiet"),
    ],
)
def test_rn1_down_only_when_nothing_starts(jobs, state):
    assert R.judge(jobs, now=NOW)["state"] == state


def test_rn2_a_lost_machine_is_told_from_a_failed_test():
    out = R.judge(
        [
            job(end="failure", steps=["success", "failure"]),
            job(end="failure", steps=["success", None]),
        ],
        now=NOW,
    )
    assert out["failed"] == 2 and len(out["lost_machine"]) == 1


def test_rn3_money():
    out = R.judge([job(), job(labels=("self-hosted", "linux"))], now=NOW)
    assert out["estimated_usd"] == round(6 * 0.0012, 2) and out["same_on_github_usd"] == round(
        10 * 0.006, 2
    )
    assert out["start_minutes"] == {"median": 1.0, "longest": 1.0}


def github(jobs, *, allowed="|fix/a|", seen=None):
    def run(args, body=None):
        line = " ".join(args)
        if seen is not None:
            seen.append(line)
        if "graphql" in line:
            return json.dumps(
                {
                    "data": {
                        "repository": {
                            "object": {
                                "entries": [
                                    {"name": "ci.yml", "object": {"text": ROUTE}},
                                    {
                                        "name": "docs.yml",
                                        "object": {
                                            "text": "jobs:\n  a:\n    runs-on: ubuntu-24.04"
                                        },
                                    },
                                ]
                            }
                        }
                    }
                }
            )
        if "/variables/CI_RUNNER" in line:
            return "gcp\n"
        if "/variables/" in line:
            return allowed
        if "/jobs?" in line:
            return json.dumps(jobs)
        rows = [
            {
                "id": 1,
                "name": "CI",
                "url": "u",
                "status": "completed",
                "conclusion": "success",
                "created_at": NOW.isoformat(),
            },
            {
                "id": 2,
                "name": "CI",
                "url": "u",
                "status": "completed",
                "conclusion": "skipped",
                "created_at": NOW.isoformat(),
            },
        ]
        return json.dumps({"total": 2, "runs": rows})

    return run


def test_rn4_only_the_workflows_that_can_ask_are_read():
    seen: list[str] = []
    out = R.runners("o/r", run=github([job(), job(labels=("ubuntu-slim",))], seen=seen), now=NOW)
    assert out["workflows"] == ["ci.yml"] and out["finished"] == 1
    assert not [line for line in seen if "docs.yml" in line or "/runs/2/" in line]
    assert "WORKING" in out["text"] and "fix/a" in out["text"] and "estimates" in out["text"]


def test_down_says_what_happens_next():
    text = R.runners("o/r", run=github([job("queued", ago=40)]), now=NOW)["text"]
    assert "DOWN: a job has waited 40 minutes" in text and "Ordinary work waits" in text


def test_a_repository_without_its_own_machines():
    def run(args, body=None):
        return json.dumps({"data": {"repository": {"object": None}}}) if "graphql" in args else ""

    assert R.runners("o/r", run=run, now=NOW)["state"] == "none"


def test_rn5_github_away_and_a_wrong_question():
    def away(args, body=None):
        raise Unread("HTTP 502")

    ctx = SkillContext.__new__(SkillContext)
    bad = release_skills.runners({"repo": "o/r", "_gh": away}, ctx)
    assert not bad.ok and "502" in bad.value["text"]
    assert not release_skills.runners({"repo": "r"}, ctx).ok
    assert not release_skills.runners({"repo": "o/r", "hours": 999}, ctx).ok
    assert release_skills.runners({"repo": "o/r", "_gh": github([job()])}, ctx).ok


def test_rn6_the_landing_action_uses_the_same_limit_and_list():
    root = next(p for p in Path(__file__).resolve().parents if (p / "actions/rivet-land").is_dir())
    sys.path.insert(0, str(root / "actions/rivet-land/scripts"))
    try:
        import rivet_own_machines
        import rivet_queue
    finally:
        sys.path.pop(0)
    assert rivet_queue.QueueConfig().own_runner_down_minutes == R.DOWN_MINUTES
    assert rivet_own_machines.VARIABLE == R.ALLOWED
