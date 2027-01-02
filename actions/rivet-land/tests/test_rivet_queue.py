"""RIVET's landing queue: what may land in this pass, in what order, and why not.

Acceptance:
  QU-1  Stacked pull requests never land into a branch that is not the default branch. A child
        whose parent is open waits and names the parent. A child whose parent merged is
        retargeted to the parent's base and brought up to date with it (no force push). A
        child whose parent closed unmerged, or whose base has no pull request, is held.
  QU-2  After every merge the merge commit is checked to be on the default branch; one that
        is not raises an alarm the run reports.
  QU-3  Main gate: main's counted checks running (or not started on a fresh head) means no
        landing and says so; red pauses landing, names the failing checks and the first red
        commit; green, no counted run, or an unreadable main lands as before.
  QU-4  Batching: at most ``batch_size`` pull requests land in one pass, oldest first; the
        rest are queued for the next batch with a reason.
  QU-5  Which checks count: the base's required checks and the configured real code checks.
        Ignored checks and RIVET's own never count. A failing or running counted check keeps
        a pull request out; anything else does not.
  QU-6  A counted check that failed as infrastructure (cancelled, timed out, startup failure)
        or that is named flaky is rerun once (run attempt 1) before the pull request or main
        is declared red. Required checks on a pull request are left to tier 0.
  QU-7  A ready, green, unheld pull request whose branch is behind the default branch and
        whose base is older than ``update_behind_hours`` is updated through the update-branch
        API pinned to its head; never more than ``update_per_pass`` a pass; forks are skipped.
  QU-8  Drafts and pull requests labelled hold or do-not-merge never land, read fresh just
        before the merge so a label added mid-run still counts.
  QU-9  Every open pull request RIVET is not landing gets its reason as the RIVET check
        summary (posted only when it changed) and a row in the job summary.
  QU-10 The caller configures the lists and limits: action inputs override ``[queue]`` in the
        config, which overrides the defaults.
  QU-12 With main red, a pull request labelled ``fixes-main`` may land, alone.
  QU-13 A merge GitHub refused because a check is still pending, or a queue reason, is a wait
        and not a decision for the owner.
"""

from __future__ import annotations

import json
import re
import sys
import unittest
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))

import rivet_queue  # noqa: E402
import rivet_remind  # noqa: E402
from rivet_queue import (  # noqa: E402
    QUEUE_TAG,
    Queue,
    QueueConfig,
    check_rows,
    counts,
    held_reason,
    load_queue_config,
    queue_outcome,
    stack_plan,
    verdict,
)

NOW = datetime(2026, 12, 14, 15, 0, tzinfo=UTC)
REPO = "octo/widgets"
REQUIRED = ("Backend unit tests", "PR batching check")


@dataclass(frozen=True)
class Cmd:
    returncode: int
    stdout: str
    stderr: str = ""


def ok(payload: object = "") -> Cmd:
    return Cmd(0, payload if isinstance(payload, str) else json.dumps(payload))


def fail(text: str = "boom") -> Cmd:
    return Cmd(1, "", text)


class FakeGh:
    """Answers gh argv by the first matching regex over the joined argv. Records every call."""

    def __init__(self, routes: list[tuple[str, object]] | None = None) -> None:
        self.routes = list(routes or [])
        self.calls: list[list[str]] = []

    def add(self, pattern: str, answer: object) -> None:
        self.routes.insert(0, (pattern, answer))

    def __call__(self, args: list[str]) -> Cmd:
        self.calls.append(list(args))
        joined = " ".join(args)
        for pattern, answer in self.routes:
            if re.search(pattern, joined):
                return answer(args) if callable(answer) else answer  # type: ignore[return-value]
        return fail(f"no route for {joined}")

    def ran(self, pattern: str) -> list[str]:
        return [" ".join(c) for c in self.calls if re.search(pattern, " ".join(c))]


def run(name: str, conclusion: str | None = "SUCCESS", *, status: str = "COMPLETED",
        run_id: int = 100, started: str = "2026-12-14T14:00:00Z") -> dict:
    return {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "startedAt": started,
        "detailsUrl": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{run_id}1",
    }


def rest_run(name: str, conclusion: str | None = "success", *, status: str = "completed",
             run_id: int = 500) -> dict:
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "started_at": "2026-12-14T14:00:00Z",
        "details_url": f"https://github.com/{REPO}/actions/runs/{run_id}/job/{run_id}1",
    }


GREEN = [run("Backend unit tests"), run("PR batching check"), run("Frontend"), run("vitest")]


def pr(number: int, **over: object) -> dict:
    row = {
        "number": number,
        "title": f"change {number}",
        "url": f"https://github.com/{REPO}/pull/{number}",
        "state": "OPEN",
        "isDraft": False,
        "baseRefName": "main",
        "headRefName": f"feat/{number}",
        "headRefOid": f"sha{number}",
        "labels": [],
        "mergeStateStatus": "CLEAN",
        "isCrossRepository": False,
        "statusCheckRollup": GREEN,
    }
    row.update(over)
    return row


def config(**over: object) -> QueueConfig:
    base = load_queue_config(
        {},
        {
            "RIVET_LAND_CHECKS": "Backend unit tests\nFrontend\nvitest\nui-tests\nPre-flight Lint",
            "RIVET_IGNORE_CHECKS": "Advisor smoke\nDependabot\nupdate-schema-docs",
        },
        flaky=("Backend unit tests",),
    )
    from dataclasses import replace

    return replace(base, **over)


def repo_gh(prs: list[dict], *, main_runs: list[dict] | None = None,
            main_date: str = "2026-12-14T12:00:00Z") -> FakeGh:
    gh = FakeGh()
    gh.add(r"^api repos/octo/widgets --jq \.default_branch$", ok("main\n"))
    gh.add(r"^api repos/octo/widgets/commits/main --jq", ok({"sha": "mainsha", "date": main_date}))
    gh.add(
        r"^api repos/octo/widgets/commits/mainsha/check-runs",
        ok(main_runs if main_runs is not None else [rest_run("Backend unit tests")]),
    )
    gh.add(r"^pr list --repo octo/widgets --state open", ok(prs))
    for row in prs:
        gh.add(rf"^pr view {row['number']} --repo octo/widgets --json number,", ok(row))
    gh.add(r"^api repos/octo/widgets/commits/[^/]+/check-runs\?check_name=", ok([]))
    gh.add(r"^api repos/octo/widgets/pulls/\d+/reviews", ok([]))
    gh.add(r"^api -X POST repos/octo/widgets/check-runs", ok({}))
    return gh


def make_queue(gh: FakeGh, cfg: QueueConfig | None = None, **kw: object) -> Queue:
    return Queue(
        gh,
        REPO,
        cfg or config(),
        now=NOW,
        required_reader=lambda base: REQUIRED if base == "main" else (),
        allowed=frozenset(kw.pop("allowed", {"merge", "rerun", "update_branch"})),  # type: ignore[arg-type]
        foreign_labels=tuple(kw.pop("foreign_labels", ("do-not-merge",))),  # type: ignore[arg-type]
        writes=bool(kw.pop("writes", True)),
    )


class ChecksThatCount(unittest.TestCase):
    """QU-5."""

    def test_qu5_required_and_configured_checks_count(self) -> None:
        cfg = config()
        self.assertTrue(counts("PR batching check", REQUIRED, cfg))
        self.assertTrue(counts("Frontend", REQUIRED, cfg))
        self.assertTrue(counts("Pre-flight Lint", REQUIRED, cfg))
        self.assertFalse(counts("Public site smoke", REQUIRED, cfg))

    def test_qu5_ignored_and_rivets_own_never_count(self) -> None:
        cfg = config()
        for name in ("Advisor smoke", "Dependabot", "update-schema-docs", "Rivet", "rivet",
                     "RIVET land"):
            self.assertFalse(counts(name, (*REQUIRED, name), cfg), name)

    def test_qu5_a_failing_uncounted_check_does_not_block(self) -> None:
        rows = check_rows([*GREEN, run("Advisor smoke", "FAILURE"), run("Public site smoke", "FAILURE")])
        self.assertEqual(verdict(rows, REQUIRED, config(), lambda _: 1).state, "green")

    def test_qu5_a_failing_or_running_counted_check_blocks(self) -> None:
        red = check_rows([*GREEN, run("ui-tests", "FAILURE", run_id=7)])
        found = verdict(red, REQUIRED, config(), lambda _: 2)
        self.assertEqual(found.state, "red")
        self.assertEqual([r.name for r in found.failing], ["ui-tests"])
        pending = check_rows([*GREEN, run("ui-tests", None, status="IN_PROGRESS")])
        self.assertEqual(verdict(pending, REQUIRED, config(), lambda _: 1).state, "pending")

    def test_qu5_the_latest_run_of_a_name_decides(self) -> None:
        rows = check_rows([
            run("Frontend", "FAILURE", started="2026-12-14T10:00:00Z"),
            run("Frontend", "SUCCESS", started="2026-12-14T11:00:00Z"),
        ])
        self.assertEqual([(r.name, r.state) for r in rows], [("Frontend", "pass")])

    def test_qu5_skipped_and_neutral_pass_and_status_contexts_are_read(self) -> None:
        rows = check_rows([
            run("Frontend", "SKIPPED"),
            {"__typename": "StatusContext", "context": "vitest", "state": "PENDING",
             "targetUrl": "", "startedAt": "2026-12-14T14:00:00Z"},
        ])
        states = {r.name: r.state for r in rows}
        self.assertEqual(states, {"Frontend": "pass", "vitest": "pending"})


def flow(name: str, conclusion: str | None, run_id: int, workflow: str, minute: int = 0) -> dict:
    status = "COMPLETED" if conclusion else "IN_PROGRESS"
    return {**run(name, conclusion, status=status, run_id=run_id,
                  started=f"2026-12-26T09:{37 + minute}:44Z"), "workflowName": workflow}


class SkippedAsDraft(unittest.TestCase):
    """A push five seconds before "ready for review": the push's run, still a draft, cancelled
    the ready run and skipped every job (seen live on 2026-12-26)."""

    #: As GitHub listed it: a job that waited for another is absent from the cancelled run.
    LIVE = [
        flow("Lint", "CANCELLED", 1, "Lint"), flow("Lint", "SKIPPED", 2, "Lint"),
        flow("Docs-only skip check", "CANCELLED", 3, "Unit"),
        flow("Docs-only skip check", "SKIPPED", 4, "Unit"), flow("Backend unit tests", "SKIPPED", 4, "Unit"),
    ]

    def states(self, rollup: list) -> dict:
        return {r.name: (r.state, r.run_id) for r in check_rows(rollup)}

    def test_the_cancelled_run_decides_and_is_run_again(self) -> None:
        for rollup in (self.LIVE, self.LIVE[::-1]):
            self.assertEqual(self.states(rollup), {
                "Lint": ("infra", "1"), "Docs-only skip check": ("infra", "3"),
                "Backend unit tests": ("infra", "3")})
        found = verdict(check_rows(self.LIVE), ["Lint", "Backend unit tests"], config(), lambda _: 1)
        self.assertEqual((found.state, {r.run_id for r in found.retry}), ("retry", {"1", "3"}))

    def test_after_the_rerun_its_results_decide(self) -> None:
        done = [{**row, "conclusion": "SUCCESS"} if row["conclusion"] == "CANCELLED" else row for row in self.LIVE]
        done.append(flow("Backend unit tests", "FAILURE", 3, "Unit"))
        self.assertEqual({n: s for n, (s, _) in self.states(done).items()},
                         {"Lint": "pass", "Docs-only skip check": "pass", "Backend unit tests": "fail"})
        going = [flow("Docs-only skip check", None, 3, "Unit"), *self.LIVE[3:]]
        self.assertEqual(self.states(going)["Backend unit tests"][0], "pending")

    def test_a_failure_is_not_hidden_and_a_pass_is_kept(self) -> None:
        self.assertEqual(self.states([flow("Lint", "FAILURE", 1, "Lint"), flow("Lint", "SKIPPED", 2, "Lint")]),
                         {"Lint": ("fail", "1")})
        # A label event's run skips, and may itself be cancelled by the next one.
        self.assertEqual(self.states([flow("Lint", "SUCCESS", 1, "Lint"), flow("Lint", "CANCELLED", 2, "Lint"),
                                      flow("Lint", "SKIPPED", 3, "Lint")]), {"Lint": ("pass", "1")})

    def test_a_check_skipped_for_its_own_reason_still_passes(self) -> None:
        self.assertEqual(self.states([flow("Lint", "SKIPPED", 1, "Lint")])["Lint"][0], "pass")
        docs_only = [flow("Docs-only skip check", "CANCELLED", 1, "Unit"),
                     flow("Docs-only skip check", "SUCCESS", 2, "Unit"), flow("Backend unit tests", "SKIPPED", 2, "Unit")]
        self.assertEqual({n: s for n, (s, _) in self.states(docs_only).items()},
                         {"Docs-only skip check": "pass", "Backend unit tests": "pass"})

    def queue(self, rollup: list, ready: str = "2026-12-26T09:37:40Z", *, hidden: tuple = (),
              update: Cmd | None = None, **kw: object) -> tuple[Queue, FakeGh]:
        gh = repo_gh([pr(5, statusCheckRollup=rollup)])
        gh.add(r"^api repos/octo/widgets/issues/5/timeline", ok(ready + "\n"))
        gh.add(r"^api repos/octo/widgets/actions/runs\?head_sha=sha5", ok(json.dumps([
            {"id": i, "name": name, "html_url": f"https://github.com/{REPO}/actions/runs/{i}",
             "run_started_at": "2026-12-26T09:37:42Z"} for i, name in hidden])))
        gh.add(r"^api -X PUT repos/octo/widgets/pulls/5/update-branch", update or ok("{}"))
        gh.add(r"^api repos/octo/widgets/actions/runs/\d+ --jq \.run_attempt", ok("1"))
        gh.add(r"^run rerun", ok())
        queue = make_queue(gh, **kw)
        queue.prepare(None)
        return queue, gh

    def test_a_head_with_only_the_drafts_skipped_runs_is_brought_up_to_date(self) -> None:
        # The ready event ran on the commit before the push: nothing was cancelled on this one.
        skipped = [flow(name, "SKIPPED", 10 + i, name) for i, name in enumerate(REQUIRED)]
        queue, gh = self.queue(skipped)
        self.assertEqual(len(gh.ran("update-branch")), 1)
        self.assertIn("nothing tested it", queue.reasons[5].text)
        self.assertIn("nothing tested it", queue.may_land(5, "sha5"))
        # A label's skipped run, later, does not make it look like the repository's own choice.
        queue, gh = self.queue([*skipped, flow("Label only", "SKIPPED", 99, "Label only", minute=20)])
        self.assertEqual(len(gh.ran("update-branch")), 1)

    def test_a_head_github_retargeted_is_brought_up_to_date_when_a_required_check_never_ran(self) -> None:
        # GitHub deleted the merged parent's branch and moved this one onto main. A workflow that
        # runs only for main never saw it, and a change of base starts nothing.
        some = [row for row in GREEN if row["name"] != REQUIRED[0]]
        for moved, committed, updates in (
            ("2026-12-14T14:30:00Z", "2026-12-14T13:00:00Z", 1),
            ("2026-12-14T14:30:00Z", "2026-12-14T14:40:00Z", 0),  # a commit since: its runs are on the way
            ("", "2026-12-14T13:00:00Z", 0),
        ):
            gh = repo_gh([pr(5, statusCheckRollup=some)])
            gh.add(r"^api repos/octo/widgets/issues/5/timeline.*base_change", ok(moved + "\n"))
            gh.add(r"^api repos/octo/widgets/commits/sha5 --jq", ok(committed + "\n"))
            gh.add(r"update-branch", ok({}))
            queue = make_queue(gh)
            queue.prepare(None)
            self.assertEqual(len(gh.ran("update-branch")), updates, (moved, committed))
            if updates:
                self.assertTrue(queue.may_land(5, "sha5"))
                self.assertIn("GitHub moved it onto main", queue.reasons[5].text)
        gh = repo_gh([pr(5, statusCheckRollup=[run(n, started="2026-12-14T14:45:00Z") for n in REQUIRED])])
        make_queue(gh).prepare(None)
        self.assertEqual(gh.ran("timeline"), [], "nothing extra is read when every required check reported")

    def test_a_drafts_green_with_no_run_since_is_reopened_once(self) -> None:
        # Seen live on 2027-01-02: the workflow does not listen for "ready for review", so the
        # landing step waited for a run that nothing would start.
        ready, began = "ready_for_review 2026-12-14T13:00:30Z", "2026-12-14T13:00:00Z"
        for events, started, closes in (
            (ready, began, 1),
            (ready, "2026-12-14T13:01:00Z", 0),  # ran after it
            (f"{ready}\nreopened 2026-12-14T13:30:00Z", began, 0),  # its one start is spent
            ("ready_for_review 2026-12-14T14:58:00Z", began, 0),  # a run may still be on its way
            ("", began, 0),
        ):
            gh = repo_gh([pr(5, statusCheckRollup=[run(n, started=started) for n in REQUIRED])])
            gh.add(r"^api repos/octo/widgets/issues/5/timeline.*reopened", ok(events + "\n"))
            gh.add(r"^api -X PATCH repos/octo/widgets/pulls/5", ok({}))
            queue = make_queue(gh)
            queue.prepare(None)
            self.assertEqual(len(gh.ran("PATCH.*state=closed")), closes, (events, started))
            self.assertEqual(len(gh.ran("PATCH.*state=open")), closes)
            self.assertEqual("closed and reopened" in getattr(queue.reasons.get(5), "text", ""), bool(closes))

    def test_the_checks_title_says_what_it_waits_for(self) -> None:
        from rivet_queue import short_title
        self.assertEqual(short_title("Queued: waiting for Lint to finish"), "Queued: waiting for Lint to finish")
        long = short_title("Held: " + "word " * 60)
        self.assertTrue(len(long) <= 120 and long.endswith("word\u2026"), long)

    def test_when_it_cannot_be_updated_the_author_is_told_how(self) -> None:
        skipped = [flow(name, "SKIPPED", 10 + i, name) for i, name in enumerate(REQUIRED)]
        for kw in ({"update": fail("already up to date")}, {"allowed": {"merge"}}, {"writes": False}):
            queue, _ = self.queue(skipped, **kw)
            self.assertIn("close and reopen it", queue.reasons[5].text)
            self.assertTrue(queue.may_land(5, "sha5"))

    def test_a_repository_that_skips_for_its_own_reasons_still_lands(self) -> None:
        skipped = [flow(name, "SKIPPED", 10 + i, name) for i, name in enumerate(REQUIRED)]
        for ready in ("", "2026-12-26T09:20:00Z"):
            queue, gh = self.queue(skipped, ready)
            self.assertEqual(gh.ran("update-branch"), [])
            self.assertEqual(queue.may_land(5, "sha5"), "")

    def test_a_run_cancelled_before_it_had_jobs_is_found_and_run_again(self) -> None:
        name = REQUIRED[0]
        rollup = [*(row for row in GREEN if row["name"] != name), flow(name, "SKIPPED", 12, "Unit")]
        queue, gh = self.queue(rollup, hidden=((11, "Unit"),))
        self.assertEqual(len(gh.ran("^run rerun 11")), 1)
        self.assertIn(f"rerunning {name}", queue.reasons[5].text)
        self.assertIn(name, queue.may_land(5, "sha5"))
        queue, gh = self.queue(rollup)
        self.assertEqual((gh.ran("^run rerun"), queue.may_land(5, "sha5")), ([], ""))

    def test_tier_zero_sees_the_cancelled_required_check(self) -> None:
        got = {c.name: (c.conclusion, c.run_id) for c in rivet_remind._checks_from(self.LIVE)}
        self.assertEqual(got["Lint"], ("CANCELLED", "1"))
        self.assertEqual(got["Backend unit tests"], ("CANCELLED", "3"))


class RetryOnce(unittest.TestCase):
    """QU-6."""

    def test_qu6_cancelled_or_flaky_is_retried_on_the_first_attempt_only(self) -> None:
        cfg = config()
        cancelled = check_rows([*GREEN[:-1], run("vitest", "CANCELLED", run_id=9)])
        self.assertEqual(verdict(cancelled, REQUIRED, cfg, lambda _: 1).state, "retry")
        self.assertEqual(verdict(cancelled, REQUIRED, cfg, lambda _: 2).state, "red")
        timed = check_rows([*GREEN[:-1], run("vitest", "TIMED_OUT", run_id=9)])
        self.assertEqual(verdict(timed, REQUIRED, cfg, lambda _: 1).state, "retry")

    def test_qu6_a_plain_failure_of_a_check_not_named_flaky_is_red_at_once(self) -> None:
        rows = check_rows([*GREEN[:-1], run("vitest", "FAILURE", run_id=9)])
        self.assertEqual(verdict(rows, REQUIRED, config(), lambda _: 1).state, "red")

    def test_qu6_required_checks_on_a_pull_request_are_left_to_tier_zero(self) -> None:
        rows = check_rows([run("Backend unit tests", "CANCELLED", run_id=9), *GREEN[1:]])
        found = verdict(rows, REQUIRED, config(), lambda _: 1, retry_required=False)
        self.assertEqual(found.state, "red")
        self.assertEqual(found.retry, ())

    def test_qu6_an_unreadable_attempt_is_not_retried(self) -> None:
        rows = check_rows([*GREEN[:-1], run("vitest", "CANCELLED", run_id=9)])
        self.assertEqual(verdict(rows, REQUIRED, config(), lambda _: 0).state, "red")

    def test_qu6_the_queue_reruns_a_cancelled_real_check_once(self) -> None:
        row = pr(5, statusCheckRollup=[*GREEN[:-1], run("vitest", "CANCELLED", run_id=77)])
        gh = repo_gh([row])
        gh.add(r"^api repos/octo/widgets/actions/runs/77 --jq \.run_attempt", ok("1"))
        gh.add(r"^run rerun 77 --repo octo/widgets --failed", ok())
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertEqual(len(gh.ran(r"^run rerun 77")), 1)
        self.assertIn("rerunning vitest once", queue.reasons[5].text)
        self.assertIn("vitest", queue.may_land(5, "sha5"))

    def test_qu6_main_reruns_a_flaky_failure_once_and_waits(self) -> None:
        gh = repo_gh([pr(1)], main_runs=[rest_run("Backend unit tests", "failure", run_id=600)])
        gh.add(r"^api repos/octo/widgets/actions/runs/600 --jq \.run_attempt", ok("1"))
        gh.add(r"^run rerun 600 --repo octo/widgets --failed", ok())
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertEqual(queue.main.state, "running")
        self.assertIn("reran Backend unit tests on main once", queue.main.reason)
        self.assertTrue(queue.may_land(1, "sha1").startswith("main"))


class MainGate(unittest.TestCase):
    """QU-3, QU-12."""

    def test_qu3_main_green_opens_the_gate(self) -> None:
        queue = make_queue(repo_gh([pr(1)]))
        queue.prepare(None)
        self.assertEqual(queue.main.state, "green")
        self.assertEqual(queue.may_land(1, "sha1"), "")

    def test_qu3_main_running_holds_every_landing_and_says_so(self) -> None:
        gh = repo_gh([pr(1)], main_runs=[rest_run("Backend unit tests", None, status="in_progress")])
        queue = make_queue(gh)
        queue.prepare(None)
        why = queue.may_land(1, "sha1")
        self.assertIn("main's checks are running", why)
        self.assertIn("Backend unit tests", why)

    def test_qu3_a_pull_requests_own_red_check_is_named_before_the_main_gate(self) -> None:
        row = pr(1, statusCheckRollup=[*GREEN, run("ui-tests", "FAILURE", run_id=8)])
        gh = repo_gh([row], main_runs=[rest_run("Backend unit tests", None, status="in_progress")])
        gh.add(r"^api repos/octo/widgets/actions/runs/8 --jq", ok("2"))
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertEqual(queue.may_land(1, "sha1"), "ui-tests failed")

    def test_qu3_a_fresh_head_with_no_run_yet_counts_as_running(self) -> None:
        fresh = (NOW - timedelta(minutes=2)).isoformat().replace("+00:00", "Z")
        queue = make_queue(repo_gh([pr(1)], main_runs=[], main_date=fresh))
        queue.prepare(None)
        self.assertEqual(queue.main.state, "running")

    def test_qu3_an_old_head_with_no_counted_run_lands_as_before(self) -> None:
        queue = make_queue(repo_gh([pr(1)], main_runs=[rest_run("Deploy", "failure")]))
        queue.prepare(None)
        self.assertEqual(queue.main.state, "none")
        self.assertEqual(queue.may_land(1, "sha1"), "")

    def test_qu3_unreadable_main_lands_as_before(self) -> None:
        gh = repo_gh([pr(1)])
        gh.add(r"^api repos/octo/widgets/commits/main --jq", fail("HTTP 502"))
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertEqual(queue.main.state, "unknown")
        self.assertEqual(queue.may_land(1, "sha1"), "")

    def test_qu3_red_main_pauses_and_names_the_first_red_commit(self) -> None:
        gh = repo_gh([pr(1)], main_runs=[rest_run("Frontend", "failure", run_id=601)])
        gh.add(r"^api repos/octo/widgets/actions/runs/601 --jq \.run_attempt", ok("1"))
        gh.add(r"^api repos/octo/widgets/commits\?sha=main", ok(["mainsha", "prev1", "prev2"]))
        gh.add(r"^api repos/octo/widgets/commits/prev1/check-runs", ok([rest_run("Frontend", "failure")]))
        gh.add(r"^api repos/octo/widgets/commits/prev2/check-runs", ok([rest_run("Frontend")]))
        gh.add(r"^api repos/octo/widgets/commits/prev1/pulls", ok([42]))
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertEqual(queue.main.state, "red")
        self.assertEqual(queue.main.first_red, "prev1")
        why = queue.may_land(1, "sha1")
        self.assertIn("main is red", why)
        self.assertIn("Frontend", why)
        self.assertIn("#42", queue.notice())
        self.assertEqual(gh.ran(r"^run rerun"), [], "a plain failure is not rerun")

    def test_qu12_a_fixes_main_pull_request_lands_alone_while_red(self) -> None:
        fix = pr(2, labels=[{"name": "fixes-main"}])
        gh = repo_gh([pr(1), fix], main_runs=[rest_run("Frontend", "failure", run_id=601)])
        gh.add(r"^api repos/octo/widgets/actions/runs/601", ok("2"))
        gh.add(r"^api repos/octo/widgets/commits\?sha=main", ok(["mainsha"]))
        gh.add(r"^api repos/octo/widgets/commits/mainsha/pulls", ok([]))
        gh.add(r"^pr view 2 --repo octo/widgets --json state,mergeCommit", ok({"state": "MERGED", "mergeCommit": {"oid": "m2"}, "baseRefName": "main"}))
        gh.add(r"^api repos/octo/widgets/compare/main\.\.\.m2", ok("behind"))
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertNotEqual(queue.may_land(1, "sha1"), "")
        self.assertEqual(queue.may_land(2, "sha2"), "")
        queue.landed(2, "sha2")
        self.assertNotEqual(queue.may_land(2, "sha2"), "", "nothing else after the fix")


class Batching(unittest.TestCase):
    """QU-4."""

    def test_qu4_at_most_batch_size_land_and_the_rest_wait_with_a_reason(self) -> None:
        rows = [pr(n) for n in (3, 1, 2, 4)]
        gh = repo_gh(rows)
        for n in (1, 2, 3, 4):
            gh.add(rf"^pr view {n} --repo octo/widgets --json state,mergeCommit",
                   ok({"state": "MERGED", "mergeCommit": {"oid": f"m{n}"}, "baseRefName": "main"}))
        gh.add(r"^api repos/octo/widgets/compare/main\.\.\.m\d", ok("behind"))
        queue = make_queue(gh, config(batch_size=2))
        queue.prepare(None)
        self.assertEqual(queue.order([3, 1, 4, 2]), [1, 2, 3, 4], "oldest first")
        for n in (1, 2):
            self.assertEqual(queue.may_land(n, f"sha{n}"), "")
            queue.landed(n, f"sha{n}")
        why = queue.may_land(3, "sha3")
        self.assertIn("batch full", why)
        self.assertIn("2", why)


class Stacked(unittest.TestCase):
    """QU-1."""

    def test_qu1_stack_plan(self) -> None:
        self.assertEqual(stack_plan("main", "main", []).action, "land")
        wait = stack_plan("feat/a", "main", [{"number": 7, "state": "OPEN", "baseRefName": "main"}])
        self.assertEqual(wait.action, "wait")
        self.assertIn("#7", wait.reason)
        merged = stack_plan("feat/a", "main", [{"number": 7, "state": "MERGED", "baseRefName": "main"}])
        self.assertEqual((merged.action, merged.new_base), ("retarget", "main"))
        closed = stack_plan("feat/a", "main", [{"number": 7, "state": "CLOSED", "baseRefName": "main"}])
        self.assertEqual(closed.action, "hold")
        self.assertIn("closed without merging", closed.reason)
        orphan = stack_plan("feat/a", "main", [])
        self.assertEqual(orphan.action, "hold")
        self.assertIn("feat/a", orphan.reason)

    def test_qu1_a_child_of_an_open_parent_is_kept_from_the_actor_and_never_lands(self) -> None:
        child = pr(9, baseRefName="feat/parent")
        gh = repo_gh([child])
        gh.add(r"^pr list --repo octo/widgets --head feat/parent", ok([{"number": 8, "state": "OPEN", "baseRefName": "main"}]))
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertIn(9, queue.excluded)
        self.assertIn("#8", queue.reasons[9].text)
        self.assertIn("feat/parent", queue.may_land(9, "sha9"))
        self.assertEqual(gh.ran(r"^pr edit"), [])

    def test_qu1_a_child_of_a_merged_parent_is_retargeted_and_updated_without_force(self) -> None:
        child = pr(9, baseRefName="feat/parent")
        gh = repo_gh([child])
        gh.add(r"^pr list --repo octo/widgets --head feat/parent", ok([{"number": 8, "state": "MERGED", "baseRefName": "main"}]))
        gh.add(r"^pr edit 9 --repo octo/widgets --base main", ok())
        gh.add(r"^api -X PUT repos/octo/widgets/pulls/9/update-branch", ok({}))
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertEqual(len(gh.ran(r"^pr edit 9 --repo octo/widgets --base main$")), 1)
        update = gh.ran(r"update-branch")
        self.assertEqual(len(update), 1)
        self.assertIn("expected_head_sha=sha9", update[0])
        self.assertIn(9, queue.excluded)
        self.assertIn("retargeted to main", queue.reasons[9].text)
        self.assertFalse(any("push" in " ".join(c) or "--force" in " ".join(c) for c in gh.calls))

    def test_qu1_no_writes_when_writes_are_off(self) -> None:
        child = pr(9, baseRefName="feat/parent")
        gh = repo_gh([child])
        gh.add(r"^pr list --repo octo/widgets --head feat/parent", ok([{"number": 8, "state": "MERGED", "baseRefName": "main"}]))
        queue = make_queue(gh, writes=False)
        queue.prepare(None)
        self.assertEqual(gh.ran(r"^pr edit|update-branch|run rerun"), [])
        self.assertIn(9, queue.excluded)

    def test_qu1_the_fresh_read_refuses_a_non_default_base(self) -> None:
        gh = repo_gh([pr(1)])
        gh.add(r"^pr view 1 --repo octo/widgets --json number,", ok(pr(1, baseRefName="feat/x")))
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertIn("feat/x", queue.may_land(1, "sha1"))


class VerifyOnMain(unittest.TestCase):
    """QU-2."""

    def _queue(self, status: str) -> tuple[Queue, FakeGh]:
        gh = repo_gh([pr(1)])
        gh.add(r"^pr view 1 --repo octo/widgets --json state,mergeCommit",
               ok({"state": "MERGED", "mergeCommit": {"oid": "m1"}, "baseRefName": "main"}))
        gh.add(r"^api repos/octo/widgets/compare/main\.\.\.m1", ok(status))
        queue = make_queue(gh)
        queue.prepare(None)
        return queue, gh

    def test_qu2_a_merge_commit_on_main_is_verified(self) -> None:
        queue, _ = self._queue("behind")
        queue.landed(1, "sha1")
        self.assertEqual(queue.alarms, [])
        self.assertEqual(queue.landed_numbers, [1])

    def test_qu2_a_merge_commit_not_on_main_raises_an_alarm(self) -> None:
        queue, _ = self._queue("diverged")
        queue.landed(1, "sha1")
        self.assertEqual(len(queue.alarms), 1)
        self.assertIn("#1", queue.alarms[0])
        self.assertIn("not on main", queue.alarms[0])
        self.assertIn("#1", queue.notice())


class Holds(unittest.TestCase):
    """QU-8."""

    def test_qu8_held_reason(self) -> None:
        cfg = config()
        self.assertIn("draft", held_reason([], True, cfg))
        for label in ("do-not-merge", "hold", "Hold", "hold: owner review", "on-hold"):
            self.assertIn(label.lower(), held_reason([label], False, cfg).lower(), label)
        self.assertEqual(held_reason(["bug", "holdout-data"], False, cfg), "")

    def test_qu8_a_label_added_mid_run_stops_the_merge(self) -> None:
        gh = repo_gh([pr(1)])
        queue = make_queue(gh)
        queue.prepare(None)
        gh.add(r"^pr view 1 --repo octo/widgets --json number,", ok(pr(1, labels=[{"name": "hold"}])))
        self.assertIn("hold", queue.may_land(1, "sha1"))
        gh.add(r"^pr view 1 --repo octo/widgets --json number,", ok(pr(1, isDraft=True)))
        self.assertIn("draft", queue.may_land(1, "sha1"))

    def test_qu8_a_generic_hold_is_kept_from_the_actor_but_do_not_merge_is_left_to_it(self) -> None:
        gh = repo_gh([pr(1, labels=[{"name": "hold"}]), pr(2, labels=[{"name": "do-not-merge"}])])
        queue = make_queue(gh)
        queue.prepare(None)
        self.assertIn(1, queue.excluded)
        self.assertNotIn(2, queue.excluded)
        self.assertNotEqual(queue.may_land(2, "sha2"), "")


class UpdateBehind(unittest.TestCase):
    """QU-7."""

    def _gh(self, rows: list[dict], *, behind: int = 3, base_date: str = "2026-12-12T00:00:00Z") -> FakeGh:
        gh = repo_gh(rows)
        gh.add(r"^api repos/octo/widgets/compare/main\.\.\.sha\d",
               ok({"behind": behind, "base_date": base_date, "status": "diverged"}))
        gh.add(r"^api -X PUT repos/octo/widgets/pulls/\d+/update-branch", ok({}))
        return gh

    def test_qu7_a_stale_green_branch_is_updated_pinned_to_its_head(self) -> None:
        gh = self._gh([pr(1)])
        queue = make_queue(gh)
        queue.prepare(None)
        update = gh.ran(r"update-branch")
        self.assertEqual(len(update), 1)
        self.assertIn("expected_head_sha=sha1", update[0])
        self.assertIn(1, queue.excluded)
        self.assertIn("brought up to date", queue.reasons[1].text)

    def test_qu7_a_recent_base_or_up_to_date_branch_is_left_alone(self) -> None:
        for kw in ({"base_date": "2026-12-14T10:00:00Z"}, {"behind": 0}):
            gh = self._gh([pr(1)], **kw)  # type: ignore[arg-type]
            make_queue(gh).prepare(None)
            self.assertEqual(gh.ran(r"update-branch"), [], kw)

    def test_qu7_forks_running_red_held_and_conflicted_are_not_updated(self) -> None:
        rows = [
            pr(1, isCrossRepository=True),
            pr(2, statusCheckRollup=[*GREEN, run("ui-tests", None, status="IN_PROGRESS")]),
            pr(3, statusCheckRollup=[*GREEN, run("ui-tests", "FAILURE")]),
            pr(4, labels=[{"name": "hold"}]),
            pr(5, mergeStateStatus="DIRTY"),
            pr(6, isDraft=True),
        ]
        gh = self._gh(rows)
        gh.add(r"^api repos/octo/widgets/actions/runs/\d+ --jq", ok("2"))
        make_queue(gh).prepare(None)
        self.assertEqual(gh.ran(r"update-branch"), [])

    def test_qu7_at_most_update_per_pass(self) -> None:
        gh = self._gh([pr(n) for n in range(1, 6)])
        make_queue(gh, config(update_per_pass=2)).prepare(None)
        self.assertEqual(len(gh.ran(r"update-branch")), 2)

    def test_qu7_no_update_without_update_branch_in_raci(self) -> None:
        gh = self._gh([pr(1)])
        make_queue(gh, allowed={"merge", "rerun"}).prepare(None)
        self.assertEqual(gh.ran(r"update-branch"), [])


class VisibleReason(unittest.TestCase):
    """QU-9."""

    def test_qu9_each_open_pull_request_not_landed_gets_its_reason_once(self) -> None:
        gh = repo_gh([pr(1), pr(2, statusCheckRollup=[*GREEN, run("ui-tests", "FAILURE")])])
        gh.add(r"^api repos/octo/widgets/actions/runs/\d+ --jq", ok("2"))
        queue = make_queue(gh)
        queue.prepare(None)
        queue.note(1, "queued: batch full")
        summary = queue.publish(check_name="Rivet", decided=set())
        posts = gh.ran(r"^api -X POST repos/octo/widgets/check-runs")
        self.assertEqual(len(posts), 2)
        self.assertIn("#1", summary)
        self.assertIn("#2", summary)
        self.assertIn("ui-tests", summary)
        self.assertIn("main", summary.lower())

    def test_qu9_an_unchanged_reason_is_not_posted_again(self) -> None:
        gh = repo_gh([pr(1)])
        queue = make_queue(gh)
        queue.prepare(None)
        queue.note(1, "queued: batch full: 4 landed in this pass")
        gh.add(r"^api repos/octo/widgets/commits/sha1/check-runs\?check_name=",
               ok(["Queued: batch full: 4 landed in this pass"]))
        queue.publish(check_name="Rivet", decided=set())
        self.assertEqual(gh.ran(r"POST repos/octo/widgets/check-runs"), [])

    def test_qu9_a_pull_request_the_actor_already_reported_is_not_posted_twice(self) -> None:
        gh = repo_gh([pr(1, statusCheckRollup=[*GREEN, run("ui-tests", "FAILURE")])])
        gh.add(r"^api repos/octo/widgets/actions/runs/\d+ --jq", ok("2"))
        queue = make_queue(gh)
        queue.prepare(None)
        queue.publish(check_name="Rivet", decided={1})
        self.assertEqual(gh.ran(r"POST repos/octo/widgets/check-runs"), [])

    def test_qu9_landed_pull_requests_get_no_reason(self) -> None:
        gh = repo_gh([pr(1)])
        gh.add(r"^pr view 1 --repo octo/widgets --json state,mergeCommit",
               ok({"state": "MERGED", "mergeCommit": {"oid": "m1"}, "baseRefName": "main"}))
        gh.add(r"^api repos/octo/widgets/compare/main\.\.\.m1", ok("behind"))
        queue = make_queue(gh)
        queue.prepare(None)
        queue.landed(1, "sha1")
        queue.publish(check_name="Rivet", decided=set())
        self.assertEqual(gh.ran(r"POST repos/octo/widgets/check-runs"), [])


class Config(unittest.TestCase):
    """QU-10."""

    def test_qu10_defaults(self) -> None:
        cfg = load_queue_config({}, {}, flaky=())
        self.assertTrue(cfg.enabled)
        self.assertEqual(cfg.batch_size, 4)
        self.assertEqual(cfg.land_checks, ())
        self.assertIn("do-not-merge", cfg.hold_labels)
        self.assertIn("hold", cfg.hold_labels)
        self.assertEqual(cfg.fix_main_label, "fixes-main")

    def test_qu10_toml_then_inputs(self) -> None:
        data = {"queue": {"batch_size": 3, "land_checks": ["Frontend"], "ignore_checks": ["Advisor"],
                          "update_behind_hours": 12, "hold_labels": ["parked"]}}
        cfg = load_queue_config(data, {}, flaky=())
        self.assertEqual(cfg.batch_size, 3)
        self.assertTrue(counts("Frontend", (), cfg))
        self.assertEqual(cfg.update_behind_hours, 12)
        self.assertEqual(cfg.hold_labels, ("parked",))
        over = load_queue_config(data, {"RIVET_BATCH_SIZE": "2", "RIVET_LAND_CHECKS": "vitest, ui-tests",
                                        "RIVET_HOLD_LABELS": ""}, flaky=())
        self.assertEqual(over.batch_size, 2)
        self.assertTrue(counts("ui-tests", (), over))
        self.assertFalse(counts("Frontend", (), over))
        self.assertEqual(over.hold_labels, ("parked",), "an empty input keeps the config")

    def test_qu10_batch_size_zero_turns_the_queue_off(self) -> None:
        self.assertFalse(load_queue_config({}, {"RIVET_BATCH_SIZE": "0"}, flaky=()).enabled)

    def test_qu10_bad_values_fall_back_to_defaults(self) -> None:
        cfg = load_queue_config({}, {"RIVET_BATCH_SIZE": "many", "RIVET_UPDATE_BEHIND_HOURS": "-1"}, flaky=())
        self.assertEqual(cfg.batch_size, 4)
        self.assertEqual(cfg.update_behind_hours, 24)

    def test_qu10_a_bad_pattern_is_taken_literally(self) -> None:
        cfg = load_queue_config({}, {"RIVET_LAND_CHECKS": "ui-tests (["}, flaky=())
        self.assertTrue(counts("ui-tests ([", (), cfg))


class Outcomes(unittest.TestCase):
    """QU-13."""

    def test_qu13_queue_reasons_and_pending_refusals_are_waits(self) -> None:
        for reason in (
            QUEUE_TAG + "main's checks are running",
            'GraphQL: Required status check "PR batching check" is queued. (mergePullRequest)',
            "X Pull request octo/widgets#3289 is not mergeable: the base branch policy prohibits the merge.",
            "Required status check \"Frontend\" is in progress.",
        ):
            status, text = queue_outcome("escalated", reason)
            self.assertEqual(status, "waiting", reason)
            self.assertTrue(text.startswith(QUEUE_TAG), text)

    def test_qu13_other_outcomes_are_unchanged(self) -> None:
        self.assertEqual(queue_outcome("escalated", "protected:pricing"), ("escalated", "protected:pricing"))
        self.assertEqual(queue_outcome("landed", ""), ("landed", ""))

    def test_qu13_a_queue_wait_is_not_a_decision(self) -> None:
        import rivet_remind

        status, reason = queue_outcome("verified", QUEUE_TAG + "batch full")
        self.assertFalse(rivet_remind.needs_owner(status, reason))
        self.assertFalse(rivet_remind.is_a_decision(status, reason))


class Module(unittest.TestCase):
    def test_the_module_never_force_pushes_or_merges_itself(self) -> None:
        text = (ACTION / "scripts" / "rivet_queue.py").read_text(encoding="utf-8")
        self.assertNotIn("--force", text)
        self.assertNotIn('"push"', text)
        self.assertNotIn('"merge"', text.replace('"merge" in', ""))
        self.assertTrue(hasattr(rivet_queue, "Queue"))


if __name__ == "__main__":
    unittest.main()
