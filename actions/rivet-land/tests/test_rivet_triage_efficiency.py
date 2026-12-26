"""RIVET triage spends CI minutes only when a rerun can change the result.

Three observed wastes:

1. A green pull request held for a human reviewer was offered "Rerun failed
   checks" as option 1.
2. Concurrency-cancelled workflow runs were counted as failing checks.
3. An org-level API key quota error was treated as a per-PR CI failure.
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_remind  # noqa: E402
import rivet_warn_comment  # noqa: E402
from rivet_remind import (  # noqa: E402
    CheckView,
    Outcome,
    PullSnapshot,
    WaitingRow,
    configure,
    decide_pull,
    issue_body,
    load_reminder_config,
    options_for,
)

OWNER = "octo-owner"
NOW = datetime(2026, 12, 25, 14, 0, tzinfo=UTC)
CFG = None

GREEN = (
    CheckView("Lint", "SUCCESS", "https://github.com/o/r/actions/runs/1/job/1", "1"),
    CheckView("Unit Tests", "SUCCESS", "https://github.com/o/r/actions/runs/1/job/2", "2"),
)
RED = (
    CheckView("Lint", "SUCCESS", "https://github.com/o/r/actions/runs/1/job/1", "1"),
    CheckView("Unit Tests", "FAILURE", "https://github.com/o/r/actions/runs/1/job/2", "2"),
)


def setUpModule() -> None:
    global CFG
    text = (ACTION / "release-lander.example.toml").read_text()
    path = Path(tempfile.mkdtemp()) / "release-lander.toml"
    path.write_text(text)
    CFG = load_reminder_config(path, OWNER)
    configure(owner=CFG.assignee, issue_title=CFG.issue_title, marker=CFG.sticky_marker)


def _pull(**kwargs) -> PullSnapshot:
    base = dict(
        number=42,
        title="authz for account access",
        body="Touches security paths.",
        url="https://github.com/o/r/pull/42",
        labels=(),
        files=("src/auth/session.py",),
        created_at=NOW - timedelta(hours=3),
        head_sha="abc123",
        author="contributor",
        checks=GREEN,
        comments=(),
    )
    base.update(kwargs)
    return PullSnapshot(**base)


class HumanHoldOptionsTest(unittest.TestCase):
    """A green hold for a person is a review decision, not a CI rerun."""

    def test_green_waiting_on_reviewer_offers_approve_and_merge(self) -> None:
        decision = decide_pull(
            pull=_pull(),
            outcome=Outcome("waiting", "waiting on octo-owner"),
            now=NOW,
            config=CFG,
        )
        body = decision.sticky or ""
        self.assertIn("Approve and merge", body)
        self.assertIn("/rivet merge", body)
        self.assertNotIn("Rerun failed checks", body)
        self.assertIn("Hold", body)
        self.assertIn("Request changes", body)
        recommendation = next(line for line in body.splitlines() if "Recommendation" in line)
        self.assertIn("Approve and merge", recommendation)
        self.assertNotIn("Rerun", recommendation)
        self.assertNotIn("\u2014", body)

    def test_green_human_route_offers_approve_and_merge(self) -> None:
        decision = decide_pull(
            pull=_pull(),
            outcome=Outcome("escalated", "human_route"),
            now=NOW,
            config=CFG,
        )
        body = decision.sticky or ""
        self.assertIn("Approve and merge", body)
        self.assertNotIn("Rerun failed checks", body)
        recommendation = next(line for line in body.splitlines() if "Recommendation" in line)
        self.assertIn("Approve and merge", recommendation)

    def test_red_human_hold_still_offers_a_rerun(self) -> None:
        options = options_for("waiting on octo-owner", rerunning=(), checks_green=False)
        self.assertEqual(options[0].action, "rerun")
        self.assertIn("Rerun failed checks", options[0].title)

    def test_options_do_not_name_a_person(self) -> None:
        options = options_for("waiting on octo-owner", rerunning=(), checks_green=True)
        blob = " ".join(f"{item.title} {item.tradeoff}" for item in options)
        self.assertNotIn("octo-owner", blob)
        self.assertNotIn("Ben", blob)


class CancelledChecksAreNotFailuresTest(unittest.TestCase):
    """Cancelled is not failure. A superseded cancel is not the check's result."""

    def test_warn_comment_ignores_superseded_cancelled_runs(self) -> None:
        rollup = [
            {
                "name": "rivet",
                "workflowName": "rivet",
                "status": "COMPLETED",
                "conclusion": "CANCELLED",
                "completedAt": "2026-12-25T13:31:55Z",
                "detailsUrl": "https://example.test/rivet-old",
            },
            {
                "name": "rivet",
                "workflowName": "rivet",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "completedAt": "2026-12-25T13:33:25Z",
                "detailsUrl": "https://example.test/rivet-new",
            },
            {
                "name": "PR batching check",
                "workflowName": "PR batching",
                "status": "COMPLETED",
                "conclusion": "CANCELLED",
                "completedAt": "2026-12-25T13:36:56Z",
                "detailsUrl": "https://example.test/batch-old",
            },
            {
                "name": "PR batching check",
                "workflowName": "PR batching",
                "status": "COMPLETED",
                "conclusion": "SKIPPED",
                "completedAt": "2026-12-25T13:36:57Z",
                "detailsUrl": "https://example.test/batch-new",
            },
            {
                "name": "Re-check the author's queued PRs",
                "workflowName": "PR batching",
                "status": "COMPLETED",
                "conclusion": "CANCELLED",
                "completedAt": "2026-12-25T14:11:44Z",
                "detailsUrl": "https://example.test/recheck-old",
            },
            {
                "name": "Re-check the author's queued PRs",
                "workflowName": "PR batching",
                "status": "COMPLETED",
                "conclusion": "SKIPPED",
                "completedAt": "2026-12-25T14:11:46Z",
                "detailsUrl": "https://example.test/recheck-new",
            },
            {
                "name": "Unit Tests",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "completedAt": "2026-12-25T14:20:00Z",
            },
        ]
        failing, running = rivet_warn_comment._failing_from_rollup(rollup)
        self.assertEqual(failing, [])
        self.assertEqual(running, 0)
        lead, bullets, nxt = rivet_warn_comment.human_lines(
            outcome={"status": "waiting", "reason": "waiting on octo-owner"},
            failing=failing,
        )
        self.assertNotIn("failing", lead.lower())
        self.assertFalse(any("failing" in line.lower() for line in bullets))
        self.assertNotIn("Fix the failing checks", nxt)

    def test_a_real_failure_is_still_failing(self) -> None:
        rollup = [
            {
                "name": "Unit Tests",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "FAILURE",
                "completedAt": "2026-12-25T14:20:00Z",
                "detailsUrl": "https://example.test/unit",
            }
        ]
        failing, _running = rivet_warn_comment._failing_from_rollup(rollup)
        self.assertEqual([item["name"] for item in failing], ["Unit Tests"])

    def test_latest_cancelled_with_no_successor_is_not_listed_as_failing(self) -> None:
        rollup = [
            {
                "name": "PR batching check",
                "workflowName": "PR batching",
                "status": "COMPLETED",
                "conclusion": "CANCELLED",
                "completedAt": "2026-12-25T14:11:45Z",
                "detailsUrl": "https://example.test/batch",
            },
            {
                "name": "Unit Tests",
                "workflowName": "CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "completedAt": "2026-12-25T14:20:00Z",
            },
        ]
        failing, _running = rivet_warn_comment._failing_from_rollup(rollup)
        self.assertEqual(failing, [])


class QuotaAlertTest(unittest.TestCase):
    """A key-limit error is an org quota problem, not a per-PR rerun."""

    def test_quota_hold_does_not_recommend_a_rerun(self) -> None:
        decision = decide_pull(
            pull=_pull(checks=RED),
            outcome=Outcome(
                "escalated",
                "org quota: OpenRouter key limit exceeded. Raise the key limit; rerunning CI will not help.",
            ),
            now=NOW,
            config=CFG,
        )
        body = decision.sticky or ""
        self.assertNotIn("Rerun failed checks", body)
        self.assertIn("quota", body.lower())
        self.assertEqual(decision.rerun_run_ids, ())
        self.assertNotIn("\u2014", body)

    def test_one_org_level_quota_notice_on_the_needs_issue(self) -> None:
        notice = rivet_remind.quota_notice(
            [
                "org quota: OpenRouter key limit exceeded",
                "waiting on octo-owner",
                "org quota: HTTP 403 Key limit exceeded",
            ]
        )
        self.assertTrue(notice)
        self.assertEqual(notice.lower().count("quota"), 1)
        self.assertIn("org", notice.lower())
        body = issue_body(
            [WaitingRow(7, "t", "https://x/7", 60, False, "org quota: key limit exceeded")],
            now=NOW,
            notice=notice,
        )
        self.assertIn(notice, body)
        self.assertNotIn("Rerun failed checks", body)

    def test_the_landing_pass_reads_the_quota_notice_from_real_waiting_rows(self) -> None:
        # 0.70.64 read `row.reason`, which a WaitingRow does not have: every landing pass
        # with a waiting pull request crashed before the needs issue was published.
        rows = [
            WaitingRow(7, "t", "https://x/7", 60, False, "waiting on octo-owner"),
            WaitingRow(8, "u", "https://x/8", 60, False, "org quota: key limit exceeded"),
        ]
        self.assertIn("quota", rivet_remind.quota_notice_for(rows, []).lower())
        self.assertEqual(rivet_remind.quota_notice_for(rows[:1], []), "")
        held = [(9, "held", "org quota: HTTP 403 Key limit exceeded")]
        self.assertIn("quota", rivet_remind.quota_notice_for([], held).lower())
        self.assertEqual(rivet_remind.quota_notice_for([], []), "")


if __name__ == "__main__":
    unittest.main()
