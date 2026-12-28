"""A whole landing pass runs to the end when a pull request waits on the owner.

Acceptance:
  LP-1 A pass with a waiting pull request publishes the needs issue and returns 0. In
       0.70.64 it raised on `WaitingRow.reason` instead, in every repo that runs RIVET.
  LP-2 When what it waits on is an org quota, the issue leads with the one quota line.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_remind  # noqa: E402


def _pass(monkeypatch, tmp_path, reason: str) -> tuple[int, dict]:
    """Run the real run_land; only its GitHub reads and writes are replaced."""
    toml = tmp_path / "release-lander.toml"
    toml.write_text("", encoding="utf-8")
    config = rivet_remind.load_reminder_config(toml, "octo")
    rivet_remind.configure(owner="octo", issue_title=config.issue_title, marker=config.sticky_marker)
    pull = rivet_remind.PullSnapshot(
        7, "t", "", "https://x/7", (), ("a.py",), datetime.now(UTC), "abc", "octo", (), ()
    )
    # What the lander loads carries its failing checks; the snapshot read later does not.
    loaded = SimpleNamespace(number=7, failing_checks=(), labels=(), created_at=pull.created_at)
    seen: dict = {}

    def publish(client, repo, rows, config, now, *, notice=""):
        seen.update(rows=rows, notice=notice)

    @dataclass(frozen=True)
    class Lander:
        auto_allowed: tuple[str, ...] = ()

    outcome = SimpleNamespace(number=7, status="escalated", reason=reason)
    acted = SimpleNamespace(outcomes=[outcome], to_dict=lambda: {})
    for name, value in {
        "_ensure_label": lambda *a, **k: None,
        "_load_pulls": lambda *a, **k: ([loaded], Lander(), tmp_path),
        "_gh_json": lambda *a, **k: [],
        "_cleanup_claims": lambda *a, **k: None,
        "_auto_merge_holder": lambda *a, **k: "",
        "_queue_for": lambda *a, **k: None,
        "owner_approvers": lambda *a, **k: (),
        "_clear_approved": lambda c, r, pulls, *a, **k: (list(pulls), {}),
        "_act": lambda *a, **k: acted,
        "record_held_back": lambda *a, **k: None,
        "_read_one": lambda *a, **k: pull,
        "_batching_hold": lambda *a, **k: None,
        "_apply_decision": lambda *a, **k: None,
        "_publish_issue": publish,
    }.items():
        monkeypatch.setattr(rivet_remind, name, value)
    monkeypatch.setenv("REPO", "o/r")
    monkeypatch.setenv("EVENT_NAME", "schedule")
    monkeypatch.delenv("PR_NUMBER", raising=False)
    monkeypatch.delenv("LANDER_OUTPUT_FILE", raising=False)
    return rivet_remind.run_land(lambda args: rivet_remind.Cmd(0, "[]", ""), config, toml), seen


@pytest.mark.parametrize(
    ("reason", "quota"),
    [("protected:deploy", False), ("org quota: HTTP 403 Key limit exceeded", True)],
)
def test_lp1_lp2_a_pass_with_a_waiting_pull_request_finishes(monkeypatch, tmp_path, reason, quota):
    code, seen = _pass(monkeypatch, tmp_path, reason)
    assert code == 0
    assert [row.number for row in seen["rows"]] == [7]
    assert ("Org quota" in seen["notice"]) is quota
