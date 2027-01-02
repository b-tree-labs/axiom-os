"""Main moved, but not near this change: a tested batch is kept, and a pull request whose own
full checks passed lands without a batch.

Acceptance:
  UR-1 One rule says whether two sets of files are unrelated, and names the file or rule if not.
  UR-2 A batch under test or green is kept while main's movement is unrelated to every member.
  UR-3 It is dropped, with the reason, when the movement is related, unreadable, too long or too old.
  UR-4 A member whose head changed never lands; main is read again before each merge.
  UR-5 After a kept batch lands nothing new is built: that main was never tested as a whole.
  UR-6 A pull request whose required and batch checks really ran and passed lands directly.
  UR-7 A skipped check, an early exit, a missing check or an unread job means the batch.
  UR-8 Those that land in one pass are unrelated to each other and to a batch under test.
  UR-9 The others still get their batch.
  UR-10 ``[queue] land_unrelated = false`` turns all of it off.
  UR-11 ``"files"`` drops two conditions of the rule and no other: the part of the repository,
        and ``batch_alone_paths`` as shared paths.
  UR-12 In ``"files"`` a pull request owes the batch checks its paths ask for, and nothing else.
  UR-13 In ``"files"`` main's movement counts from the push that started its checks. A time or a
        main that cannot be read means the batch.
  UR-15 A workflow that did not test the batch cannot matter to its result. One that did, or runs
        that cannot be read, drop it.
  UR-16 A batch is built on main as it is when it is built, not as it was when the pass began.
  UR-19 By parts too, a pull request whose checks ran with main as it is now lands directly.
  UR-20 Alone, and only waiting for main's own checks, it waits for them and is not tested again.
  UR-14 A package without the protected lists means the batch, never a crash.
"""

from __future__ import annotations

import copy
import re
import sys
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest

ACTION = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ACTION / "scripts"))
sys.path.insert(0, str(ACTION / "tests"))

import rivet_batch  # noqa: E402
import rivet_unrelated  # noqa: E402
from rivet_queue import load_queue_config  # noqa: E402
from test_rivet_batch import NOW, SUITE, Hub, R, _wake, cfg, one_pass  # noqa: E402
from test_rivet_queue import fail, ok, rest_run  # noqa: E402

API, WEB, JOBS = "services/api/a.py", "services/web/a.ts", "services/jobs/a.py"


class Moving(Hub):
    """A hub that knows which files each commit on main changed."""

    def __init__(self, files: dict[int, list[str]], **kw):
        super().__init__(list(files), **kw)
        self.files = {n: list(f) for n, f in files.items()}
        self.history: list[tuple[str, list[str]]] = [("main0", [])]
        self.steps: dict[str, list[str]] = {}
        self.extra_commits = 0
        self.status = ""
        #: When main moved, and when each pull request was pushed.
        self.moved_at: list[datetime] = []
        self.pushed_at: dict[int, datetime] = {}
        self.other_event: set[int] = set()
        #: The workflow files that ran on a batch.
        self.ran: list[str] = []

    def push(self, *files: str, state: str | None = "success", at: datetime = NOW) -> str:
        """Somebody merges by hand."""
        sha = self._new("other")
        self.trees[sha] = self.trees[self.refs["heads/main"]] | {sha}
        self.refs["heads/main"] = sha
        self.checks[sha] = [rest_run(SUITE, state, status="completed" if state else "in_progress")]
        self.history.append((sha, list(files)))
        self.moved_at.append(at)
        return sha

    def land(self, number: int) -> None:
        super().land(number)
        self.history.append((self.refs["heads/main"], self.files[number]))
        self.moved_at.append(NOW)

    def tested(self, *numbers: int, steps=("success",) * 5) -> None:
        """The suite really ran on these pull requests."""
        for n in numbers:
            self.pulls[n]["statusCheckRollup"] = copy.deepcopy(self.pulls[n]["statusCheckRollup"])
            self.pulls[n]["statusCheckRollup"][0]["detailsUrl"] = (
                f"https://github.com/octo/widgets/actions/runs/{n}/job/{n}")
            self.steps[str(n)] = list(steps)

    def __call__(self, args):
        line = " ".join(args)
        if m := re.match(rf"api {R}/compare/(\w+)\.\.\.(\w+) --jq \{{status", line):
            self.calls.append(line)
            if self.unreadable and self.unreadable in line:
                return fail("HTTP 502")
            shas = [sha for sha, _ in self.history]
            pull = m[1].startswith("sha")
            start = 0 if pull else shas.index(m[1])
            since = self.history[start + 1 : shas.index(m[2]) + 1]
            return ok({"status": self.status or ("diverged" if pull else "ahead"),
                       "commits": len(since) + self.extra_commits, "files": [f for _, fs in since for f in fs]})
        if line.startswith(f"api {R}/activity?ref=refs/heads/main"):
            self.calls.append(line)
            if self.unreadable == "activity":
                return fail("HTTP 502")
            shas = [sha for sha, _ in self.history]
            first = {"at": (NOW - timedelta(days=9)).isoformat(), "after": "main0"}
            return ok([{"at": at.isoformat(), "after": sha}
                       for at, sha in reversed(list(zip(self.moved_at, shas[1:], strict=True)))] + [first])
        if self.ran and re.match(rf"api {R}/actions/runs\?head_sha=\w+&per_page=100 --jq \[\.workflow_runs", line):
            return ok(self.ran)
        if m := re.match(rf"api {R}/actions/runs\?head_sha=sha(\d+)&event=pull_request", line):
            self.calls.append(line)
            n = int(m[1])
            if n not in self.pushed_at:
                return ok({"total": 0, "runs": []})
            return ok({"total": 1, "runs": [{"id": 0 if n in self.other_event else n,
                                             "at": self.pushed_at[n].isoformat()}]})
        if (m := re.match(rf"api {R}/actions/jobs/(\d+)$", line)) and m[1] in self.steps:
            self.calls.append(line)
            return ok({"conclusion": "success", "steps": [{"name": "s", "conclusion": c} for c in self.steps[m[1]]]})
        return super().__call__(args)


def said(capsys) -> str:
    return capsys.readouterr().out


# ---- the rule


@pytest.mark.parametrize(("ours", "theirs", "names"), [
    ([API], [WEB], ""),
    ([API], ["docs/guide.md", "README.md"], ""),
    (["src/a.py", "tests/test_a.py"], ["docs/guide.md"], ""),
    ([API, WEB], [WEB], WEB),
    ([API], ["services/api/b.py"], "services/api"),
    (["src/pkg/a.py"], ["src/other/b.py"], "src"),
    ([API], ["libs/shared/b.py"], "libs/shared/b.py"),
    ([API], ["tests/test_b.py"], "tests/test_b.py"),
    (["tests/test_b.py"], [WEB], "tests/test_b.py"),
    ([API], ["Makefile"], "Makefile"),
    ([API], [".github/scripts/x.py"], ".github/scripts/x.py"),
    ([API], [".github/workflows/ci.yml"], ".github/workflows/ci.yml"),
    ([API], ["services/web/package.json"], "services/web/package.json"),
    ([API], ["services/web/uv.lock"], "services/web/uv.lock"),
    ([API], ["services/web/gradle.lockfile"], "services/web/gradle.lockfile"),
    (["services/web/migrations/1.py"], [API], "services/web/migrations/1.py"),
    ([API], ["docs/special.md"], "docs/special.md"),
    (["services/web/migrations/1.py"], ["docs/guide.md", "README.md"], ""),
    (["docs/guide.md"], ["uv.lock"], ""),
])
def test_ur1_the_rule(ours, theirs, names):
    why = rivet_unrelated.related(ours, theirs, (re.compile("^docs/special"),))
    assert (names in why) if names else (why == ""), why


def test_ur1_what_could_not_be_read_is_related():
    assert rivet_unrelated.related(None, [WEB]) and rivet_unrelated.related([API], None)


def test_ur1_the_config_own_protected_and_batch_paths_are_shared_paths():
    got = load_queue_config(
        {"human_paths": {"odd": ["^services/odd/"]}, "queue": {"batch_alone_paths": ["^services/slow/"]}}, {}, flaky=())
    assert "services/odd/x.py" in rivet_unrelated.related([API], ["services/odd/x.py"], got.shared_paths)
    assert "services/slow/x.py" in rivet_unrelated.related([API], ["services/slow/x.py"], got.shared_paths)


# ---- a batch is kept


def test_ur2_a_green_batch_is_kept_and_lands(capsys):
    hub = Moving({1: [API], 2: [API]})
    one_pass(hub)
    hub.finish_suite()
    hub.push(WEB)
    one_pass(hub)
    assert hub.merged == [1, 2] and len(hub.pushed) == 1
    assert "batch #1, #2: kept" in said(capsys)


def test_ur2_a_batch_still_testing_is_kept():
    hub = Moving({1: [API], 2: [API]})
    one_pass(hub)
    hub.push(WEB)
    one_pass(hub)
    assert hub.merged == [] and hub.branch() and len(hub.pushed) == 1


@pytest.mark.parametrize(("ran", "kept"), [
    ([".github/workflows/suite.yml"], True),
    ([".github/workflows/suite.yml", "octo/widgets/.github/workflows/lint.yml@refs/heads/main"], False),
    ([], False),
])
def test_ur15_only_a_workflow_that_tested_the_batch_matters_to_it(ran, kept):
    hub = Moving({1: [API], 2: [API]})
    hub.ran = ran
    one_pass(hub)
    hub.finish_suite()
    hub.push(".github/workflows/lint.yml")
    one_pass(hub)
    assert (hub.merged == [1, 2]) is kept


def test_ur16_a_batch_is_built_on_main_as_it_is_now(monkeypatch):
    hub = Moving({1: [API], 2: [API]})
    finish = rivet_batch.Batch.finish

    def meanwhile(self):
        if len(hub.history) == 1:
            hub.push("uv.lock")  # lands while the pass is still going
        finish(self)

    monkeypatch.setattr(rivet_batch.Batch, "finish", meanwhile)
    one_pass(hub)
    assert hub.refs["heads/main"] in hub.members()
    hub.finish_suite()
    one_pass(hub)
    assert hub.merged == [1, 2] and len(hub.pushed) == 1


def test_ur2_a_red_kept_batch_waits_for_main_and_is_then_searched():
    hub = Moving({1: [API], 2: [API], 3: [API]}, bad={2})
    one_pass(hub)
    hub.finish_suite()
    sha = hub.push(WEB, state=None)
    one_pass(hub)
    assert hub.branch() and len(hub.pushed) == 1
    hub.checks[sha] = [rest_run(SUITE)]
    one_pass(hub)
    assert len(hub.pushed) == 2 and hub.members() == {1, 2, sha}


@pytest.mark.parametrize("files", [[API], ["services/api/z.py"], ["uv.lock"]])
def test_ur3_related_movement_drops_it_and_says_why(files, capsys):
    hub = Moving({1: [API], 2: [WEB]})
    one_pass(hub)
    hub.finish_suite()
    hub.push(*files)
    one_pass(hub)
    assert hub.merged == [] and len(hub.pushed) == 2
    out = said(capsys)
    assert "main moved since it was built" in out
    assert files[0] in out or "services/api" in out


@pytest.mark.parametrize("spoil", [
    lambda h: setattr(h, "unreadable", "compare/main0"),
    lambda h: setattr(h, "status", "diverged"),
    lambda h: setattr(h, "extra_commits", 500),
    lambda h: setattr(h, "now", NOW + timedelta(hours=3)),
    lambda h: h.history[-1][1].extend(f"services/web/{i}.ts" for i in range(300)),
    lambda h: h.files[1].extend(f"services/api/{i}.py" for i in range(100)),
])
def test_ur3_unread_too_long_or_too_old_drops_it(spoil):
    hub = Moving({1: [API], 2: [API]})
    one_pass(hub)
    hub.finish_suite()
    hub.push(WEB)
    spoil(hub)
    one_pass(hub)
    assert hub.merged == [] and len(hub.pushed) == 2


def test_ur4_a_member_with_a_new_head_never_lands():
    hub = Moving({1: [API], 2: [API]})
    one_pass(hub)
    hub.finish_suite()
    hub.push(WEB)
    hub.pulls[2]["headRefOid"] = "newsha2"
    one_pass(hub)
    assert hub.merged == [] and len(hub.pushed) == 2


def test_ur4_main_moving_just_before_the_first_merge_lands_nothing_and_keeps_the_batch():
    hub = Moving({1: [API], 2: [API]})
    one_pass(hub)
    hub.finish_suite()
    q = one_pass(hub, before=lambda n: hub.push(WEB) if n == 1 else None)
    assert hub.merged == [] and "main moved" in q.said[1] and hub.branch()
    one_pass(hub)
    assert hub.merged == [1, 2] and len(hub.pushed) == 1


def test_ur5_no_batch_is_built_on_a_main_that_was_not_tested():
    hub = Moving({1: [API], 2: [API], 3: [API], 4: [API]})
    one_pass(hub, refuse={3, 4})
    hub.finish_suite()
    hub.push(WEB)
    one_pass(hub)
    assert hub.merged == [1, 2] and not hub.branch() and len(hub.pushed) == 1
    one_pass(hub)
    assert len(hub.pushed) == 2


# ---- a tested pull request lands directly


def test_ur6_tested_and_unrelated_ones_land_without_a_batch(capsys):
    hub = Moving({1: [API], 2: [WEB]})
    hub.tested(1, 2)
    hub.push(JOBS)
    one_pass(hub)
    assert hub.merged == [1, 2] and not hub.pushed
    assert "#1: lands without a batch" in said(capsys)


def test_ur6_main_moved_near_it_means_the_batch():
    hub = Moving({1: [API], 2: [API]})
    hub.tested(1, 2)
    hub.push("services/api/z.py")
    one_pass(hub)
    assert hub.merged == [] and len(hub.pushed) == 1


ALONE = (re.compile("^services/api/"),)


def _pushed_after_main_moved(*, ago: int = 60) -> Moving:
    """Main moved near #1 after it was branched, and then #1 was pushed and tested with it."""
    hub = Moving({1: [API]})
    hub.tested(1)
    hub.push("services/api/z.py", at=NOW - timedelta(minutes=90))
    hub.pushed_at = {1: NOW - timedelta(minutes=ago)}
    return hub


def test_ur19_one_tested_with_main_as_it_is_now_lands_without_a_batch():
    hub = _pushed_after_main_moved()
    one_pass(hub, config=cfg(batch_alone_paths=ALONE))
    assert hub.merged == [1] and not hub.pushed


@pytest.mark.parametrize("spoil", [
    lambda h: h.push("services/api/y.py", at=NOW - timedelta(minutes=30)),  # main moved since
    lambda h: h.pushed_at.update({1: NOW - timedelta(minutes=89)}),  # too close to the move to be sure
    lambda h: h.tested(1, steps=("success", "skipped", "skipped")),
    lambda h: h.pulls[1]["statusCheckRollup"][0].update(conclusion="SKIPPED"),
    lambda h: h.other_event.add(1),
    lambda h: h.pushed_at.clear(),
    lambda h: setattr(h, "unreadable", "activity"),
])
def test_ur19_any_doubt_about_what_it_was_tested_with_means_the_batch(spoil):
    hub = _pushed_after_main_moved()
    spoil(hub)
    one_pass(hub, config=cfg(batch_alone_paths=ALONE))
    assert hub.merged == [] and hub.members() >= {1}


def test_ur20_one_that_its_own_checks_will_land_waits_for_main_instead_of_a_second_test():
    """SoilMetrix, 2027-01-02: main's checks ran for minutes, and a tested one got a batch of one."""
    hub = _pushed_after_main_moved()
    main = hub.refs["heads/main"]
    hub.checks[main] = [rest_run(SUITE, None, status="in_progress")]
    one_pass(hub, config=cfg(batch_alone_paths=ALONE))
    assert hub.merged == [] and not hub.pushed
    hub.checks[main] = [rest_run(SUITE, "success")]
    one_pass(hub, config=cfg(batch_alone_paths=ALONE))
    assert hub.merged == [1] and not hub.pushed


def test_ur20_one_that_still_needs_a_batch_does_not_wait_for_main():
    hub = _pushed_after_main_moved()
    hub.push("services/api/y.py", state=None, at=NOW - timedelta(minutes=5))
    one_pass(hub, config=cfg(batch_alone_paths=ALONE))
    assert hub.merged == [] and hub.members() >= {1}


@pytest.mark.parametrize("spoil", [
    lambda h: h.tested(1, 2, steps=("success", "success", "skipped", "skipped", "skipped")),
    lambda h: [p["statusCheckRollup"][0].update(conclusion="SKIPPED") for p in h.pulls.values()],
    lambda h: h.steps.clear(),
    lambda h: setattr(h, "unreadable", "compare/sha"),
])
def test_ur7_a_check_that_did_not_really_run_means_the_batch(spoil):
    hub = Moving({1: [API], 2: [WEB]})
    hub.tested(1, 2)
    spoil(hub)
    one_pass(hub)
    assert hub.merged == [] and len(hub.pushed) == 1


def test_ur7_a_batch_check_missing_on_the_pull_request_means_the_batch():
    hub = Moving({1: [API], 2: [WEB]})
    hub.tested(1, 2)
    one_pass(hub, config=replace(cfg(), batch_checks=(re.compile(SUITE), re.compile("Phone"))))
    assert hub.merged == [] and len(hub.pushed) == 1


def test_ur8_two_that_touch_the_same_part_do_not_land_in_one_pass():
    hub = Moving({1: [API], 2: ["services/api/b.py"], 3: [WEB]})
    hub.tested(1, 2, 3)
    one_pass(hub)
    assert hub.merged == [1, 3]


def test_ur8_one_lands_beside_a_batch_under_test_only_when_unrelated_to_it():
    hub = Moving({1: [API], 2: [API]})
    one_pass(hub)
    for n, files in {3: [WEB], 4: ["services/api/c.py"]}.items():
        hub.pulls[n], hub.files[n] = Hub([n]).pulls[n], files
    hub.tested(3, 4)
    one_pass(hub)
    assert hub.merged == [3] and len(hub.pushed) == 1
    hub.finish_suite()
    one_pass(hub)
    assert hub.merged[:3] == [3, 1, 2] and len(hub.pushed) == 1


def test_ur9_the_others_get_their_batch_in_the_same_pass():
    hub = Moving({1: [API], 2: [API], 3: [WEB]})
    hub.tested(3)
    one_pass(hub)
    assert hub.merged == [3]
    assert hub.members() == {1, 2}  # on the main that passed, not on the one nobody tested
    hub.finish_suite()
    one_pass(hub)
    assert hub.merged == [3, 1, 2] and len(hub.pushed) == 1


@pytest.mark.parametrize(("alone", "tested_now"), [((re.compile("^services/api/"),), {1}), ((), set())])
def test_ur17_a_landing_does_not_cost_the_only_one_that_needs_a_batch_its_test(alone, tested_now):
    """SoilMetrix, 2026-12-30: each pass landed another one directly and never tested the crash fix."""
    hub = Moving({1: [API], 3: [WEB]})
    hub.tested(3)
    one_pass(hub, config=cfg(batch_alone_paths=alone), refuse=set() if alone else {1})
    assert hub.merged == [3]
    assert (hub.members() if hub.pushed else set()) == tested_now


def test_ur18_those_related_to_what_landed_are_tested_with_the_new_main_at_once():
    """SoilMetrix, 2026-12-30: one that changed a workflow landed, and eight were set aside."""
    hub = Moving({1: [API], 2: [API], 3: [WEB, "services/web/uv.lock"]})
    hub.tested(3)
    one_pass(hub)
    assert hub.merged == [3] and hub.members() == {1, 2, 3}, "built on the main that has #3"
    hub.finish_suite()
    hub.checks[hub.refs["heads/main"]] = [rest_run(SUITE, None, status="in_progress")]
    one_pass(hub)
    assert hub.merged == [3], "nothing lands before main's own checks pass"
    hub.checks[hub.refs["heads/main"]] = [rest_run(SUITE, "success")]
    one_pass(hub)
    assert hub.merged == [3, 1, 2] and len(hub.pushed) == 1


def test_a_tested_one_waits_for_a_check_that_just_restarted():
    hub = Moving({1: [API], 2: [WEB]})
    hub.tested(1)
    q = one_pass(hub, refuse={1, 2}, writes=True)
    assert q.wait_for(1, "sha1") and not q.wait_for(2, "sha2")


def test_ur10_the_switch_turns_all_of_it_off():
    off = replace(cfg(), land_unrelated=False)
    assert not load_queue_config({"queue": {"land_unrelated": False}}, {}, flaky=()).land_unrelated
    hub = Moving({1: [API], 2: [WEB]})
    hub.tested(1, 2)
    one_pass(hub, config=off)
    assert hub.merged == [] and len(hub.pushed) == 1
    hub.finish_suite()
    hub.push(JOBS)
    one_pass(hub, config=off)
    assert hub.merged == [] and len(hub.pushed) == 2


def test_rivet_wakes_beside_a_batch_only_for_one_whose_own_batch_checks_passed(monkeypatch):
    going = [{"name": "abc", "target": {"statusCheckRollup": {"state": "PENDING"}}}]
    monkeypatch.setenv("WAKE_BATCH_TEST_CHECKS", SUITE)
    assert _wake(monkeypatch, refs=going)[0] is True
    skipped = [{"name": SUITE, "status": "COMPLETED", "conclusion": "SKIPPED"}]
    assert _wake(monkeypatch, refs=going, contexts=skipped)[0] is False
    monkeypatch.setenv("WAKE_BATCH_TEST_CHECKS", f"{SUITE},Phone")
    assert _wake(monkeypatch, refs=going)[0] is False
    action = (ACTION / "action.yml").read_text(encoding="utf-8")
    assert "WAKE_BATCH_TEST_CHECKS: ${{ inputs.batch-test-checks }}" in action


# ---- "files": only the files decide


PHONE = "Phone stories"
OWED = [f"{SUITE}: ^services/api/", f"{PHONE}: ^services/phone/"]


def files_cfg(lines=OWED, checks=(SUITE, PHONE)):
    return replace(load_queue_config(
        {"queue": {"land_unrelated": "files", "batch_test_checks": list(checks), "batch_alone_paths": list(lines),
                   "land_checks": [SUITE], "batch_size": 8}}, {}, flaky=()), shared_failures=False)


def pushed(files: dict[int, list[str]], *, ago: int = 60) -> Moving:
    """Pull requests pushed ``ago`` minutes before now, their suite really run."""
    hub = Moving(files)
    hub.tested(*files)
    hub.pushed_at = {n: NOW - timedelta(minutes=ago) for n in files}
    return hub


def test_ur11_the_mode_is_read_and_a_wrong_word_turns_it_off(capsys):
    def mode(value):
        return load_queue_config({"queue": {"land_unrelated": value}}, {}, flaky=()).land_unrelated

    assert load_queue_config({}, {}, flaky=()).land_unrelated == mode(True) == mode("parts") == "parts"
    assert mode("files") == "files"
    assert not mode("off") and "land_unrelated" not in said(capsys)
    assert not mode("fils") and "land_unrelated" in said(capsys)


@pytest.mark.parametrize(("ours", "theirs", "names"), [
    ([API], ["services/api/b.py"], ""),
    ([API], ["libs/shared/b.py", "Makefile", "tests/test_b.py"], ""),
    ([API], [API], API),
    ([API], ["services/web/conftest.py"], "conftest.py"),
    ([API], [".github/workflows/ci.yml"], "ci.yml"),
    (["services/web/uv.lock"], [API], "uv.lock"),
    ([API], ["services/web/package.json"], "package.json"),
    (["services/web/migrations/1.py"], [API], "migrations"),
    ([API], None, "read"),
])
def test_ur11_the_rule_by_files(ours, theirs, names):
    why = rivet_unrelated.related(ours, theirs, parts=False)
    assert (names in why) if names else (why == ""), why


def test_ur11_batch_paths_are_shared_paths_only_by_parts():
    data = {"human_paths": {"odd": ["^odd/"]}, "queue": {"batch_alone_paths": ["^slow/"]}}
    parts = load_queue_config(data, {}, flaky=()).shared_paths
    files = load_queue_config({**data, "queue": {**data["queue"], "land_unrelated": "files"}}, {}, flaky=()).shared_paths
    assert [p.pattern for p in parts] == ["^slow/", "^odd/"] and [p.pattern for p in files] == ["^odd/"]


@pytest.mark.parametrize(("moved", "kept"), [("services/api/z.py", True), (API, False), ("uv.lock", False)])
def test_ur11_a_batch_is_kept_by_files(moved, kept):
    hub = Moving({1: [API], 2: ["services/api/b.py"]})
    config = files_cfg(checks=(SUITE,), lines=[f"{SUITE}: ^services/api/"])
    one_pass(hub, config=config)
    hub.finish_suite()
    hub.push(moved)
    one_pass(hub, config=config)
    assert hub.merged == ([1, 2] if kept else [])


def test_ur12_lands_when_the_check_its_paths_ask_for_ran():
    hub = pushed({1: [API], 2: ["services/api/b.py"]})
    hub.push("services/api/z.py")
    one_pass(hub, config=files_cfg())
    assert hub.merged == [1, 2] and not hub.pushed


def test_ur12_no_owed_check_means_a_skip_is_fine():
    hub = pushed({1: ["tools/a.py"], 2: ["tools/b.py"]})
    for p in hub.pulls.values():
        p["statusCheckRollup"][0]["conclusion"] = "SKIPPED"
    one_pass(hub, config=files_cfg())
    assert hub.merged == [1, 2] and not hub.pushed


@pytest.mark.parametrize("files", [["services/phone/a.ts"], [API, "services/phone/a.ts"]])
def test_ur12_a_check_that_runs_only_on_a_batch_means_the_batch(files):
    hub = pushed({1: files, 2: ["services/phone/b.ts"]})
    one_pass(hub, config=files_cfg())
    assert hub.merged == [] and len(hub.pushed) == 1


def test_ur12_an_early_exit_of_an_owed_check_means_the_batch():
    hub = pushed({1: [API], 2: ["services/api/b.py"]})
    hub.tested(1, 2, steps=("success", "skipped", "skipped"))
    one_pass(hub, config=files_cfg())
    assert hub.merged == [] and len(hub.pushed) == 1


def test_ur12_an_owed_check_of_another_event_did_not_run_with_main():
    hub = pushed({1: [API], 2: ["services/api/b.py"]})
    hub.other_event = {1, 2}
    one_pass(hub, config=files_cfg())
    assert hub.merged == [] and len(hub.pushed) == 1


@pytest.mark.parametrize("lines", [["^services/api/"], ["Unit tests typo: ^services/api/"], [], [f"{PHONE}: ^services/(phone/"]])
def test_ur12_a_line_without_a_known_check_owes_every_batch_check(lines):
    hub = pushed({1: [API], 2: ["services/api/b.py"]})
    one_pass(hub, config=files_cfg(lines))
    assert hub.merged == [] and len(hub.pushed) == 1
    hub = pushed({1: [API], 2: ["services/api/b.py"]})
    one_pass(hub, config=files_cfg(lines, checks=(SUITE,)))
    assert hub.merged == [1, 2]


def test_ur12_a_named_line_still_makes_one_alone_a_batch():
    got = load_queue_config(
        {}, {"RIVET_BATCH_TEST_CHECKS": f"{SUITE}\n{PHONE}", "RIVET_BATCH_ALONE_PATHS": "\n".join([*OWED, "^plain/"])}, flaky=())
    assert [p.pattern for p in got.batch_alone_paths] == ["^services/api/", "^services/phone/", "^plain/"]


def test_ur13_only_what_main_did_since_the_push_counts():
    hub = pushed({1: [API], 2: ["services/api/b.py"]}, ago=60)
    hub.push(API, at=NOW - timedelta(minutes=90))  # before the push: it was tested with it
    one_pass(hub, config=files_cfg())
    assert hub.merged == [1, 2]


@pytest.mark.parametrize("ago", [30, 62])
def test_ur13_a_move_after_the_push_or_just_before_it_counts(ago):
    hub = pushed({1: [API], 2: [API]}, ago=60)
    hub.push(API, at=NOW - timedelta(minutes=ago))
    one_pass(hub, config=files_cfg())
    assert hub.merged == [] and len(hub.pushed) == 1


@pytest.mark.parametrize("spoil", [
    lambda h: h.pushed_at.clear(),
    lambda h: setattr(h, "unreadable", "activity"),
    lambda h: setattr(h, "pushed_at", dict.fromkeys(h.pushed_at, NOW - timedelta(days=30))),
    lambda h: setattr(h, "status", "diverged"),
    lambda h: (h.push("tools/x.py"), setattr(h, "extra_commits", 500)),
])
def test_ur13_an_unknown_time_or_main_means_the_batch(spoil):
    hub = pushed({1: [API], 2: ["services/api/b.py"]})
    spoil(hub)
    one_pass(hub, config=files_cfg())
    assert hub.merged == [] and len(hub.pushed) == 1


@pytest.mark.parametrize("gone", ["dependabot", "protect"])
def test_ur14_a_package_without_the_lists_means_the_batch(gone, monkeypatch):
    monkeypatch.setitem(sys.modules, f"axiom.extensions.builtins.release.lander.{gone}", None)
    assert "protected paths" in rivet_unrelated.related([API], ["docs/a.md"])
    hub = pushed({1: [API], 2: ["services/api/b.py"]})
    one_pass(hub, config=files_cfg())
    assert hub.merged == [] and len(hub.pushed) == 1


def test_by_files_rivet_wakes_beside_a_batch_when_the_owed_check_passed(monkeypatch, tmp_path):
    going = [{"name": "abc", "target": {"statusCheckRollup": {"state": "PENDING"}}}]
    config = tmp_path / "c.toml"
    config.write_text('[queue]\nland_unrelated = "files"\n')
    monkeypatch.setenv("WAKE_CONFIG", str(config))
    monkeypatch.setenv("WAKE_BATCH_TEST_CHECKS", f"{SUITE}\n{PHONE}")
    monkeypatch.setenv("WAKE_BATCH_ALONE_PATHS", "\n".join(OWED))
    changed = [API]
    real = _wake

    def wake():
        import rivet_wake

        old = rivet_wake.rivet_batch.read_files
        monkeypatch.setattr(rivet_wake.rivet_batch, "read_files", lambda read, repo, number: changed)
        try:
            return real(monkeypatch, refs=going)[0]
        finally:
            monkeypatch.setattr(rivet_wake.rivet_batch, "read_files", old)

    assert wake() is True
    changed = ["services/phone/a.ts"]
    assert wake() is False
    changed = None
    assert wake() is False
    assert "WAKE_BATCH_ALONE_PATHS: ${{ inputs.batch-alone-paths }}" in (ACTION / "action.yml").read_text(encoding="utf-8")
