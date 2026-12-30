"""An owner's approval starts a landing pass at once.

Acceptance:
  AW-1 `Approved: <reason>` or an approving review from an owner dispatches the caller's
       own workflow, so the pass joins the one landing queue.
  AW-2 Nobody else's approval does, nor one without a reason, nor an ordinary comment.
  AW-3 A caller that cannot be dispatched is not a failure: the next pass reads the approval.
  AW-4 The example caller starts a job for both kinds of approval.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_remind  # noqa: E402

START = ["workflow", "run", "rivet-lander.yml", "--repo", "o/r"]


def _run(monkeypatch, tmp_path, payload: dict, rc: int = 0) -> tuple[int, list[list[str]]]:
    event = tmp_path / "event.json"
    event.write_text(json.dumps(payload), encoding="utf-8")
    toml = tmp_path / "release-lander.toml"
    toml.write_text("", encoding="utf-8")
    config = rivet_remind.load_reminder_config(toml, "octo")
    rivet_remind.configure(owner="octo", issue_title=config.issue_title, marker=config.sticky_marker)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "issue_comment" if "comment" in payload else "pull_request_review")
    monkeypatch.setenv("GITHUB_WORKFLOW_REF", "o/r/.github/workflows/rivet-lander.yml@refs/heads/main")
    monkeypatch.setenv("REPO", "o/r")
    monkeypatch.delenv("PR_NUMBER", raising=False)
    calls: list[list[str]] = []

    def client(args):
        calls.append(args)
        return rivet_remind.Cmd(rc, "", "no workflow_dispatch trigger" if rc else "")

    return rivet_remind.run_command(client, config), calls


def _comment(body: str, who: str = "octo") -> dict:
    return {"comment": {"user": {"login": who}, "body": body}, "issue": {"number": 7}}


def _review(state: str, who: str = "octo") -> dict:
    return {"review": {"user": {"login": who}, "body": "", "state": state}, "pull_request": {"number": 7}}


@pytest.mark.parametrize("payload", [_comment("Approved: checked the numbers"), _review("approved")])
def test_aw1_an_owners_approval_starts_one_pass(monkeypatch, tmp_path, payload):
    assert _run(monkeypatch, tmp_path, payload) == (0, [START])


@pytest.mark.parametrize(
    "payload",
    [
        _comment("Approved: looks fine", who="stranger"),
        _comment("Approved:"),
        _comment("I approved this yesterday"),
        _review("approved", who="stranger"),
        _review("changes_requested"),
        _review("commented"),
    ],
)
def test_aw2_nothing_else_does(monkeypatch, tmp_path, payload):
    assert _run(monkeypatch, tmp_path, payload) == (0, [])


def test_aw3_a_caller_that_cannot_be_dispatched_is_not_a_failure(monkeypatch, tmp_path):
    code, calls = _run(monkeypatch, tmp_path, _comment("Approved: yes"), rc=1)
    assert (code, calls) == (0, [START])


def test_aw4_the_example_caller_starts_a_job_for_an_approval():
    text = (ACTION / "caller-example.yml").read_text(encoding="utf-8")
    assert "startsWith(github.event.comment.body, 'approved:')" in text
    assert "github.event.review.state == 'approved'" in text
    assert "workflow_dispatch:" in text
