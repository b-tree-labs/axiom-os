"""The batch test: ready pull requests are tested together with main before any of them lands.

Acceptance:
  BT-1 Off unless the caller names the checks that judge a batch.
  BT-2 One pull request alone lands as before; two or more are merged, oldest first, onto
       main's head on one `rivet-queue/` branch, which is pushed once, and none lands yet.
  BT-3 While the branch is tested nothing lands and nothing new is built.
  BT-4 Green: the members land in order, only at the tested heads and only on the tested main.
  BT-5 Red with a named test: the first half is tested next; a batch of 8 takes at most three
       more runs; the one left is held on its own head and the others land.
  BT-6 Red with no named test is run once more, then blames nobody: one lands as before.
  BT-7 A branch whose checks never start does not stop landing for ever.
  BT-8 Only a `rivet-queue/` branch carrying RIVET's own record is ever deleted.
  BT-9 A main that moved throws the result away. So does a member that changed, unless what was
       tested of it is unrelated to the others: then they still land.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))
sys.path.insert(0, str(ACTION / "tests"))

import pytest  # noqa: E402
import rivet_batch  # noqa: E402
import rivet_queue  # noqa: E402
import rivet_wake  # noqa: E402
from rivet_queue import Queue, load_queue_config  # noqa: E402
from test_rivet_queue import Cmd, fail, ok, pr, rest_run  # noqa: E402

NOW = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
R = "repos/octo/widgets"
SUITE = "Backend unit tests"


class Hub:
    """Just enough of GitHub: refs, commits, merges, checks and logs. Trees are sets of numbers."""

    def __init__(self, numbers, *, bad=(), log="FAILED tests/unit/test_a.py::test_x - boom", conflicts=(), denied=()):
        self.pulls = {n: pr(n) for n in numbers}
        self.trees = {"main0": frozenset()}
        self.messages: dict[str, str] = {}
        self.dates: dict[str, datetime] = {}
        self.refs = {"heads/main": "main0"}
        self.checks: dict[str, list[dict]] = {}
        self.attempts: dict[str, int] = {}
        self.bad, self.log, self.conflicts = set(bad), log, set(conflicts)
        self.denied = set(denied)
        self.unreadable = ""
        self.files: dict[int, list[str]] = {}
        self.running: set[str] = set()
        self.now = NOW
        self.pushed: list[str] = []
        self.suite_runs: list[frozenset] = []
        self.merged: list[int] = []
        self.calls: list[str] = []
        self.serial = 0
        self.autostart = True

    # ---- the forge

    def _new(self, prefix: str) -> str:
        self.serial += 1
        return f"{prefix}{self.serial}"

    def _suite(self, sha: str, conclusion: str | None) -> None:
        run_id = self.attempts.setdefault("n", 900) + 1
        self.attempts["n"] = run_id
        self.attempts[str(run_id)] = 1
        status = "completed" if conclusion else "in_progress"
        self.checks[sha] = [rest_run(SUITE, conclusion, status=status, run_id=run_id)]

    def finish_suite(self) -> None:
        """Every running suite ends as its tree deserves."""
        for sha, rows in self.checks.items():
            for row in rows:
                if row["status"] != "completed":
                    row["status"] = "completed"
                    row["conclusion"] = "failure" if self.trees[sha] & self.bad else "success"
                    self.suite_runs.append(self.trees[sha])

    def branch(self) -> str:
        found = [r for r in self.refs if r.startswith("heads/rivet-queue/")]
        assert len(found) <= 1, found
        return found[0] if found else ""

    def members(self) -> frozenset:
        return self.trees[self.refs[self.branch()]] if self.branch() else frozenset()

    def __call__(self, args: list[str]) -> Cmd:
        line = " ".join(args)
        self.calls.append(line)
        if self.unreadable and self.unreadable in line:
            return fail("API rate limit exceeded (HTTP 403)")
        field = dict(a.split("=", 1) for a in args if "=" in a and not a.startswith("."))
        if line == f"api {R} --jq .default_branch":
            return ok("main\n")
        if line.startswith(f"api {R}/commits/main --jq"):
            return ok({"sha": self.refs["heads/main"], "date": "2026-12-20T00:00:00Z"})
        if line.startswith(f"api {R}/git/ref/heads/main"):
            return ok(self.refs["heads/main"] + "\n")
        if line.startswith("api graphql"):
            def nodes(prefix):
                return [{"name": r.removeprefix(prefix), "target": {
                    "oid": s, "message": self.messages.get(s, "hand made"),
                    "committedDate": self.dates.get(s, NOW).isoformat()}}
                    for r, s in self.refs.items() if r.startswith(prefix)]

            return ok({"queue": nodes("heads/rivet-queue/"), "marks": nodes("heads/rivet-build/")})
        if m := re.match(rf"api {R}/commits/(\w+)/check-runs\?per_page", line):
            return ok(self.checks.get(m[1], [rest_run(SUITE)] if m[1] == "main0" else []))
        if re.match(rf"api {R}/commits/\w+/check-runs\?check_name", line):
            return ok([])
        if m := re.match(rf"api {R}/actions/runs/(\d+) --jq .status", line):
            return ok("in_progress\n" if m[1] in self.running else "completed\n")
        if m := re.match(rf"api {R}/actions/runs/(\d+) ", line):
            return ok(f"{self.attempts.get(m[1], 1)}\n")
        if re.match(rf"api {R}/actions/jobs/\d+/logs", line):
            return ok(self.log)
        if m := re.match(r"run rerun (\d+)", line):
            self.attempts[m[1]] = 2
            for rows in self.checks.values():
                for row in rows:
                    if f"/runs/{m[1]}/" in row["details_url"]:
                        row.update(status="in_progress", conclusion=None)
            return ok()
        if line.startswith(f"api -X POST {R}/git/refs"):
            ref = field["ref"].removeprefix("refs/")
            if ref in self.refs:
                return fail("Reference already exists (HTTP 422)")
            self.refs[ref] = field["sha"]
            if ref.startswith("heads/rivet-queue/"):
                self.pushed.append(ref)
                if self.autostart:
                    self._suite(field["sha"], None)
            return ok()
        if line.startswith(f"api -X POST {R}/merges"):
            number = int(re.sub(r"\D", "", field["head"]))
            if number in self.denied:
                return fail("refusing to allow a GitHub App to create or update workflow (HTTP 403)")
            if number in self.conflicts:
                return fail("gh: Merge conflict (HTTP 409)")
            ref = "heads/" + field["base"]
            sha = self._new("merge")
            self.trees[sha] = self.trees[self.refs[ref]] | {number}
            self.refs[ref] = sha
            return ok({"sha": sha, "tree": "t" + sha})
        if line.startswith(f"api -X POST {R}/git/commits"):
            sha = self._new("tip")
            self.trees[sha] = self.trees[field["parents[]"]]
            assert field["tree"] == "t" + field["parents[]"]
            self.messages[sha] = field["message"]
            self.dates[sha] = self.now
            return ok(sha + "\n")
        if m := re.match(rf"api -X DELETE {R}/git/refs/(\S+)", line):
            del self.refs[m[1]]
            return ok()
        if line.startswith(f"api -X POST {R}/check-runs"):
            payload = json.loads(Path(args[-1]).read_text())
            if payload["name"] == rivet_batch.CHECK:
                row = next(p for p in self.pulls.values() if p["headRefOid"] == payload["head_sha"])
                row["statusCheckRollup"] = [*row["statusCheckRollup"], {
                    "__typename": "CheckRun", "name": payload["name"], "status": "COMPLETED",
                    "conclusion": payload["conclusion"].upper(), "startedAt": "2026-12-26T12:00:00Z", "detailsUrl": ""}]
                row["blame"] = payload["output"]["summary"]
            return ok({})
        if re.match(rf"api -X POST {R}/actions/runs/\d+/cancel", line):
            return ok()
        if line.startswith("pr list --repo octo/widgets --state open"):
            return ok([p for p in self.pulls.values() if p["state"] == "OPEN"])
        if m := re.match(r"pr view (\d+) ", line):
            return ok(self.pulls[int(m[1])])
        if re.match(rf"api {R}/pulls/\d+/reviews", line):
            return ok([])
        if m := re.match(rf"api {R}/pulls/(\d+)/files", line):
            return ok(self.files.get(int(m[1]), ["docs/a.md"]))
        if m := re.match(rf"api {R}/compare/main0\.\.\.sha(\d+) --jq \[", line):
            return ok(self.files.get(int(m[1]), ["docs/a.md"]))
        if line.startswith(f"api {R}/compare/main..."):
            return ok("identical\n") if "--jq .status" in line else ok({"behind": 0})
        return fail(f"no route for {line}")

    def land(self, number: int) -> None:
        sha = self._new("landed")
        self.trees[sha] = self.trees[self.refs["heads/main"]] | {number}
        self.refs["heads/main"] = sha
        self.checks[sha] = [rest_run(SUITE)]
        self.pulls[number].update(state="MERGED", mergeCommit={"oid": sha})
        self.merged.append(number)


def cfg(**over):
    base = load_queue_config(
        {}, {"RIVET_LAND_CHECKS": SUITE, "RIVET_BATCH_SIZE": "8", "RIVET_BATCH_TEST_CHECKS": SUITE}, flaky=())
    return replace(base, shared_failures=False, **over)


def one_pass(hub: Hub, *, config=None, refuse=(), focus=None, writes=True, before=None) -> Queue:
    """What rivet_remind does in one landing pass."""
    q = Queue(hub, "octo/widgets", config or cfg(), now=hub.now, required_reader=lambda b: (SUITE,),
              allowed=frozenset({"merge", "rerun", "update_branch"}), writes=writes)
    q.prepare(focus)
    q.batch.sleep = lambda _s: None
    q.said = {}
    for number in sorted(q.rows):
        if number in q.excluded or number in refuse:
            continue
        if before:
            before(number)
        why = q.may_land(number, f"sha{number}")
        q.said[number] = why
        if not why:
            hub.land(number)
            q.landed(number, f"sha{number}")
    q.batch.finish()
    return q


def settle(hub: Hub, passes: int = 14, **kw) -> None:
    for _ in range(passes):
        one_pass(hub, **kw)
        hub.finish_suite()


def test_bt1_off_by_default_and_the_config_can_name_the_checks():
    off = load_queue_config({}, {}, flaky=())
    assert off.batch_checks == ()
    hub = Hub([1, 2])
    one_pass(hub, config=replace(cfg(), batch_checks=()))
    assert hub.merged == [1, 2] and not hub.pushed
    on = load_queue_config({"queue": {"batch_test_checks": ["Unit"]}}, {}, flaky=())
    assert [p.pattern for p in on.batch_checks] == ["Unit"]


def test_bt2_one_alone_lands_as_before():
    hub = Hub([1])
    one_pass(hub)
    assert hub.merged == [1] and not hub.pushed


def test_bt2_two_or_more_are_tested_together_first_with_one_push():
    hub = Hub([1, 2, 3])
    q = one_pass(hub)
    assert hub.merged == []
    assert len(hub.pushed) == 1
    assert hub.members() == {1, 2, 3}
    assert not [r for r in hub.refs if r.startswith("heads/rivet-build/")]
    assert "#1, #2, #3" in q.reasons[2].text and q.reasons[2].kind == "queued"


def test_bt2_what_the_lander_refuses_is_never_in_the_batch():
    hub = Hub([1, 2, 3])
    one_pass(hub, refuse={2})
    assert hub.members() == {1, 3}


def test_bt2_a_conflict_with_one_ahead_is_left_out_and_says_so():
    hub = Hub([1, 2, 3], conflicts={2})
    q = one_pass(hub)
    assert hub.members() == {1, 3}
    assert "conflicts" in q.reasons[2].text


def test_bt2_no_more_than_the_batch_size():
    hub = Hub(range(1, 12))
    one_pass(hub)
    assert hub.members() == set(range(1, 9))


def test_bt2_without_leave_to_write_nothing_is_built():
    hub = Hub([1, 2])
    one_pass(hub, writes=False)
    assert not hub.pushed


def test_bt3_nothing_lands_or_is_built_while_the_batch_is_tested():
    hub = Hub([1, 2])
    one_pass(hub)
    hub.pulls[3] = pr(3)
    q = one_pass(hub)
    one_pass(hub, focus=3)
    assert hub.merged == [] and len(hub.pushed) == 1
    assert "next batch" in q.said[3]


def test_bt3_when_github_does_not_answer_nothing_lands_or_is_built():
    hub = Hub([1, 2])
    one_pass(hub)
    hub.unreadable = "api graphql"
    q = one_pass(hub)
    assert "could not read" in q.said[1]
    assert hub.merged == [] and len(hub.pushed) == 1 and hub.branch()


def test_the_branches_and_their_records_are_one_read():
    hub = Hub([1, 2])
    one_pass(hub)
    hub.calls.clear()
    one_pass(hub)
    assert len([c for c in hub.calls if "rivet-queue" in c or "/git/" in c]) == 1


def test_bt4_green_lands_all_and_the_next_batch_starts_at_once():
    hub = Hub([1, 2])
    one_pass(hub)
    hub.pulls[3], hub.pulls[4] = pr(3), pr(4)
    hub.finish_suite()
    one_pass(hub)
    assert hub.merged == [1, 2]
    assert hub.members() == {1, 2, 3, 4}
    assert len(hub.pushed) == 2


def test_bt4_main_ends_on_the_tree_that_was_tested():
    hub = Hub([1, 2, 3])
    settle(hub, 2)
    assert hub.trees[hub.refs["heads/main"]] == hub.suite_runs[-1]
    assert not hub.branch()


def test_bt4_main_moving_during_the_pass_stops_the_rest():
    hub = Hub([1, 2])
    one_pass(hub)
    hub.finish_suite()

    def someone(number):
        if number == 2:
            hub.trees["other"] = frozenset({99})
            hub.refs["heads/main"] = "other"

    q = one_pass(hub, before=someone)
    assert hub.merged == [1]
    assert "main moved" in q.said[2]
    assert not hub.branch()


def test_bt4_only_the_next_tested_member_waits_and_only_on_the_tested_main():
    hub = Hub([1, 2, 3])
    one_pass(hub)
    hub.finish_suite()
    slept = []
    q = Queue(hub, "octo/widgets", cfg(), now=hub.now, required_reader=lambda b: (SUITE,),
              allowed=frozenset({"merge", "rerun", "update_branch"}), writes=True)
    q.prepare(None)
    q.batch.sleep = slept.append
    assert not q.wait_for(2, "sha2") and not q.wait_for(1, "another head")
    assert slept == []
    while q.wait_for(1, "sha1"):
        pass
    assert 60 <= sum(slept) <= 120
    q.batch.landed(hub.refs["heads/main"])  # the next member gets its own wait
    assert q.wait_for(1, "sha1")
    hub.refs["heads/main"] = "someone else"
    assert not q.wait_for(1, "sha1")


def test_bt4_a_member_the_lander_now_refuses_frees_the_others():
    hub = Hub([1, 2, 3])
    one_pass(hub)
    hub.finish_suite()
    one_pass(hub, refuse={1})
    assert hub.merged == []
    assert hub.members() == {2, 3}


def test_bt4_a_green_batch_waits_while_main_is_busy_and_is_kept():
    hub = Hub([1, 2])
    one_pass(hub)
    hub.finish_suite()
    hub.checks["main0"] = [rest_run(SUITE, None, status="in_progress")]
    one_pass(hub)
    assert hub.merged == [] and hub.branch() and len(hub.pushed) == 1
    hub.checks["main0"] = [rest_run(SUITE)]
    one_pass(hub)
    assert hub.merged == [1, 2]


def _main_running(hub: Hub) -> None:
    hub.checks[hub.refs["heads/main"]] = [rest_run(SUITE, None, status="in_progress")]


def _main_done(hub: Hub, conclusion: str = "success") -> None:
    hub.checks[hub.refs["heads/main"]] = [rest_run(SUITE, conclusion, run_id=5)]
    hub.attempts["5"] = 2


def test_a_merge_by_someone_else_costs_no_idle_wait():
    """SoilMetrix, 2026-12-30: one ended a batch, and no other started until main's checks ended."""
    hub = Hub([1, 2, 9])
    one_pass(hub)
    hub.land(9)
    _main_running(hub)
    q = one_pass(hub)
    assert hub.merged == [9] and len(hub.pushed) == 2 and hub.members() == {1, 2, 9}
    assert "main's checks are running" in q.said[1]
    hub.finish_suite()
    _main_running(hub)
    one_pass(hub)
    assert hub.merged == [9] and len(hub.pushed) == 2  # tested, and still waits for main
    _main_done(hub)
    one_pass(hub)
    assert hub.merged == [9, 1, 2] and len(hub.pushed) == 2


def test_a_batch_tested_while_main_ran_does_not_land_on_a_red_main():
    hub = Hub([1, 2])
    _main_running(hub)
    one_pass(hub)
    assert hub.members() == {1, 2}
    hub.finish_suite()
    _main_done(hub, "failure")
    one_pass(hub)
    assert hub.merged == []


def _urgent(hub: Hub, number: int, label: str = "urgent") -> None:
    hub.pulls[number] = pr(number, labels=[{"name": label}])


def test_the_others_fill_the_run_of_an_urgent_one():
    """SoilMetrix, 2026-12-30: forty waited while urgent ones were tested two at a time."""
    hub = Hub([1, 2, 3, 4])
    _urgent(hub, 4)
    one_pass(hub, config=cfg(batch_size=3))
    assert 4 in hub.members() and len(hub.members()) == 3
    settle(hub, passes=6)
    assert set(hub.merged) == {1, 2, 3, 4}


def test_an_urgent_one_in_a_bad_run_is_cleared_first_and_does_not_start_over():
    hub = Hub([1, 2, 3, 4], bad={1})
    _urgent(hub, 4)
    one_pass(hub)
    assert hub.members() == {1, 2, 3, 4}
    hub.finish_suite()
    one_pass(hub)
    assert 4 in hub.members() and len(hub.members()) == 2, "its half is tested next"
    settle(hub, passes=20)
    assert set(hub.merged) == {2, 3, 4} and "blame" in hub.pulls[1]
    assert len(hub.pushed) <= 5


def test_a_hotfix_is_tested_next_and_alone():
    """SoilMetrix, 2026-12-30: production was down, and the fix would have waited behind seven."""
    hub = Hub([1, 2, 3])
    _urgent(hub, 3, "hotfix")
    one_pass(hub, refuse={1})
    assert hub.members() == {3}
    settle(hub, passes=5)
    assert hub.merged[0] == 3 and set(hub.merged) == {1, 2, 3}


def test_an_urgent_one_takes_the_place_of_a_batch_being_tested():
    hub = Hub([1, 2])
    one_pass(hub)
    assert hub.members() == {1, 2}
    _urgent(hub, 3)
    q = one_pass(hub)
    assert hub.members() == {3} and any("/cancel" in c for c in hub.calls), "the old test is stopped"
    assert "urgent" in q.said[3]
    one_pass(hub)
    assert hub.members() == {3} and len(hub.pushed) == 2, "it does not start over while it is tested"
    settle(hub, passes=6)
    assert hub.merged[0] == 3 and set(hub.merged) == {1, 2, 3}


def test_a_batch_that_passed_lands_before_an_urgent_one():
    hub = Hub([1, 2])
    one_pass(hub)
    hub.finish_suite()
    _urgent(hub, 3)
    one_pass(hub)
    assert hub.merged == [1, 2]


def test_an_urgent_one_interrupts_the_search_for_a_bad_one():
    hub = Hub([1, 2, 3, 4], bad={2})
    one_pass(hub)
    hub.finish_suite()
    _urgent(hub, 5)
    one_pass(hub)
    assert hub.members() == {5}
    settle(hub, passes=20)
    assert hub.merged[0] == 5 and set(hub.merged) == {1, 3, 4, 5} and "blame" in hub.pulls[2]


class Dated(Hub):
    """The tests broke on every tree at once, main's too: a date moved under them."""

    def __init__(self, numbers, *, cured=False, **kw):
        super().__init__(numbers, **kw)
        self.broken, self.cured = True, cured

    def finish_suite(self) -> None:
        on_main = {self.refs["heads/main"]}
        for sha, rows in self.checks.items():
            for row in rows:
                if row["status"] != "completed":
                    good = self.cured if sha in on_main else not self.broken
                    row.update(status="completed", conclusion="success" if good else "failure")

    def __call__(self, args):
        line = " ".join(args)
        if m := re.match(rf"api {R}/commits/sha(\d+)/check-runs\?check_name=RIVET%20batch%20test", line):
            row = self.pulls[int(m[1])]
            return ok([{"id": 7000 + int(m[1]), "summary": row["blame"]}] if "blame" in row else [])
        if m := re.match(rf"api -X PATCH {R}/check-runs/(\d+) -f conclusion=neutral", line):
            self.pulls[int(m[1]) - 7000]["statusCheckRollup"][-1]["conclusion"] = "NEUTRAL"
            return ok({})
        return super().__call__(args)


def _one_blamed_then_others(**kw) -> Dated:
    hub = Dated([1, 2, 3], **kw)
    main = hub.refs["heads/main"]
    hub.checks[main] = [rest_run(SUITE, run_id=5)]
    hub.attempts["5"] = 1
    for refuse in ({2, 3}, {2, 3}):  # alone first, as on the day
        one_pass(hub, config=cfg(batch_alone_paths=(re.compile("docs/"),)), refuse=refuse)
        hub.finish_suite()
    assert rivet_batch.blamed(hub.pulls[1]["statusCheckRollup"])
    one_pass(hub)
    assert hub.members() == {2, 3}
    hub.finish_suite()
    return hub


def test_the_same_failure_without_a_common_member_tests_main_and_clears_the_one_blamed(capsys):
    """SoilMetrix, 2027-01-01: the year changed, six batches failed alike and two were blamed."""
    hub = _one_blamed_then_others()
    built = len(hub.pushed)
    one_pass(hub)
    assert "run rerun 5" in " ".join(hub.calls) and len(hub.pushed) == built
    assert "also failed with #1, which is not in it" in capsys.readouterr().out
    assert not rivet_batch.blamed(hub.pulls[1]["statusCheckRollup"])
    hub.finish_suite()
    q = one_pass(hub)
    assert q.main.state == "red" and hub.merged == [] and len(hub.pushed) == built
    assert not any(rivet_batch.blamed(row["statusCheckRollup"]) for row in hub.pulls.values())


def test_when_main_passes_again_the_search_goes_on():
    hub = _one_blamed_then_others(cured=True)
    built = len(hub.pushed)
    one_pass(hub)
    hub.finish_suite()
    one_pass(hub)
    assert len(hub.pushed) == built + 1 and len(hub.members()) == 1
    assert sum("run rerun 5" in call for call in hub.calls) <= 2, "main is asked once"


def test_another_failure_than_the_one_blamed_does_not_ask_main():
    hub = _one_blamed_then_others()
    hub.log = "FAILED tests/unit/test_b.py::test_y - boom"
    one_pass(hub)
    assert not any("run rerun" in call for call in hub.calls)
    assert rivet_batch.blamed(hub.pulls[1]["statusCheckRollup"]) and len(hub.members()) == 1


def test_nobody_is_blamed_for_a_main_someone_else_broke():
    hub = Hub([1, 2])
    hub.trees["broken"] = frozenset({9})
    hub.refs["heads/main"], hub.bad = "broken", {9}
    _main_running(hub)
    hub.files[1] = ["app/x.py"]
    config = cfg(batch_alone_paths=(re.compile("^app/"),))
    one_pass(hub, config=config, refuse={2})
    assert hub.members() == {1, 9}  # a batch of one, on the broken main
    for sha, rows in hub.checks.items():
        if sha != "broken":
            for row in rows:
                row.update(status="completed", conclusion="failure")
    one_pass(hub, config=config, refuse={2})
    _main_done(hub, "failure")
    one_pass(hub, config=config, refuse={2})
    assert not any("blame" in pull for pull in hub.pulls.values()) and hub.merged == []
    hub.trees["fixed"] = frozenset()
    hub.refs["heads/main"], hub.bad = "fixed", set()
    _main_done(hub)
    settle(hub, passes=4, config=config)
    assert set(hub.merged) == {1, 2}


def test_the_search_for_a_bad_one_waits_for_main_and_keeps_its_place():
    hub = Hub([1, 2, 3, 4], bad={3})
    one_pass(hub)
    hub.finish_suite()
    _main_running(hub)
    for _ in range(3):
        one_pass(hub)
    assert len(hub.pushed) == 1 and not any("blame" in p for p in hub.pulls.values())
    _main_done(hub)
    settle(hub)
    assert set(hub.merged) == {1, 2, 4} and "blame" in hub.pulls[3]


def test_while_main_runs_one_alone_and_one_the_lander_refuses_are_not_tested():
    hub = Hub([1])
    _main_running(hub)
    one_pass(hub)
    assert not hub.pushed
    hub = Hub([1, 2, 3])
    _main_running(hub)
    one_pass(hub, refuse={2})
    assert hub.members() == {1, 3}


def test_bt5_every_position_of_one_bad_pull_request_in_eight():
    for bad in range(1, 9):
        hub = Hub(range(1, 9), bad={bad})
        settle(hub)
        assert sorted(hub.merged) == [n for n in range(1, 9) if n != bad], bad
        assert hub.pulls[bad]["state"] == "OPEN"
        assert "test_a.py::test_x" in hub.pulls[bad]["blame"]
        assert [n for n in hub.pulls if "blame" in hub.pulls[n]] == [bad]
        # Main never took a bad tree.
        assert bad not in hub.trees[hub.refs["heads/main"]]


def test_bt5_at_most_three_more_runs_find_the_bad_one():
    for bad in range(1, 9):
        hub = Hub(range(1, 9), bad={bad})
        for _ in range(14):
            one_pass(hub)
            if "blame" in hub.pulls[bad]:
                break
            hub.finish_suite()
        assert "blame" in hub.pulls[bad]
        assert len(hub.suite_runs) <= 4, (bad, hub.suite_runs)


def test_bt5_two_bad_ones_are_both_found():
    hub = Hub(range(1, 9), bad={3, 6})
    settle(hub, 24)
    assert sorted(hub.merged) == [1, 2, 4, 5, 7, 8]
    assert "blame" in hub.pulls[3] and "blame" in hub.pulls[6]


def test_bt5_a_new_head_is_tried_again():
    hub = Hub([1, 2, 3], bad={2})
    settle(hub)
    assert sorted(hub.merged) == [1, 3]
    q = one_pass(hub)
    assert q.reasons[2].kind == "held" and "batch test" in q.reasons[2].text
    hub.bad.clear()
    hub.pulls[2] = pr(2)
    one_pass(hub)
    assert sorted(hub.merged) == [1, 2, 3]


def test_bt6_no_named_test_is_run_again_then_blames_nobody():
    hub = Hub([1, 2, 3], bad={2}, log="##[error]The job was not started because of the budget")
    one_pass(hub)
    hub.finish_suite()
    q = one_pass(hub)
    assert [c for c in hub.calls if c.startswith("run rerun")]
    assert hub.merged == [] and "tested" in q.said[1]
    hub.finish_suite()
    q = one_pass(hub)
    assert hub.merged == [1]
    assert not [p for p in hub.pulls.values() if "blame" in p]
    assert not hub.branch()
    assert "the code was not the reason" in q.notice()


def test_bt6_a_build_that_fails_twice_is_searched_for_like_a_test():
    hub = Hub([1, 2, 3, 4], bad={3}, log="> Task :app:compile FAILED\n##[error]Process completed with exit code 1.")
    for _ in range(14):
        one_pass(hub)
        hub.finish_suite()
    assert sorted(hub.merged) == [1, 2, 4]
    assert SUITE in hub.pulls[3]["blame"]


def test_one_alone_that_changes_batch_only_paths_is_a_batch_of_one():
    config = replace(cfg(), batch_alone_paths=(re.compile("^services/mobile/"),))
    hub = Hub([1])
    hub.files[1] = ["services/mobile/app.json"]
    one_pass(hub, config=config, focus=1)
    assert hub.merged == [] and not hub.pushed  # a report on one pull request never builds
    settle(hub, 2, config=config)
    assert hub.merged == [1] and len(hub.pushed) == 1
    other = Hub([2])
    one_pass(other, config=config)
    assert other.merged == [2] and not other.pushed


def test_bt6_the_old_failure_of_a_job_that_waits_to_run_again_is_not_a_result():
    hub = Hub([1, 2], bad={2})
    one_pass(hub)
    hub.finish_suite()
    run_id = str(hub.attempts["n"])
    hub.attempts[run_id] = 2
    hub.running = {run_id}
    one_pass(hub)
    assert hub.branch() and len(hub.pushed) == 1
    hub.running = set()
    one_pass(hub)
    assert len(hub.pushed) == 2


def test_bt7_one_github_will_not_merge_is_left_out_and_lands_when_alone():
    hub = Hub([1, 2, 3], denied={2})
    one_pass(hub)
    assert hub.members() == {1, 3}
    settle(hub, 4)
    assert sorted(hub.merged) == [1, 2, 3]


def test_bt7_when_no_batch_can_be_built_landing_goes_on_one_at_a_time():
    hub = Hub([1, 2, 3], denied={1, 2, 3})
    one_pass(hub)
    assert hub.merged == []
    q = one_pass(hub)
    assert hub.merged == [1] and "no batch could be built" in q.notice()
    settle(hub, 6)
    assert sorted(hub.merged) == [1, 2, 3]
    one_pass(hub)
    assert [r for r in hub.refs if r != "heads/main"] == []


def test_bt7_checks_that_never_start_do_not_stop_landing():
    hub = Hub([1, 2])
    hub.autostart = False
    one_pass(hub)
    one_pass(hub)
    assert hub.merged == []
    hub.now = NOW + timedelta(minutes=20)
    q = one_pass(hub)
    assert hub.merged == [1]
    assert "never ran" in q.notice()


def test_bt8_a_branch_without_rivets_record_is_left_alone():
    hub = Hub([1, 2])
    hub.refs["heads/rivet-queue/mine"] = "handmade"
    q = one_pass(hub)
    assert "heads/rivet-queue/mine" in hub.refs
    assert q.batch.built
    assert not [c for c in hub.calls if "DELETE" in c and "rivet-build/" not in c]


def _apart(numbers=(1, 2, 3), *, second="docs/plan.md") -> Hub:
    """A finished batch whose second member is about to change."""
    hub = Hub(list(numbers))
    hub.files = {n: [f"services/part{n}/a.py"] for n in numbers}
    hub.files[2] = [second]
    return hub


def _push(hub: Hub) -> None:
    hub.pulls[2]["headRefOid"] = "newsha2"


def _close(hub: Hub) -> None:
    hub.pulls[2]["state"] = "CLOSED"


@pytest.mark.parametrize("change", [_push, _close])
def test_bt9_the_others_land_when_an_unrelated_member_changed(change):
    hub = _apart()
    one_pass(hub)
    hub.finish_suite()
    change(hub)
    one_pass(hub)
    assert hub.merged == [1, 3]
    assert len(hub.pushed) == 1  # main's own run tests the new tree before the next batch


def test_bt9_a_member_that_changes_mid_run_does_not_stop_the_run():
    hub = _apart()
    one_pass(hub)
    _push(hub)
    q = one_pass(hub)
    assert hub.merged == [] and len(hub.pushed) == 1
    assert "/cancel" not in "\n".join(hub.calls)
    assert q.said[2]  # the new head was in no test, so it does not land
    hub.finish_suite()
    one_pass(hub)
    assert hub.merged == [1, 3]


def test_bt9_what_counts_is_what_was_tested_not_the_new_push():
    """Its new head changes documents only, but the code it had was in the run."""
    hub = _apart(second="services/part1/b.py")
    one_pass(hub)
    hub.finish_suite()
    _push(hub)
    hub.files[2] = ["services/part1/b.py"]
    one_pass(hub)
    assert hub.merged == [] and len(hub.pushed) == 2
    assert any("compare/main0...sha2 " in c for c in hub.calls)


def test_bt9_a_run_that_failed_beside_a_changed_member_blames_nobody():
    hub = _apart()
    hub.bad = {2}
    one_pass(hub)
    hub.finish_suite()
    _push(hub)
    one_pass(hub)
    assert hub.merged == [] and not any("blame" in p for p in hub.pulls.values())
    assert len(hub.pushed) == 2


@pytest.mark.parametrize("off", [
    lambda h: setattr(h, "unreadable", "compare/main0...sha2"),
    lambda h: setattr(h, "unreadable", "pulls/1/files"),
])
def test_bt9_files_that_cannot_be_read_count_as_related(off):
    hub = _apart()
    one_pass(hub)
    hub.finish_suite()
    _push(hub)
    off(hub)
    one_pass(hub)
    assert hub.merged == []


def test_bt9_a_new_head_throws_the_result_away_when_the_files_may_matter():
    hub = Hub([1, 2, 3])
    hub.files = {n: ["services/one/a.py"] for n in (1, 2, 3)}
    one_pass(hub)
    hub.finish_suite()
    hub.pulls[2]["headRefOid"] = "newsha2"
    one_pass(hub)
    assert hub.merged == []
    assert len(hub.pushed) == 2


def test_bt9_main_moving_between_passes_throws_the_result_away():
    hub = Hub([1, 2, 9])
    one_pass(hub)
    hub.finish_suite()
    hub.land(9)
    one_pass(hub)
    assert hub.merged == [9]
    assert hub.members() == {1, 2, 9} and len(hub.pushed) == 2


def test_red_main_still_lets_the_fix_land_alone():
    hub = Hub([1, 2])
    hub.pulls[2]["labels"] = [{"name": "fixes-main"}]
    hub.checks["main0"] = [rest_run(SUITE, "failure", run_id=5)]
    hub.attempts["5"] = 2
    one_pass(hub)
    assert hub.merged == [2] and not hub.pushed


# ---- waking


def _wake(monkeypatch, *, refs, contexts=None, ready=1, main_running=False):
    row = {"number": 1, "isDraft": False, "headRefOid": "s", "updatedAt": "2026-12-26T12:00:00Z",
           "labels": {"nodes": []}, "commits": {"nodes": [{"commit": {"statusCheckRollup": {"contexts": {
               "nodes": contexts or [{"name": SUITE, "status": "COMPLETED", "conclusion": "SUCCESS"}]}}}}]}}
    data = {"data": {"repository": {"defaultBranchRef": {"name": "main", "target": {"oid": "m"}},
            "refs": {"nodes": refs}, "pullRequests": {"pageInfo": {"hasNextPage": False}, "nodes": [{**row, "number": n + 1} for n in range(ready)]}}}}
    runs = [rest_run(SUITE, None, status="in_progress") if main_running else rest_run(SUITE)]
    main = {"total_count": 1, "check_runs": runs}
    monkeypatch.setattr(rivet_wake, "_json", lambda args: data if args[1] == "graphql"
                        else main if "check-runs" in args[1] else [SUITE])
    for key, value in {"EVENT_NAME": "workflow_run", "WAKE_CONCLUSION": "success", "REPO": "o/r", "GH_TOKEN": "t",
                       "WAKE_TRIGGER_EVENT": "pull_request", "WAKE_HEAD_BRANCH": "x", "WAKE_LAND_CHECKS": SUITE}.items():
        monkeypatch.setenv(key, value)
    return rivet_wake.decide()


def test_wake_sleeps_while_a_batch_is_tested(monkeypatch):
    going = [{"name": "abc", "target": {"statusCheckRollup": {"state": "PENDING"}}}]
    assert _wake(monkeypatch, refs=going)[0] is False
    done = [{"name": "abc", "target": {"statusCheckRollup": {"state": "SUCCESS"}}}]
    assert _wake(monkeypatch, refs=done)[0] is True
    assert _wake(monkeypatch, refs=[{"name": "abc", "target": {"statusCheckRollup": None}}])[0] is True


def test_wake_for_an_urgent_one_while_another_batch_is_tested(monkeypatch):
    monkeypatch.setattr(rivet_wake, "_names", lambda node: ["urgent"])
    going = [{"name": "7-8-abc", "target": {"statusCheckRollup": {"state": "PENDING"}}}]
    assert _wake(monkeypatch, refs=going)[0] is True
    its_own = [{"name": "1-abc", "target": {"statusCheckRollup": {"state": "PENDING"}}}]
    assert _wake(monkeypatch, refs=its_own)[0] is False


def test_wake_starts_a_batch_while_main_runs_once(monkeypatch):
    monkeypatch.setenv("WAKE_BATCH_TEST_CHECKS", SUITE)
    assert _wake(monkeypatch, refs=[], ready=2, main_running=True)[0] is True
    assert _wake(monkeypatch, refs=[], ready=1, main_running=True)[0] is False
    tested = [{"name": "abc", "target": {"statusCheckRollup": {"state": "SUCCESS"}}}]
    assert _wake(monkeypatch, refs=tested, ready=2, main_running=True)[0] is False


def test_wake_sleeps_when_only_a_blamed_pull_request_is_left(monkeypatch):
    rows = [{"name": SUITE, "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": rivet_batch.CHECK, "status": "COMPLETED", "conclusion": "FAILURE"}]
    assert _wake(monkeypatch, refs=[], contexts=rows)[0] is False


# ---- wiring


def test_the_action_and_the_landing_pass_are_wired():
    action = (ACTION / "action.yml").read_text(encoding="utf-8")
    assert "RIVET_BATCH_TEST_CHECKS: ${{ inputs.batch-test-checks }}" in action
    assert "inputs.batch-test-checks" in next(x for x in action.splitlines() if "SKIP_QUEUE:" in x)
    remind = (ACTION / "scripts" / "rivet_remind.py").read_text(encoding="utf-8")
    assert remind.index("acted = _act(") < remind.index("queue.batch.finish()") < remind.index("queue.publish(")


def test_the_unchanged_check_sees_the_batch_finish():
    from test_rivet_unchanged import BASE, gql, key_of, run_state

    def with_refs(state):
        data = json.loads(gql(BASE))
        data["data"]["repository"]["refs"] = {"nodes": [
            {"name": "a", "target": {"oid": "t", "statusCheckRollup": {"state": state}}}]}
        return json.dumps(data)

    assert len({key_of(gql(BASE)), key_of(with_refs("PENDING")), key_of(with_refs("SUCCESS"))}) == 3
    # Checks that never started are given up by the clock, so that pass is never skipped.
    data = json.loads(with_refs("x"))
    data["data"]["repository"]["refs"]["nodes"][0]["target"]["statusCheckRollup"] = None
    assert run_state(json.dumps(data))["lookup"] == "false"
    assert run_state(with_refs("SUCCESS"))["lookup"] == "true"


def test_the_unchanged_check_sees_the_last_check_finish_after_one_failed():
    """GitHub says FAILURE from the first failed check on, so the state alone hides the finish."""
    from test_rivet_unchanged import BASE, gql, key_of
    from test_rivet_unchanged import pr as node

    def rollup(running):
        return {"state": "FAILURE", "contexts": {"checkRunCountsByState": [
            {"state": "FAILURE", "count": 1}, {"state": "IN_PROGRESS", "count": running}]}}

    def batch(running):
        data = json.loads(gql(BASE))
        data["data"]["repository"]["refs"] = {"nodes": [
            {"name": "a", "target": {"oid": "t", "statusCheckRollup": rollup(running)}}]}
        return json.dumps(data)

    def main(running):
        return gql(BASE, main={"oid": "m", "statusCheckRollup": rollup(running)})

    def pull(running):
        return gql([node(1, commits={"nodes": [{"commit": {"statusCheckRollup": rollup(running)}}]})])

    for state in (batch, main, pull):
        assert key_of(state(1)) != key_of(state(0)), state.__name__
        assert key_of(state(2)) == key_of(state(1)), state.__name__  # only the finish matters


# ---- a list GitHub does not give


@pytest.mark.parametrize("times", [2, 1])
def test_a_list_that_times_out_never_reads_as_nothing_open(times):
    """SoilMetrix, 2026-12-30: with fifty open the list timed out (HTTP 504), read as none open.
    A batch of eight that had passed was dropped, and each pass landed something else."""
    hub = Hub([1, 2, 3])
    _urgent(hub, 3)
    one_pass(hub)
    hub.finish_suite()
    branch, answer, left = hub.branch(), hub.__call__, [times]

    class Slow:
        def __call__(self, args):
            if args[:2] == ["pr", "list"] and "--state" in args and "open" in args and left[0]:
                left[0] -= 1
                return fail("HTTP 504: 504 Gateway Timeout")
            return answer(args)

        def __getattr__(self, name):
            return getattr(hub, name)

    if times == 2:
        with pytest.raises(rivet_queue.Unreadable):
            one_pass(Slow())
        assert hub.branch() == branch and hub.merged == [], "the tested batch is kept"
        one_pass(hub)
    else:
        one_pass(Slow())
    assert set(hub.merged) == {1, 2, 3} and len(hub.pushed) == 1


def test_the_list_does_not_ask_for_what_github_is_slow_to_work_out():
    hub = Hub([1, 2])
    one_pass(hub)
    listing = next(c for c in hub.calls if c.startswith("pr list") and "--state open" in c)
    assert "statusCheckRollup" not in listing and "merge" not in listing.lower()
