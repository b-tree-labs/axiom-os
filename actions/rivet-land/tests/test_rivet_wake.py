"""A workflow_run wake-up that cannot land anything skips the heavy path.

Acceptance:
  WK-1 Only workflow_run can skip. schedule, dispatch, pull_request, review and
       comment always proceed.
  WK-2 A successful check completion on a pull request whose counted checks are
       still pending skips: nothing can land yet, and a later completion wakes
       RIVET again.
  WK-3 A successful completion that leaves a ready pull request with every
       counted check green proceeds, so landing is not delayed.
  WK-4 Failure, cancellation, timed_out and a completion on the default branch
       (main's own CI) always proceed.
  WK-5 Drafts and hold labels are not landable; if every open pull request is
       held, a successful pull-request check completion skips.
  WK-6 Kill switch on: a workflow_run skips the heavy path (landing cannot
       happen; the schedule still reports).
  WK-7 Any doubt (API error, unreadable rollup, missing token) proceeds.
  WK-8 Combined check jobs: land-checks naming the one combined job is enough;
       a pending combined check skips, a green one proceeds.
  WK-9 The skip happens before Python setup and the package install.
  WK-10 A pull request RIVET already judged on this head, that waits on the owner, and on
       which nothing happened since, does not start a pass: the answer would be the same.
       An approval, a comment, a push, a later check or a missing time proceeds.
  WK-11 While main's counted checks run, a green pull request does not start a pass: the
       queue lands nothing then. Main's end does. Main green, red, unread or without a
       counted check proceeds, and so does a repo with the queue off.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ACTION_DIR = Path(__file__).resolve().parents[1]
ACTION = yaml.safe_load((ACTION_DIR / "action.yml").read_text(encoding="utf-8"))
STEPS = ACTION["runs"]["steps"]
SCRIPT = ACTION_DIR / "scripts" / "rivet_wake.py"
NAMES = [step.get("name") for step in STEPS]

FAKE_GH = r"""#!/bin/bash
echo "$*" >> "$FAKE_GH_LOG"
if [ "${FAKE_RC:-0}" != "0" ]; then echo "gh: HTTP 502" >&2; exit "$FAKE_RC"; fi
joined="$*"
case "$joined" in
  *"api graphql"*) printf '%s' "$FAKE_GQL" ;;
  *"commits/mainsha/check-runs"*) if [ -n "${FAKE_MAIN:-}" ]; then printf '%s' "$FAKE_MAIN"; else echo "gh: HTTP 502" >&2; exit 1; fi ;;
  *"rules/branches"*|*"protection"*) printf '%s' "${FAKE_REQUIRED:-[]}" ;;
  *"repos/"*"/pulls?"*|*"pr list"*) printf '%s' "${FAKE_PRS:-[]}" ;;
  *)
    if [ -n "${FAKE_DEFAULT:-}" ]; then printf '%s' "$FAKE_DEFAULT"; else echo "unexpected: $joined" >&2; exit 99; fi
    ;;
esac
"""


def check(name: str, *, status: str = "COMPLETED", conclusion: str | None = "SUCCESS") -> dict:
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "startedAt": "2026-12-18T10:00:00Z",
    }


def pr_node(
    number: int = 7,
    *,
    draft: bool = False,
    labels: list[str] | None = None,
    checks: list[dict] | None = None,
) -> dict:
    return {
        "number": number,
        "isDraft": draft,
        "headRefOid": f"sha{number}",
        "labels": {"nodes": [{"name": name} for name in (labels or [])]},
        "commits": {
            "nodes": [{"commit": {"statusCheckRollup": {"contexts": {"nodes": checks or []}}}}]
        },
    }


def gql(prs: list[dict], *, default: str = "main") -> str:
    return json.dumps(
        {
            "data": {
                "repository": {
                    "defaultBranchRef": {"name": default, "target": {"oid": "mainsha"}},
                    "pullRequests": {
                        "totalCount": len(prs),
                        "pageInfo": {"hasNextPage": False},
                        "nodes": prs,
                    },
                }
            }
        }
    )


def run_wake(
    *,
    event: str = "workflow_run",
    conclusion: str = "success",
    head_branch: str = "feat/x",
    trigger_event: str = "pull_request",
    payload: str | None = None,
    land_checks: str = "Backend unit tests\nFrontend",
    kill: str = "",
    rc: int = 0,
    required: str = '["Backend unit tests"]',
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    payload = gql([pr_node(checks=[check("Backend unit tests"), check("Frontend")])]) if payload is None else payload
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "gh"
        fake.write_text(FAKE_GH, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        out_file = root / "out"
        summary = root / "summary"
        log = root / "calls"
        for path in (out_file, summary, log):
            path.write_text("", encoding="utf-8")
        env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "IDLE_READ_TOKEN": "t",
            "REPO": "octo/widgets",
            "EVENT_NAME": event,
            "GITHUB_OUTPUT": str(out_file),
            "GITHUB_STEP_SUMMARY": str(summary),
            "FAKE_GH_LOG": str(log),
            "FAKE_GQL": payload,
            "FAKE_RC": str(rc),
            "FAKE_REQUIRED": required,
            "WAKE_CONCLUSION": conclusion,
            "WAKE_HEAD_BRANCH": head_branch,
            "WAKE_TRIGGER_EVENT": trigger_event,
            "WAKE_LAND_CHECKS": land_checks,
            "WAKE_IGNORE_CHECKS": "Advisor smoke",
            "WAKE_KILL": kill,
            "WAKE_HOLD_LABELS": "do-not-merge\nhold",
            "WAKE_CONFIG": str(root / "missing.toml"),
        }
        env.update(extra or {})
        proc = subprocess.run(
            ["python3", str(SCRIPT)], env=env, capture_output=True, text=True, check=False
        )
        outputs = dict(
            line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines() if "=" in line
        )
        outputs["_text"] = proc.stdout + proc.stderr
        outputs["_rc"] = str(proc.returncode)
        outputs["_summary"] = summary.read_text(encoding="utf-8")
        outputs["_calls"] = log.read_text(encoding="utf-8")
        return outputs


class WakeDecision(unittest.TestCase):
    def test_wk1_only_workflow_run_can_skip(self) -> None:
        for event in ("schedule", "workflow_dispatch", "pull_request", "issue_comment", "pull_request_review"):
            out = run_wake(event=event)
            self.assertEqual(out.get("proceed"), "true", event)
            self.assertEqual(out["_calls"], "", event)
            self.assertEqual(out["_rc"], "0", event)

    def test_wk2_pending_counted_checks_skip(self) -> None:
        pending = gql([
            pr_node(checks=[
                check("Backend unit tests", status="IN_PROGRESS", conclusion=None),
                check("Frontend"),
            ])
        ])
        out = run_wake(payload=pending)
        self.assertEqual(out.get("proceed"), "false")
        self.assertEqual(out["_rc"], "0")
        self.assertIn("pending", (out.get("reason") or out["_text"]).lower())

    def test_wk3_all_counted_green_proceeds(self) -> None:
        out = run_wake()
        self.assertEqual(out.get("proceed"), "true")

    def test_wk4_failure_cancel_and_main_always_proceed(self) -> None:
        pending = gql([
            pr_node(checks=[check("Backend unit tests", status="IN_PROGRESS", conclusion=None)])
        ])
        for conclusion in ("failure", "cancelled", "timed_out", "startup_failure"):
            out = run_wake(payload=pending, conclusion=conclusion)
            self.assertEqual(out.get("proceed"), "true", conclusion)
        out = run_wake(payload=pending, head_branch="main", trigger_event="push")
        self.assertEqual(out.get("proceed"), "true", "main CI completion")

    def test_wk5_held_and_draft_only_skips_on_success(self) -> None:
        held = gql([
            pr_node(1, draft=True, checks=[check("Backend unit tests")]),
            pr_node(2, labels=["do-not-merge"], checks=[check("Backend unit tests")]),
        ])
        out = run_wake(payload=held)
        self.assertEqual(out.get("proceed"), "false")

    def test_wk6_kill_switch_skips_workflow_run(self) -> None:
        out = run_wake(kill="1")
        self.assertEqual(out.get("proceed"), "false")
        self.assertIn("kill", (out.get("reason") or out["_text"]).lower())

    def test_wk7_doubt_proceeds(self) -> None:
        out = run_wake(rc=1, payload="")
        self.assertEqual(out.get("proceed"), "true")
        self.assertEqual(out["_rc"], "0")
        out = run_wake(payload="not-json")
        self.assertEqual(out.get("proceed"), "true")
        out = run_wake(extra={"IDLE_READ_TOKEN": "", "GH_TOKEN": ""})
        self.assertEqual(out.get("proceed"), "true")

    def test_wk8_a_combined_check_job_is_enough(self) -> None:
        pending = gql([
            pr_node(checks=[check("PR checks", status="IN_PROGRESS", conclusion=None)])
        ])
        green = gql([pr_node(checks=[check("PR checks")])])
        self.assertEqual(
            run_wake(payload=pending, land_checks="PR checks", required="[]").get("proceed"),
            "false",
        )
        self.assertEqual(
            run_wake(payload=green, land_checks="PR checks", required="[]").get("proceed"),
            "true",
        )

    def test_wk2_an_uncounted_pending_check_does_not_skip_a_green_pull_request(self) -> None:
        payload = gql([
            pr_node(checks=[
                check("Backend unit tests"),
                check("Frontend"),
                check("Docs freshness", status="IN_PROGRESS", conclusion=None),
            ])
        ])
        self.assertEqual(run_wake(payload=payload).get("proceed"), "true")


def settled(state: str = "SUCCESS", **changes: object) -> dict:
    """A pull request RIVET judged at 10:06, after its checks, and labelled as waiting."""
    node = pr_node(labels=["rivet:waiting"], checks=[
        {**check("Backend unit tests", conclusion=state), "completedAt": "2026-12-18T10:05:00Z"},
        {**check("Frontend"), "completedAt": "2026-12-18T10:04:00Z"},
        {**check("Rivet", conclusion="NEUTRAL"), "completedAt": "2026-12-18T10:06:00Z"},
    ])
    node.update(updatedAt="2026-12-18T10:06:02Z", reviewDecision="REVIEW_REQUIRED")
    node.update(changes)
    return node


class SettledPullRequests(unittest.TestCase):
    def proceeds(self, *nodes: dict, **kwargs: object) -> bool:
        return run_wake(payload=gql(list(nodes)), **kwargs).get("proceed") == "true"

    def test_wk10_a_judged_pull_request_waiting_on_the_owner_skips(self) -> None:
        self.assertFalse(self.proceeds(settled()))
        self.assertFalse(self.proceeds(settled("FAILURE")))
        pending = pr_node(9, checks=[check("Backend unit tests", status="IN_PROGRESS", conclusion=None)])
        self.assertFalse(self.proceeds(settled(), pending))

    def test_wk10_another_ready_pull_request_still_proceeds(self) -> None:
        ready = pr_node(8, checks=[check("Backend unit tests"), check("Frontend")])
        self.assertTrue(self.proceeds(settled(), ready))

    def test_wk10_anything_since_proceeds(self) -> None:
        self.assertTrue(self.proceeds(settled(updatedAt="2026-12-18T10:30:00Z")), "comment or push")
        self.assertTrue(self.proceeds(settled(reviewDecision="APPROVED")), "approving review")
        labels = {"nodes": [{"name": "rivet:waiting"}, {"name": "approved-by-owner"}]}
        self.assertTrue(self.proceeds(settled(labels=labels)), "approval label")

    def test_wk10_a_check_that_finished_after_the_judgement_proceeds(self) -> None:
        node = settled()
        rows = node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]
        rows[1]["completedAt"] = "2026-12-18T10:07:00Z"
        self.assertTrue(self.proceeds(node))

    def test_wk10_a_later_check_that_does_not_count_changes_nothing(self) -> None:
        node = settled()
        rows = node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]
        for name in ("rivet", "Docs freshness"):  # RIVET's own job ends after its verdict
            rows.append({**check(name), "completedAt": "2026-12-18T10:09:00Z"})
        self.assertFalse(self.proceeds(node))
        # Where no check is named, the lander waits for all of them, so any later one counts.
        self.assertTrue(self.proceeds(node, land_checks="Nothing here", required="[]"))

    def test_wk10_doubt_proceeds(self) -> None:
        self.assertTrue(self.proceeds(settled(labels={"nodes": []})), "not marked as waiting")
        self.assertTrue(self.proceeds(settled(updatedAt=None)), "no updated time")
        for drop in ("judgement", "time"):
            node = settled()
            rows = node["commits"]["nodes"][0]["commit"]["statusCheckRollup"]["contexts"]["nodes"]
            if drop == "judgement":
                rows.pop()
            else:
                rows[0].pop("completedAt")
            self.assertTrue(self.proceeds(node), drop)

    def test_wk10_main_and_the_schedule_always_look_again(self) -> None:
        self.assertTrue(self.proceeds(settled(), head_branch="main", trigger_event="push"))
        self.assertTrue(self.proceeds(settled(), event="schedule"))


def main_runs(*runs: tuple[str, str, str | None], total: int | None = None) -> dict[str, str]:
    rows = [
        {"name": n, "status": s, "conclusion": c, "started_at": "2026-12-18T10:00:00Z"} for n, s, c in runs
    ]
    return {"FAKE_MAIN": json.dumps({"total_count": len(rows) if total is None else total, "check_runs": rows})}


class MainIsBusy(unittest.TestCase):
    BUSY = main_runs(("Backend unit tests", "in_progress", None), ("Frontend", "completed", "success"))

    def test_wk11_green_waits_for_main_without_a_pass(self) -> None:
        out = run_wake(extra=self.BUSY)
        self.assertEqual(out.get("proceed"), "false")
        self.assertIn("main", out["reason"])

    def test_wk11_mains_end_starts_the_pass(self) -> None:
        out = run_wake(extra=self.BUSY, head_branch="main", trigger_event="push")
        self.assertEqual(out.get("proceed"), "true")

    def test_wk11_anything_but_running_proceeds(self) -> None:
        for name, runs in {
            "green": main_runs(("Backend unit tests", "completed", "success")),
            "red": main_runs(("Backend unit tests", "completed", "failure")),
            "only an uncounted check runs": main_runs(("Docs", "in_progress", None)),
            "red while another still runs": main_runs(
                ("Backend unit tests", "completed", "failure"), ("Frontend", "in_progress", None)
            ),
            "no check yet": main_runs(),
            "more than one page": main_runs(("Backend unit tests", "in_progress", None), total=140),
            "unread": {},
        }.items():
            self.assertEqual(run_wake(extra=runs).get("proceed"), "true", name)

    def test_wk11_with_the_queue_off_nothing_waits_for_main(self) -> None:
        self.assertEqual(run_wake(extra={**self.BUSY, "WAKE_BATCH_SIZE": "0"}).get("proceed"), "true")

    def test_wk11_a_red_pull_request_still_starts_a_pass(self) -> None:
        red = gql([pr_node(checks=[check("Backend unit tests", conclusion="FAILURE"), check("Frontend")])])
        self.assertEqual(run_wake(payload=red, extra=self.BUSY).get("proceed"), "true")


class WakeWiring(unittest.TestCase):
    def test_wk9_the_wake_step_runs_before_python_and_install(self) -> None:
        self.assertIn("Wake only when a landing is possible", NAMES)
        wake = NAMES.index("Wake only when a landing is possible")
        self.assertGreater(wake, NAMES.index("Is there any work"))
        self.assertLess(wake, NAMES.index("Set up Python"))
        self.assertLess(wake, NAMES.index("Install axiom-os-lm"))
        step = next(s for s in STEPS if s.get("name") == "Wake only when a landing is possible")
        self.assertEqual(step.get("id"), "wake")
        self.assertIs(step.get("continue-on-error"), True)
        self.assertIn("steps.idle.outputs.idle != 'true'", step["if"])
        self.assertIn("rivet_wake.py", step["run"])
        self.assertNotIn("GH_TOKEN", step.get("env") or {})

    def test_wk9_later_heavy_steps_skip_when_wake_says_stop(self) -> None:
        gate = "steps.wake.outputs.proceed != 'false'"
        for name in ("Set up Python", "Install axiom-os-lm", "RIVET land"):
            step = next(s for s in STEPS if s.get("name") == name)
            condition = " ".join(str(step.get("if", "")).split())
            self.assertIn(gate, condition, name)

    def test_wk9_the_skip_line_is_honest(self) -> None:
        step = next(s for s in STEPS if s.get("name") == "Say no landing is possible yet")
        self.assertIn("steps.wake.outputs.proceed == 'false'", step["if"])
        self.assertIn("GITHUB_STEP_SUMMARY", step["run"])


if __name__ == "__main__":
    unittest.main()


def test_the_branch_names_the_required_checks_when_protection_is_refused(monkeypatch):
    import rivet_wake

    answers = {
        "repos/o/r/branches/main": {"protection": {"enabled": True, "required_status_checks": {"contexts": ["test"]}}},
        "repos/o/r/rules/branches/main": [],
    }
    monkeypatch.setattr(rivet_wake, "_json", lambda args: answers.get(args[1]))
    assert rivet_wake._required("o/r", "main") == ("test",)
    answers["repos/o/r/branches/main"] = {"name": "main"}
    answers.pop("repos/o/r/rules/branches/main")
    assert rivet_wake._required("o/r", "main") is None
