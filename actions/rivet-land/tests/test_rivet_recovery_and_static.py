"""RIVET clears a recovered check-failure escalation and does not rerun static failures.

Two observed wastes:

1. A needs-a-decision comment that said a check failed stayed up after every
   check went green, including on later lander sweeps.
2. A job named as flaky was rerun even though the failing step was a
   deterministic static guard that cannot pass on rerun.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_queue  # noqa: E402
import rivet_remind  # noqa: E402
from rivet_queue import CheckRow, verdict  # noqa: E402
from rivet_remind import (  # noqa: E402
    CheckView,
    CommentView,
    Outcome,
    PullSnapshot,
    _apply_decision,
    configure,
    decide_pull,
    load_reminder_config,
    rerun_targets,
    sticky_body,
)
from test_rivet_queue import REQUIRED, config, make_queue, ok, pr, repo_gh, run  # noqa: E402

OWNER = "octo-owner"
NOW = datetime(2026, 12, 25, 21, 0, tzinfo=UTC)
CFG = None
MARKER = "<!-- rivet-needs-owner -->"

GREEN = (
    CheckView("Lint", "SUCCESS", "https://github.com/o/r/actions/runs/1/job/1", "1"),
    CheckView("Unit Tests", "SUCCESS", "https://github.com/o/r/actions/runs/1/job/2", "2"),
)
RED_UNIT = (
    CheckView("Lint", "SUCCESS", "https://github.com/o/r/actions/runs/1/job/1", "1"),
    CheckView(
        "Backend unit tests",
        "FAILURE",
        "https://github.com/o/r/actions/runs/50/job/9",
        "50",
        failed_steps=("Run pytest",),
    ),
)
RED_STATIC_STEP = (
    CheckView("Lint", "SUCCESS", "https://github.com/o/r/actions/runs/1/job/1", "1"),
    CheckView(
        "Backend unit tests",
        "FAILURE",
        "https://github.com/o/r/actions/runs/50/job/9",
        "50",
        failed_steps=("Static route guards (always run, BLOCKING)",),
    ),
)


def setUpModule() -> None:
    global CFG
    text = (ACTION / "release-lander.example.toml").read_text()
    text = text.replace(
        "rerun_check_names = []",
        'rerun_check_names = ["PR batching check", "Backend unit tests"]',
    )
    path = Path(tempfile.mkdtemp()) / "release-lander.toml"
    path.write_text(text)
    CFG = load_reminder_config(path, OWNER)
    configure(owner=CFG.assignee, issue_title=CFG.issue_title, marker=CFG.sticky_marker)


def _comment(body: str) -> CommentView:
    return CommentView(body=body, author="github-actions[bot]", created_at=NOW, comment_id=7)


def _pull(**kwargs) -> PullSnapshot:
    base = dict(
        number=42,
        title="chat evaluation covers a missing plan",
        body="A regression case for an empty plan.",
        url="https://github.com/o/r/pull/42",
        labels=("rivet:waiting",),
        files=("tests/test_plan.py",),
        created_at=NOW - timedelta(hours=2),
        head_sha="abc123",
        author="contributor",
        checks=GREEN,
        comments=(),
    )
    base.update(kwargs)
    return PullSnapshot(**base)


def _failed_check_sticky() -> str:
    return sticky_body(
        pull=_pull(checks=RED_UNIT, labels=()),
        reason="a check failed and no mechanical repair is known: a person reads its log",
        now=NOW - timedelta(minutes=40),
        state={},
        urgent=False,
        rerunning=(),
    )


class StaleEscalationClearsWhenChecksRecoverTest(unittest.TestCase):
    """A check-failure needs comment must not linger after CI recovers."""

    def test_green_checks_clear_a_stale_check_failure_comment(self) -> None:
        sticky = _failed_check_sticky()
        self.assertIn("Rerun failed checks", sticky)
        decision = decide_pull(
            pull=_pull(checks=GREEN, comments=(_comment(sticky),)),
            outcome=Outcome("landed", ""),
            now=NOW,
            config=CFG,
        )
        body = decision.sticky or ""
        self.assertTrue(body, "the stale needs comment must be updated, not left as-is")
        self.assertIn(MARKER, body)
        self.assertNotIn("Rerun failed checks", body)
        self.assertNotIn("a check failed", body.lower())
        self.assertNotIn("needs a decision", body.lower())
        self.assertFalse(decision.escalate)
        self.assertEqual(decision.rerun_run_ids, ())
        self.assertIn(CFG.waiting_label, decision.remove_labels)
        self.assertNotIn("\u2014", body)

    def test_green_checks_clear_even_if_the_outcome_still_names_the_old_failure(self) -> None:
        sticky = _failed_check_sticky()
        decision = decide_pull(
            pull=_pull(checks=GREEN, comments=(_comment(sticky),)),
            outcome=Outcome(
                "escalated",
                "a check failed and no mechanical repair is known: a person reads its log",
            ),
            now=NOW,
            config=CFG,
        )
        body = decision.sticky or ""
        self.assertTrue(body)
        self.assertNotIn("Rerun failed checks", body)
        self.assertFalse(decision.escalate)
        self.assertIn(CFG.waiting_label, decision.remove_labels)

    def test_recovered_checks_keep_a_genuine_human_review_hold(self) -> None:
        sticky = _failed_check_sticky()
        decision = decide_pull(
            pull=_pull(checks=GREEN, comments=(_comment(sticky),)),
            outcome=Outcome("escalated", "protected:security"),
            now=NOW,
            config=CFG,
        )
        body = decision.sticky or ""
        self.assertIn("protected:security", body)
        self.assertNotIn("a check failed", body.lower())
        self.assertNotIn("Rerun failed checks", body)
        self.assertIn("Approve", body)
        self.assertTrue(decision.escalate)
        self.assertNotIn(CFG.waiting_label, decision.remove_labels)

    def test_recovered_checks_keep_a_requested_reviewer_hold(self) -> None:
        sticky = _failed_check_sticky()
        decision = decide_pull(
            pull=_pull(checks=GREEN, comments=(_comment(sticky),)),
            outcome=Outcome("waiting", "waiting on octo-owner"),
            now=NOW,
            config=CFG,
        )
        body = decision.sticky or ""
        self.assertIn("waiting on octo-owner", body)
        self.assertNotIn("a check failed", body.lower())
        self.assertIn("Approve and merge", body)
        self.assertTrue(decision.escalate)

    def test_a_human_hold_on_green_checks_is_not_cleared(self) -> None:
        first = decide_pull(
            pull=_pull(checks=GREEN, labels=()),
            outcome=Outcome("escalated", "human_route"),
            now=NOW,
            config=CFG,
        )
        again = decide_pull(
            pull=_pull(
                checks=GREEN,
                comments=(_comment(first.sticky or ""),),
            ),
            outcome=Outcome("escalated", "human_route"),
            now=NOW + timedelta(minutes=20),
            config=CFG,
        )
        body = again.sticky or ""
        self.assertIn("it changes a protected path, so an owner approves it", body)
        self.assertIn("Approve and merge", body)
        self.assertTrue(again.escalate)
        self.assertNotIn("no longer blocked", body.lower())

    def test_checks_still_running_do_not_clear_the_failure_comment(self) -> None:
        sticky = _failed_check_sticky()
        running = (
            CheckView("Lint", "SUCCESS", "https://github.com/o/r/actions/runs/1/job/1", "1"),
            CheckView("Unit Tests", "", "https://github.com/o/r/actions/runs/1/job/2", "2"),
        )
        decision = decide_pull(
            pull=_pull(checks=running, comments=(_comment(sticky),)),
            outcome=Outcome("escalated", "checks not green"),
            now=NOW,
            config=CFG,
        )
        self.assertIn("Rerun failed checks", decision.sticky or "")
        self.assertTrue(decision.escalate)

    def test_an_approval_notice_stays_while_checks_run(self) -> None:
        asked = decide_pull(
            pull=_pull(checks=GREEN, labels=()),
            outcome=Outcome("escalated", "protected:security"),
            now=NOW - timedelta(hours=1),
            config=CFG,
        )
        running = (CheckView("Unit Tests", "", "https://github.com/o/r/actions/runs/1/job/2", "2"),)
        decision = decide_pull(
            pull=_pull(checks=running, comments=(_comment(asked.sticky or ""),)),
            outcome=Outcome("waiting", "checks still running"),
            now=NOW,
            config=CFG,
        )
        self.assertIsNone(decision.sticky, "nothing is known to have cleared yet")

    def test_a_cleared_approval_notice_does_not_say_a_check_failed(self) -> None:
        asked = decide_pull(
            pull=_pull(checks=GREEN, labels=()),
            outcome=Outcome("escalated", "protected:security"),
            now=NOW - timedelta(hours=1),
            config=CFG,
        )
        decision = decide_pull(
            pull=_pull(checks=GREEN, comments=(_comment(asked.sticky or ""),)),
            outcome=Outcome("waiting", "queued"),
            now=NOW,
            config=CFG,
        )
        self.assertIn("Nothing is waiting on you", decision.sticky or "")
        self.assertNotIn("check failure", decision.sticky or "")

    def test_a_new_hold_after_a_cleared_one_starts_its_own_clock(self) -> None:
        old = sticky_body(
            pull=_pull(checks=RED_UNIT, labels=()),
            reason="checks not green",
            now=NOW - timedelta(days=5),
            state={"reran": ["Backend unit tests"]},
            urgent=False,
            rerunning=(),
        )
        cleared = decide_pull(
            pull=_pull(checks=GREEN, comments=(_comment(old),)),
            outcome=Outcome("landed", ""),
            now=NOW - timedelta(days=4),
            config=CFG,
        )
        held = decide_pull(
            pull=_pull(checks=GREEN, comments=(_comment(cleared.sticky or ""),)),
            outcome=Outcome("escalated", "protected:security"),
            now=NOW,
            config=CFG,
        )
        self.assertIsNone(held.fresh, "a hold that just began is not overdue")
        state = rivet_remind.parse_state(held.sticky or "")
        self.assertEqual(state["waiting_since"], NOW.isoformat())
        self.assertEqual(state["reran"], ["Backend unit tests"], "one rerun per pull request still holds")

    def test_apply_decision_updates_the_existing_needs_comment_in_place(self) -> None:
        sticky = _failed_check_sticky()
        recovered = decide_pull(
            pull=_pull(checks=GREEN, comments=(_comment(sticky),)),
            outcome=Outcome("landed", ""),
            now=NOW,
            config=CFG,
        )
        calls: list[list[str]] = []

        def client(args: list[str]):
            calls.append(list(args))
            if args[:1] == ["api"] and any("comments?per_page" in part for part in args):
                return rivet_remind.Cmd(
                    0,
                    json.dumps([{"id": 7, "body": sticky, "user": {"login": "bot"}}]),
                    "",
                )
            return rivet_remind.Cmd(0, "{}", "")

        _apply_decision(client, "o/r", _pull(checks=GREEN), recovered, CFG)
        patched = [c for c in calls if "PATCH" in c and any("/comments/7" in part for part in c)]
        self.assertTrue(patched, calls)
        self.assertTrue(
            any(CFG.waiting_label in part for c in calls for part in c),
            "stale rivet:waiting must be removed when the failure cleared",
        )


class DeterministicStaticFailuresAreNotRerunTest(unittest.TestCase):
    """A static, lint, or ratchet failure cannot pass on rerun."""

    def test_static_step_inside_a_flaky_named_job_is_not_rerun(self) -> None:
        picked = rerun_targets(RED_STATIC_STEP, CFG.rerun_check_names, already=set())
        self.assertEqual(picked, [])

    def test_a_real_unit_failure_in_the_same_job_is_still_rerun(self) -> None:
        picked = rerun_targets(RED_UNIT, CFG.rerun_check_names, already=set())
        self.assertEqual([item.name for item in picked], ["Backend unit tests"])

    def test_named_static_jobs_are_not_rerun_even_when_listed_as_flaky(self) -> None:
        for name in (
            "ruff",
            "mypy",
            "eslint",
            "prettier",
            "pre-commit",
            "semgrep",
            "gitleaks",
            "Lint",
            "name guard",
            "security ratchet",
        ):
            checks = (
                CheckView(
                    name,
                    "FAILURE",
                    "https://github.com/o/r/actions/runs/8/job/3",
                    "8",
                ),
            )
            picked = rerun_targets(checks, (name, "Backend unit tests"), already=set())
            self.assertEqual(picked, [], name)

    def test_decide_pull_escalates_a_static_step_without_spending_a_rerun(self) -> None:
        decision = decide_pull(
            pull=_pull(checks=RED_STATIC_STEP, labels=()),
            outcome=Outcome("escalated", "checks not green"),
            now=NOW,
            config=CFG,
        )
        self.assertEqual(decision.rerun_run_ids, ())
        self.assertTrue(decision.escalate)
        self.assertIn("Rerun failed checks", decision.sticky or "")

    def test_decide_pull_still_reruns_a_flaky_unit_failure_once(self) -> None:
        decision = decide_pull(
            pull=_pull(checks=RED_UNIT, labels=()),
            outcome=Outcome("escalated", "checks not green"),
            now=NOW,
            config=CFG,
        )
        self.assertEqual(decision.rerun_run_ids, ("50",))
        self.assertFalse(decision.escalate)

    def test_classifier_names_the_static_families(self) -> None:
        self.assertTrue(
            rivet_queue.deterministic_static(
                "Backend unit tests",
                ("Static route guards (always run, BLOCKING)",),
            )
        )
        self.assertTrue(rivet_queue.deterministic_static("ruff", ()))
        self.assertFalse(rivet_queue.deterministic_static("Backend unit tests", ("Run pytest",)))
        self.assertFalse(rivet_queue.deterministic_static("vitest", ()))

    def test_queue_does_not_retry_a_flaky_job_whose_static_step_failed(self) -> None:
        rows = [
            CheckRow(
                "Backend unit tests",
                "fail",
                "FAILURE",
                "9",
                "2026-12-25T20:00:00Z",
                failed_steps=("Static route guards (always run, BLOCKING)",),
            ),
            CheckRow("PR batching check", "pass", "SUCCESS", "8", "2026-12-25T20:00:00Z"),
        ]
        found = verdict(rows, REQUIRED, config(), lambda _: 1)
        self.assertEqual(found.state, "red")
        self.assertEqual(found.retry, ())

    def test_queue_still_retries_a_flaky_job_whose_unit_step_failed(self) -> None:
        rows = [
            CheckRow(
                "Backend unit tests",
                "fail",
                "FAILURE",
                "9",
                "2026-12-25T20:00:00Z",
                failed_steps=("Run pytest",),
            ),
            CheckRow("PR batching check", "pass", "SUCCESS", "8", "2026-12-25T20:00:00Z"),
        ]
        found = verdict(rows, REQUIRED, config(), lambda _: 1)
        self.assertEqual(found.state, "retry")

    def test_queue_still_retries_cancelled_and_timed_out_infra(self) -> None:
        cancelled = rivet_queue.check_rows(
            [run("Backend unit tests", "CANCELLED", run_id=9), run("PR batching check")]
        )
        self.assertEqual(verdict(cancelled, REQUIRED, config(), lambda _: 1).state, "retry")
        timed = rivet_queue.check_rows(
            [run("Lint", "TIMED_OUT", run_id=9), run("PR batching check"), run("Backend unit tests")]
        )
        # Lint is required here only if listed; TIMED_OUT is infra on a counted check.
        counted = verdict(
            timed,
            ("Lint", "PR batching check", "Backend unit tests"),
            config(),
            lambda _: 1,
        )
        self.assertEqual(counted.state, "retry")

    def test_read_one_fills_failed_steps_from_the_job(self) -> None:
        view = {
            "number": 42,
            "title": "t",
            "body": "",
            "url": "https://github.com/o/r/pull/42",
            "labels": [],
            "files": [],
            "createdAt": "2026-12-25T20:00:00Z",
            "headRefOid": "abc123",
            "author": {"login": "contributor"},
            "statusCheckRollup": [
                {
                    "name": "Backend unit tests",
                    "conclusion": "FAILURE",
                    "detailsUrl": "https://github.com/o/r/actions/runs/50/job/9",
                }
            ],
            "comments": [],
        }

        def client(args: list[str]):
            joined = " ".join(args)
            if joined.startswith("pr view"):
                return rivet_remind.Cmd(0, json.dumps(view), "")
            if "actions/jobs/9" in joined:
                return rivet_remind.Cmd(
                    0,
                    json.dumps(
                        {
                            "steps": [
                                {"name": "Static route guards (always run, BLOCKING)", "conclusion": "failure"},
                                {"name": "Run pytest", "conclusion": "skipped"},
                            ]
                        }
                    ),
                    "",
                )
            return rivet_remind.Cmd(1, "", f"no route for {joined}")

        snap = rivet_remind._read_one(client, "o/r", 42, CFG.rerun_check_names)
        self.assertEqual(
            snap.checks[0].failed_steps,
            ("Static route guards (always run, BLOCKING)",),
        )
        picked = rerun_targets(snap.checks, CFG.rerun_check_names, already=set())
        self.assertEqual(picked, [])

    def test_a_failure_rivet_would_never_rerun_costs_no_extra_read(self) -> None:
        checks = (CheckView("vitest", "FAILURE", "https://github.com/o/r/actions/runs/50/job/9", "50"),)

        def client(args: list[str]):
            raise AssertionError(f"read {args}")

        self.assertEqual(
            rivet_remind._attach_failed_steps(client, "o/r", checks, CFG.rerun_check_names), checks
        )

    def test_main_does_not_rerun_a_flaky_job_whose_static_step_failed(self) -> None:
        from test_rivet_queue import rest_run

        gh = repo_gh(
            [pr(1)],
            main_runs=[rest_run("Backend unit tests", "failure", run_id=600)],
        )
        gh.add(
            r"^api repos/octo/widgets/actions/jobs/6001$",
            ok(
                {
                    "steps": [
                        {
                            "name": "Static route guards (always run, BLOCKING)",
                            "conclusion": "failure",
                        }
                    ]
                }
            ),
        )
        gh.add(r"^api repos/octo/widgets/actions/runs/600 --jq \.run_attempt", ok("1"))
        gh.add(r"^run rerun 600 --repo octo/widgets --failed", ok())
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertEqual(gh.ran(r"^run rerun 600"), [])
        self.assertEqual(queue.main.state, "red")

    def test_cancelled_static_check_is_still_eligible_for_the_cancelled_rerun(self) -> None:
        checks = (
            CheckView("Lint", "CANCELLED", "https://github.com/o/r/actions/runs/11/job/1", "11"),
        )
        from rivet_remind import cancelled_targets

        picked = cancelled_targets(checks, {"Lint"}, {}, "abc123")
        self.assertEqual([item.name for item in picked], ["Lint"])


if __name__ == "__main__":
    unittest.main()
