"""One cause behind several red pull requests (#2930, #2935, #2929).

Acceptance:
  SF-1  A failed job's log reads as failing tests, infrastructure, or neither. A named failing
        test always wins, and only what stands right above the step's error can be infrastructure.
  SF-2  One pull request stopped by infrastructure has its run rerun once, and says so.
  SF-3  Several at once: one is rerun as a probe, the rest wait. A second identical failure
        opens one issue that names what to check (never a value) and nothing more is rerun
        until the check passes somewhere; then the waiting ones are.
  SF-4  Two unrelated pull requests failing the same test give one issue naming the test, the
        packages that changed since main last passed and the open pull request that fixes it;
        each is held as "blocked by #n", and nothing is rerun.
  SF-5  A pull request that changes the failing test, that shares its code with the others, whose
        files cannot be read, or that has a failure of its own, keeps its own failure.
  SF-6  Once main passes the check again each affected branch is updated once. Still red after
        that is its own failure.
  SF-7  An unchanged incident is not written again; one nobody fails any more is closed.
  SF-8  Report-only writes nothing, and an error here never stops a landing pass.
  SF-9  A cancelled run that a newer run of the same workflow superseded is not a failure.
  SF-10 A check, required or not, that stops with the same words on three pull requests that
        share no file, and has passed nowhere since, gives one issue for that check (#2287).
        Different words, a shared file, a later pass, or only an exit code give none.
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import rivet_failures  # noqa: E402
from rivet_failures import apart, last_words, moved, read_log  # noqa: E402
from rivet_queue import check_rows  # noqa: E402
from test_rivet_queue import (  # noqa: E402
    REPO,
    FakeGh,
    config,
    fail,
    make_queue,
    ok,
    pr,
    repo_gh,
    rest_run,
    run,
)

STAMP = "2026-12-14T14:00:00.0000000Z "
CHECK = "Frontend"
FAILED_AT = "2026-12-14T13:00:00Z"
TEST = "tests/test_catalog.py::test_names"


def log(*lines: str) -> str:
    return "\n".join(STAMP + line for line in lines)


def installed(version: str) -> str:
    return f"Successfully installed axiom-os-lm-{version} attrs-26.1.0"


TEST_LOG = log(installed("0.70.62"), f"FAILED {TEST} - AssertionError", "== 1 failed, 90 passed in 4s ==",
               "##[error]Process completed with exit code 1.")
LOGIN_LOG = log("#1 pulling registry.example/base", "unauthorized: incorrect username or password",
                "##[error]Process completed with exit code 1.")
KILLED_LOG = log("collecting", "##[error]Process completed with exit code 137.")


def red(number: int, *, run_id: int = 0, started: str = FAILED_AT, checks: list | None = None, **over) -> dict:
    rows = [run("Backend unit tests"), run("PR batching check"),
            *(checks or [run(CHECK, "FAILURE", run_id=run_id or number * 10, started=started)])]
    return pr(number, statusCheckRollup=rows, **over)


def world(prs: list[dict], logs: dict[int, str], *, files: dict[int, list[str]] | None = None,
          attempts: dict[int, int] | None = None, incident: dict | None = None, main_passed: str = "",
          main_log: str = "") -> FakeGh:
    """A repository where job ``<run>1`` belongs to run ``<run>``; ``logs`` is by pull request."""
    gh = repo_gh(prs)
    for row in prs:
        n = row["number"]
        gh.add(rf"pulls/{n}/files", ok((files or {}).get(n, [f"src/mod{n}.py"])))
        gh.add(rf"actions/jobs/{n}01/logs", ok(logs.get(n, "")))
        gh.add(rf"actions/runs/{n}0 --jq \.run_attempt", ok(str((attempts or {}).get(n, 1))))
        gh.add(rf"actions/runs/{n}0 --jq \{{id", ok({"id": 77}))
    gh.add(r"actions/workflows/77/runs", ok([900] if main_passed else []))
    gh.add(r"actions/runs/900/jobs", ok([{"id": 9001, "name": CHECK, "conclusion": "success",
                                          "started_at": main_passed}]))
    gh.add(r"actions/jobs/9001/logs", ok(main_log))
    listed = []
    if incident:
        listed = [{"number": 50, "body": "Story.\n\n**Pull requests:** old\n\n"
                   f"<!-- rivet-incident {json.dumps({'refreshed': [], **incident})} -->\n"}]
    gh.add(r"^issue list .*rivet:incident", ok(listed))
    gh.add(r"^label create", ok())
    gh.bodies = []  # type: ignore[attr-defined]

    def write(answer: str):
        def do(args: list[str]):
            gh.bodies.append(Path(args[args.index("--body-file") + 1]).read_text(encoding="utf-8"))
            return ok(answer)
        return do

    gh.add(r"^issue create", write(f"https://github.com/{REPO}/issues/50\n"))
    gh.add(r"^issue edit", write(""))
    gh.add(r"^issue close", ok())
    gh.add(r"^run rerun", ok())
    gh.add(r"^api -X PUT .*update-branch", ok())
    return gh


def passed(gh: FakeGh, **kw):
    queue = make_queue(gh, kw.pop("cfg", None), **kw)
    queue.prepare(None)
    return queue


class ReadingALog(unittest.TestCase):
    """SF-1."""

    def test_sf1_failing_tests(self) -> None:
        self.assertEqual(read_log(TEST_LOG).tests, (TEST,))
        seen = read_log(log("\x1b[31m FAIL \x1b[39m |web| src/a/Bar.test.tsx > Bar > shows it", "##[error]exit 1"))
        self.assertEqual(seen.tests, ("src/a/Bar.test.tsx > Bar > shows it",))
        self.assertEqual(read_log(log("ERROR tests/test_a.py - ImportError")).tests, ("tests/test_a.py",))

    def test_sf1_infrastructure(self) -> None:
        for text, why in (
            (LOGIN_LOG, "the registry refused the login"),
            (KILLED_LOG, "the runner was lost"),
            (log("toomanyrequests: slow down", "##[error]failed"), "the registry's rate limit was reached"),
            (log("net/http: TLS handshake timeout", "##[error]failed"), "the network failed"),
        ):
            self.assertEqual((read_log(text).kind, read_log(text).infra), ("infra", why))

    def test_sf1_a_failing_test_wins_and_noise_does_not_count(self) -> None:
        both = log("unauthorized: authentication required", f"FAILED {TEST}", "##[error]exit 1")
        self.assertEqual(read_log(both).kind, "tests")
        far = log("toomanyrequests", *["fine"] * 80, "ruff found a problem", "##[error]exit 1")
        self.assertEqual(read_log(far).kind, "other")
        unnamed = log("Could not resolve host", "Tests: 3 failed", "##[error]exit 1")
        self.assertEqual(read_log(unnamed).kind, "other")
        self.assertEqual(read_log("").kind, "other")

    def test_sf1_every_infrastructure_reason_says_what_to_check(self) -> None:
        self.assertEqual({why for why, _ in rivet_failures._INFRA}, set(rivet_failures._HINTS))

    def test_sf1_a_lost_runner_without_a_log_is_read_from_its_annotations(self) -> None:
        gh = world([red(1)], {})
        gh.add(r"actions/jobs/101/logs", fail("HTTP 404"))
        gh.add(r"check-runs/101/annotations", ok(["The hosted runner lost communication with the server."]))
        self.assertIn("the runner was lost", passed(gh).reasons[1].text)

    def test_sf1_a_log_with_colour_codes_is_asked_for_again(self) -> None:
        gh = world([red(1)], {1: KILLED_LOG})
        gh.add(r"actions/jobs/101/logs$", fail("pass --allow-escape-sequences to output it anyway"))
        self.assertIn("the runner was lost", passed(gh).reasons[1].text)

    def test_sf4_packages_that_moved(self) -> None:
        self.assertEqual(moved(log(installed("0.70.61")), log(installed("0.70.62"))), ["axiom-os-lm 0.70.61 -> 0.70.62"])
        self.assertEqual(moved(log(" + ruff==0.1.0"), log(" + ruff==0.2.0")), ["ruff 0.1.0 -> 0.2.0"])


class Infrastructure(unittest.TestCase):
    def test_sf2_one_pull_request_is_rerun_once(self) -> None:
        gh = world([red(1)], {1: LOGIN_LOG})
        queue = passed(gh)
        self.assertEqual(len(gh.ran(r"^run rerun 10 ")), 1)
        self.assertEqual(queue.reasons[1].kind, "queued")
        self.assertIn("infrastructure: the registry refused the login", queue.reasons[1].text)
        self.assertFalse(gh.ran(r"^issue create"))

    def test_sf2_two_failed_checks_of_one_run_are_one_rerun(self) -> None:
        both = [run(CHECK, "FAILURE", run_id=10, started=FAILED_AT), run("vitest", "FAILURE", run_id=10, started=FAILED_AT)]
        gh = world([red(1, checks=both)], {1: LOGIN_LOG})
        self.assertIn("rerunning it once", passed(gh).reasons[1].text)
        self.assertEqual(len(gh.ran(r"^run rerun")), 1)

    def test_sf2_after_the_rerun_it_is_held_and_an_unknown_attempt_is_not_rerun(self) -> None:
        for attempt in (2, 0):
            gh = world([red(1)], {1: LOGIN_LOG}, attempts={1: attempt})
            passed(gh)
            self.assertFalse(gh.ran(r"^run rerun"))
            self.assertFalse(gh.ran(r"^issue create"))

    def test_sf3_several_at_once_cost_one_rerun(self) -> None:
        gh = world([red(1), red(2), red(3)], {n: LOGIN_LOG for n in (1, 2, 3)})
        queue = passed(gh)
        self.assertEqual(len(gh.ran(r"^run rerun")), 1)
        self.assertIn("reruns it when the check passes elsewhere", queue.reasons[3].text)

    def test_sf3_the_probe_is_still_running(self) -> None:
        going = red(1, checks=[run(CHECK, None, status="IN_PROGRESS", run_id=10, started="2026-12-14T14:00:00Z")])
        gh = world([going, red(2), red(3)], {2: LOGIN_LOG, 3: LOGIN_LOG})
        passed(gh)
        self.assertFalse(gh.ran(r"^run rerun"))

    def test_sf3_a_second_identical_failure_opens_one_issue_and_stops_rerunning(self) -> None:
        gh = world([red(1), red(2)], {1: LOGIN_LOG, 2: LOGIN_LOG}, attempts={1: 2})
        queue = passed(gh)
        self.assertEqual(len(gh.ran(r"^issue create")), 1)
        self.assertFalse(gh.ran(r"^run rerun"))
        self.assertIn("username and token secrets", gh.bodies[0])
        self.assertIn("see #50", queue.reasons[1].text)
        self.assertEqual(queue.excluded, {1, 2})

    def test_sf3_when_the_check_passes_again_the_waiting_ones_are_rerun(self) -> None:
        good = red(3, checks=[run(CHECK, run_id=30, started="2026-12-14T14:30:00Z")])
        known = {"key": "infra:the registry refused the login", "pulls": [1, 2]}
        gh = world([red(1), red(2), good], {1: LOGIN_LOG, 2: LOGIN_LOG}, attempts={1: 2}, incident=known)
        passed(gh)
        self.assertEqual(len(gh.ran(r"^run rerun")), 2)
        gh = world([red(1), red(2), good], {1: LOGIN_LOG, 2: LOGIN_LOG}, attempts={1: 3, 2: 3}, incident=known)
        passed(gh)
        self.assertFalse(gh.ran(r"^run rerun"))


class SharedTest(unittest.TestCase):
    LOGS = {1: TEST_LOG, 2: TEST_LOG}

    def test_sf4_one_issue_names_the_version_change_and_nothing_is_rerun(self) -> None:
        fixer = red(3, checks=[run(CHECK, run_id=30, started="2026-12-14T14:30:00Z")])
        gh = world([red(1), red(2), fixer], self.LOGS, files={3: ["tests/test_catalog.py"]},
                   main_passed="2026-12-10T09:30:00Z", main_log=log(installed("0.70.61")))
        queue = passed(gh)
        self.assertEqual(len(gh.ran(r"^issue create")), 1)
        self.assertFalse(gh.ran(r"^run rerun") or gh.ran("update-branch"))
        body = gh.bodies[0]
        for said in (TEST, "axiom-os-lm 0.70.61 -> 0.70.62", "**Likely fix:** #3", "#1, #2", "2026-12-10 09:30 UTC"):
            self.assertIn(said, body)
        for number in (1, 2):
            self.assertIn("blocked by #50", queue.reasons[number].text)
            self.assertIn(number, queue.excluded)

    def test_sf5_its_own_failure_stays_its_own(self) -> None:
        cases = {
            "changes the test": {1: ["tests/test_catalog.py"]},
            "shares code": {1: ["src/a.py"], 2: ["src/a.py", "src/b.py"]},
            "unreadable files": {1: []},
        }
        for name, files in cases.items():
            with self.subTest(name):
                gh = world([red(1), red(2)], self.LOGS, files=files)
                queue = passed(gh)
                self.assertFalse(gh.ran(r"^issue create"))
                self.assertIn("RIVET lands it once they pass", queue.reasons[1].text)
                self.assertNotIn(1, queue.excluded)

    def test_sf5_a_further_failure_of_its_own_is_what_its_author_reads(self) -> None:
        more = TEST_LOG.replace("== 1 failed", f"FAILED tests/test_mine.py::test_x\n{STAMP}== 2 failed")
        gh = world([red(1), red(2), red(3)], {**self.LOGS, 3: more})
        queue = passed(gh)
        self.assertEqual(len(gh.ran(r"^issue create")), 1)
        self.assertNotIn("blocked", queue.reasons[3].text)

    def test_sf5_a_shared_changelog_is_not_shared_code(self) -> None:
        gh = world([red(1), red(2)], self.LOGS, files={n: ["CHANGELOG.md", f"src/{n}.py"] for n in (1, 2)})
        passed(gh)
        self.assertTrue(gh.ran(r"^issue create"))

    def test_sf5_old_failures_and_a_red_main_are_left_alone(self) -> None:
        gh = world([red(1, started="2026-11-20T00:00:00Z"), red(2)], self.LOGS)
        passed(gh)
        self.assertFalse(gh.ran(r"^issue create"))
        gh = world([red(1), red(2)], self.LOGS)
        gh.add(r"commits/mainsha/check-runs\?per_page", ok([rest_run(CHECK, "failure")]))
        passed(gh)
        self.assertFalse(gh.ran(r"^issue create"))

    def test_sf6_main_passes_again_so_each_branch_is_updated_once(self) -> None:
        known = {"key": f"check:{CHECK}", "pulls": [1, 2]}
        gh = world([red(1), red(2)], self.LOGS, incident=known, main_passed="2026-12-14T14:00:00Z")
        queue = passed(gh)
        self.assertEqual(len(gh.ran("update-branch")), 2)
        self.assertEqual(queue.reasons[1].kind, "queued")
        self.assertIn('"refreshed": [1, 2]', gh.bodies[0])
        # Still red on the updated branch: no second update, its own failure, the issue closes.
        gh = world([red(1), red(2)], self.LOGS, incident={**known, "refreshed": [1, 2]}, main_passed="2026-12-14T14:00:00Z")
        queue = passed(gh)
        self.assertFalse(gh.ran("update-branch"))
        self.assertNotIn("blocked", queue.reasons[1].text)
        self.assertEqual(len(gh.ran(r"^issue close 50 ")), 1)

    def test_sf7_an_unchanged_incident_is_not_written_and_a_new_member_is(self) -> None:
        known = {"key": f"check:{CHECK}", "pulls": [1, 2]}
        gh = world([red(1), red(2)], self.LOGS, incident=known)
        self.assertIn("blocked by #50", passed(gh).reasons[2].text)
        self.assertFalse(gh.ran(r"^issue (create|edit|close)"))
        gh = world([red(1), red(2), red(3)], {**self.LOGS, 3: TEST_LOG}, incident=known)
        passed(gh)
        self.assertEqual((len(gh.ran(r"^issue edit 50 ")), len(gh.ran(r"^issue create"))), (1, 0))
        self.assertTrue(gh.bodies[0].startswith("Story."))
        self.assertIn("#1, #2, #3", gh.bodies[0])

    def test_sf7_closed_when_nobody_fails_and_kept_while_one_runs(self) -> None:
        known = {"key": f"check:{CHECK}", "pulls": [1, 2]}
        gh = world([pr(1)], {}, incident=known)  # 2 is merged or closed
        passed(gh)
        self.assertEqual(len(gh.ran(r"^issue close 50 ")), 1)
        going = red(1, checks=[run(CHECK, None, status="IN_PROGRESS", run_id=10)])
        gh = world([going], {}, incident=known)
        passed(gh)
        self.assertFalse(gh.ran(r"^issue close"))

    def test_sf8_report_only_writes_nothing(self) -> None:
        for logs in (self.LOGS, {1: LOGIN_LOG, 2: LOGIN_LOG}):
            gh = world([red(1), red(2)], logs, attempts={1: 2})
            passed(gh, writes=False)
            self.assertFalse(gh.ran(r"^(issue (create|edit|close)|run rerun|label)|-X PUT"))

    def test_sf8_an_error_or_the_switch_leaves_the_pass_as_it_was(self) -> None:
        gh = world([red(1), red(2), pr(3)], self.LOGS)

        def boom(args):
            raise RuntimeError("GitHub is down")

        gh.add(r"actions/jobs/", boom)
        queue = passed(gh)
        self.assertIn("RIVET lands it once they pass", queue.reasons[1].text)
        self.assertEqual(queue.may_land(3, "sha3"), "")
        gh = world([red(1), red(2)], self.LOGS)
        passed(gh, cfg=config(shared_failures=False))
        self.assertFalse(gh.ran(r"actions/jobs/"))

    def test_sf4_a_pass_for_one_pull_request_keeps_the_reason(self) -> None:
        gh = world([red(1), red(2)], self.LOGS, incident={"key": f"check:{CHECK}", "pulls": [1, 2]})
        queue = make_queue(gh)
        queue.prepare(1)
        self.assertIn("blocked by #50", queue.reasons[1].text)
        self.assertFalse(gh.ran(r"actions/jobs/"))


SETUP = "Developer setup"


def setup_log(why: str = "dev up: web needs Node.js, and it is not installed", took: int = 4) -> str:
    return log(f"started in {took}s", why, "make: *** [dev] Error 1", "##[error]Process completed with exit code 2.")


def broken(number: int, *, name: str = SETUP, started: str = FAILED_AT, result: str = "FAILURE") -> dict:
    others = [] if name == CHECK else [run(CHECK)]
    return red(number, checks=[*others, run(name, result, run_id=number * 10, started=started)])


class BrokenPipeline(unittest.TestCase):
    """SF-10."""

    def made(self, gh: FakeGh) -> bool:
        return bool(gh.ran(r"^issue create"))

    def test_sf10_a_check_nobody_requires_gives_one_issue_and_stops_no_landing(self) -> None:
        gh = world([broken(n) for n in (1, 2, 3)], {n: setup_log(took=n) for n in (1, 2, 3)})
        queue = passed(gh)
        self.assertEqual(len(gh.ran(r"^issue create")), 1)
        self.assertIn(f"RIVET: {SETUP} is broken for every pull request", gh.ran(r"^issue create")[0])
        for said in ("web needs Node.js", "actions/runs/10/job/101", "not a required check", "#1, #2, #3"):
            self.assertIn(said, gh.bodies[0])
        self.assertFalse(set(queue.reasons) & {1, 2, 3})
        self.assertFalse(gh.ran(r"^run rerun"))

    def test_sf10_a_check_that_counts_holds_them_as_blocked(self) -> None:
        gh = world([broken(n, name=CHECK) for n in (1, 2, 3)], {n: setup_log() for n in (1, 2, 3)})
        queue = passed(gh)
        for n in (1, 2, 3):
            self.assertIn(f"blocked by #50: {CHECK} is broken for every pull request", queue.reasons[n].text)

    def test_sf10_what_is_not_the_pipelines_fault(self) -> None:
        three = [broken(n) for n in (1, 2, 3)]
        same = {n: setup_log() for n in (1, 2, 3)}
        shared = {n: ["src/one.py"] for n in (1, 2, 3)}
        later = "2026-12-14T13:30:00Z"
        for why, gh in {
            "two are too few": world(three[:2], same),
            "each says something else": world(three, {n: setup_log(f"src/mod_{w}.py: unused import")
                                                      for n, w in ((1, "a"), (2, "b"), (3, "c"))}),
            "only an exit code": world(three, {n: log("##[error]Process completed with exit code 1.") for n in (1, 2, 3)}),
            "they change one file": world(three, same, files=shared),
            "it passed elsewhere since": world([*three, broken(4, result="SUCCESS", started=later)], same),
        }.items():
            passed(gh)
            self.assertFalse(self.made(gh), why)

    def test_sf10_main_passed_it_since(self) -> None:
        gh = world([broken(n, name=CHECK) for n in (1, 2, 3)], {n: setup_log() for n in (1, 2, 3)},
                   main_passed="2026-12-14T13:30:00Z")
        passed(gh)
        self.assertFalse(self.made(gh))

    def test_sf10_known_is_not_written_again_and_closes_after_a_pass(self) -> None:
        known = {"key": f"pipeline:{SETUP}", "pulls": [1, 2, 3]}
        logs = {n: setup_log() for n in (1, 2, 3)}
        gh = world([broken(n) for n in (1, 2, 3)], logs, incident=known)
        passed(gh)
        self.assertFalse(gh.ran(r"^issue (create|edit|close)"))
        self.assertFalse(gh.ran(r"actions/jobs/\d+01/logs"))
        gh = world([broken(1), broken(2), broken(3, result="SUCCESS", started="2026-12-14T13:30:00Z")], logs, incident=known)
        passed(gh)
        self.assertEqual(len(gh.ran(r"^issue close 50")), 1)
        self.assertFalse(self.made(gh))

    def test_sf10_the_words_and_the_files_compared(self) -> None:
        self.assertEqual(last_words(setup_log(took=4)), last_words(setup_log(took=31)))
        self.assertEqual(last_words(log("##[error]Process completed with exit code 1.")), ())
        self.assertEqual(last_words("no error line"), ())
        self.assertEqual(last_words(TEST_LOG), (TEST,))
        self.assertEqual(apart({1: ["a.py"], 2: ["a.py", "b.py"], 3: ["c.py"], 4: ["d.py", "CHANGES.md"], 5: ["CHANGES.md"]}),
                         [1, 3, 4, 5])


class SupersededRuns(unittest.TestCase):
    """SF-9."""

    def rows(self, newer: dict) -> dict[str, str]:
        old = {**run("Integration", "CANCELLED", run_id=100), "workflowName": "CI"}
        return {row.name: row.state for row in check_rows([old, {"workflowName": "CI", **newer}])}

    def test_sf9_the_newer_run_decides(self) -> None:
        self.assertNotIn("Integration", self.rows(run("Frontend", run_id=200)))
        going = self.rows(run("Frontend", None, status="IN_PROGRESS", run_id=200))
        self.assertEqual(going["Integration"], "pending")

    def test_sf9_a_cancelled_newest_run_still_counts(self) -> None:
        self.assertEqual(self.rows(run("Frontend", run_id=50))["Integration"], "infra")
        self.assertEqual(self.rows({**run("Frontend", run_id=200), "workflowName": "Other"})["Integration"], "infra")


if __name__ == "__main__":
    unittest.main()
