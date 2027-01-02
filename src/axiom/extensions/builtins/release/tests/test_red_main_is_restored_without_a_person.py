# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A red main is put back without waiting for a person (#2392, #2601).

The first part replays thirteen real red mains from ``fixtures/red_main_replay``: nine where RIVET
stopped and asked, four it reverted on its own. The rest pins the limits: what is never reverted,
the time limit, the cap, and that nobody is asked twice.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.release import auto_revert as AR
from axiom.extensions.builtins.release import main_restore as MR
from axiom.extensions.builtins.release.ci_health import incidents
from axiom.extensions.builtins.release.ci_health.client import CIClientError
from axiom.extensions.builtins.release.ci_health.config import CIHealthConfig

REPO = "example-org/app"
T0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
CONFIG = CIHealthConfig(auto_revert_workflows=("ci.yml",), incident_assignees=("owner",))
CASES = json.loads((Path(__file__).parent / "fixtures/red_main_replay/cases.json").read_text())[
    "cases"
]
RUN = 77


def full(sha: str) -> str:
    return sha.ljust(40, "0")


def fails(rule: dict, present: set) -> bool:
    if "has" in rule:
        return set(rule["has"]) <= present
    if "one_of" in rule:
        return len(set(rule["one_of"]) & present) == 1
    return bool(rule.get("always"))


class World:
    """The forge, the git history and the truth of one case."""

    def __init__(self, case: dict, *, attempt: int = 2) -> None:
        self.case, self.attempt = case, attempt
        self.rows = case["landings"]
        self.shas = [full(case["green"]), *(full(r["sha"]) for r in self.rows)]
        self.judged = full(case["judged"])
        self.tests = case["tests"]
        self.issues: list[dict] = []
        self.comments: list[tuple[int, str]] = []
        self.closed: list[int] = []
        self.reruns: list[int] = []
        self.fixes: list[dict] = []
        self.probed: list[str] = []
        self.pushed: list[dict] = []
        self.extra_runs: list[dict] = []

    # -- truth

    def present(self, upto: int) -> set:
        got: set = set()
        for row in self.rows[:upto]:
            got.add(row.get("pull") or row["sha"])
            if row.get("reverts"):
                got.discard(row["reverts"])
        return got

    def outcomes(self, present: set, tests) -> dict:
        return {t: MR.FAIL if fails(self.tests[t], present) else MR.PASS for t in tests}

    def at(self, sha, tests):
        self.probed.append(sha)
        return self.outcomes(self.present(self.shas.index(sha)), tests)

    def reverted(self, head, commits, tests):
        self.probed.append("reverted")
        present = self.present(self.shas.index(head))
        for sha, _ in commits:
            row = self.rows[self.shas.index(sha) - 1]
            present.discard(row.get("pull") or row["sha"])
            if row.get("reverts"):
                present.add(row["reverts"])
        return self.outcomes(present, tests)

    # -- forge reads

    def _run(self, sha, conclusion, minute, run_id, attempt=1):
        return {
            "id": run_id,
            "name": "CI",
            "path": ".github/workflows/ci.yml",
            "event": "push",
            "status": "completed",
            "conclusion": conclusion,
            "head_branch": "main",
            "head_sha": sha,
            "run_attempt": attempt,
            "created_at": (T0 + timedelta(minutes=minute)).isoformat(),
            "head_commit": {"message": sha},
        }

    def workflow_runs(self, repo, workflow, branch, *, per_page=30):
        runs = [self._run(self.shas[0], "success", -30, 1), *self.extra_runs]
        for i, row in enumerate(self.rows):
            sha = self.shas[i + 1]
            verdict = "failure" if sha == self.judged else row.get("run", "cancelled")
            runs.append(
                self._run(sha, verdict, i, RUN if sha == self.judged else 100 + i, self.attempt)
            )
        return runs

    def branch_head(self, repo, branch):
        return self.shas[-1]

    def jobs(self, repo, run_id):
        if self.case.get("latest_attempt") == "no_failed_job":
            return [{"id": 9, "name": "Unit Tests", "conclusion": "success"}]
        return self.attempt_jobs(repo, run_id, 1)

    def attempt_jobs(self, repo, run_id, attempt):
        return [
            {
                "id": 9,
                "name": "Unit Tests",
                "conclusion": "failure",
                "started_at": T0.isoformat(),
                "completed_at": (T0 + timedelta(minutes=9)).isoformat(),
            }
        ]

    def failing(self):
        present = self.present(self.shas.index(self.judged))
        return [t for t, rule in self.tests.items() if fails(rule, present) or rule.get("never")]

    def job_log(self, repo, job_id):
        if self.case.get("evidence") == "junit":
            raise CIClientError("the log could not be read")
        why = self.case.get("names", "")
        return "".join(
            f"E   AssertionError: {why}\nFAILED {t} - AssertionError: {why}\n"
            for t in self.failing()
        )

    def junit_failures(self, repo, run_id, *, since, until):
        return self.failing()

    def is_ancestor(self, repo, older, newer):
        order = [*self.shas, *(r["head_sha"] for r in self.extra_runs)]
        return older in order and newer in order and order.index(older) <= order.index(newer)

    def commit(self, repo, sha):
        i = self.shas.index(sha)
        if i == 0:
            return {"sha": sha, "message": "green", "author_login": "someone", "parents": ["root"]}
        row = self.rows[i - 1]
        message = (
            row.get("message") or f"feat: part {row['pull']} (#{row['pull']})"
            if row.get("pull")
            else (
                f'Revert "feat: part {row["reverts"]}"\n\nThis reverts commit x.\n\nAuto-Revert-Of: x\n'
            )
        )
        return {
            "sha": sha,
            "message": message,
            "author_login": f"dev-{row.get('pull', 'bot')}",
            "parents": [self.shas[i - 1], "side"] if row.get("pull") else [self.shas[i - 1]],
        }

    def commit_files(self, repo, sha):
        return list(self.rows[self.shas.index(sha) - 1]["files"])

    def commits_between(self, repo, base, head):
        return [
            self.commit(repo, s)
            for s in self.shas[self.shas.index(base) + 1 : self.shas.index(head) + 1]
        ]

    def open_issues(self, repo, label):
        return [i for i in self.issues if label in i["labels"] and i["number"] not in self.closed]

    def repairs(self, repo, label):
        return self.fixes

    # -- forge writes

    def rerun_failed(self, repo, run_id):
        self.reruns.append(run_id)

    def create_issue(self, repo, title, body, *, labels, assignees):
        number = 900 + len(self.issues)
        self.issues.append(
            {
                "number": number,
                "title": title,
                "body": body,
                "labels": list(labels),
                "user": {"type": "Bot"},
                "assignees": list(assignees),
                "html_url": f"https://forge/issues/{number}",
            }
        )
        return self.issues[-1]

    def comment_issue(self, repo, number, body):
        self.comments.append((number, body))

    def edit_issue(self, repo, number, *, body):
        next(i for i in self.issues if i["number"] == number)["body"] = body

    def close_issue(self, repo, number):
        self.closed.append(number)

    # -- git

    def revert_and_push(
        self, sha, *, mainline, message, branch, commits=(), expect_head="", expect_tree_of=""
    ):
        self.pushed.append(
            {
                "commits": list(commits),
                "message": message,
                "head": expect_head,
                "tree": expect_tree_of,
            }
        )
        return "f" * 40


class Tags:
    def __init__(self, *, at="", carried=False):
        self._at, self._carried = at, carried

    def at(self, sha):
        return self._at

    def carried(self, sha):
        return self._carried


def decide(world, *, minute=30, config=CONFIG, tags=None, lock=None, findings=None):
    return AR.decide(
        world,
        config,
        REPO,
        world.judged,
        now=T0 + timedelta(minutes=minute),
        lock=lock,
        tags=tags or Tags(),
        findings=findings,
        read_source=lambda path: None,
    )


def play(world, *, minute=30, config=CONFIG, tags=None, lock=None):
    """Judge, run the tests when asked to, judge again and act: the workflow's three jobs."""
    decision, found = decide(world, minute=minute, config=config, tags=tags, lock=lock), None
    if decision.action == AR.PROBE:
        found = MR.investigate(MR.Plan(**json.loads(json.dumps(decision.plan))), world)
        found = MR.Findings.from_dict(json.loads(json.dumps(found.to_dict())))
        decision = decide(world, minute=minute, config=config, tags=tags, lock=lock, findings=found)
    AR.carry_out(world, config, decision, git=world, act=True, sender=lambda r, a: None)
    return decision


def case(issue: int) -> dict:
    return json.loads(json.dumps(next(c for c in CASES if c["issue"] == issue)))


# -- the thirteen real cases ------------------------------------------------------------------


@pytest.mark.parametrize("row", CASES, ids=[f"{c['issue']}-{c['now']['action']}" for c in CASES])
def test_the_recorded_red_mains_end_without_a_person(row):
    world = World(row)
    decision = play(world)
    want = row["now"]
    assert decision.action == want["action"], decision.reasons
    shas = {
        full(r["sha"])
        for r in row["landings"]
        if r.get("pull") in want["reverts"] or r["sha"] in want["reverts"]
    }
    assert {sha for push in world.pushed for sha, _ in push["commits"]} == shas
    if "probe_runs" in want:
        assert len(world.probed) == want["probe_runs"]
    assert len(world.probed) <= CONFIG.restore.probe_max_runs
    assert not any(incidents.ASKS in i["title"] for i in world.issues), "nobody is asked"


def test_all_nine_asks_and_all_four_reverts_are_replayed():
    assert sorted(c["issue"] for c in CASES if c["group"] == "asked") == [
        2534,
        2597,
        2626,
        2633,
        2642,
        2648,
        2664,
        2752,
        2854,
    ]
    assert sorted(c["issue"] for c in CASES if c["group"] == "automatic") == [
        2645,
        2666,
        2815,
        2921,
    ]


# -- what is never reverted -------------------------------------------------------------------


@pytest.mark.parametrize(
    "tags", [Tags(carried=True), Tags(carried=None)], ids=["released", "cannot-tell"]
)
def test_a_migration_a_release_may_carry_is_never_reverted(tags):
    world = World(case(2921))
    decision = play(world, tags=tags)
    assert decision.action == AR.ASK and world.pushed == []
    assert (
        "migration" in world.issues[0]["body"]
        and "**Needed from you:** Land a fix for #2912" in world.issues[0]["body"]
    )


@pytest.mark.parametrize("minute", [30, 500])
def test_a_tagged_release_is_never_reverted_not_even_to_restore_main(minute):
    world = World(case(2752))
    assert play(world, minute=minute, tags=Tags(at="v1.2.3")).action == AR.ASK
    assert world.pushed == []


def test_nothing_is_reverted_during_the_release_lock():
    world = World(case(2752))
    lock = object()
    assert play(world, lock=lock).action == AR.HELD and world.pushed == []


# -- the time limit ---------------------------------------------------------------------------


def unsettled() -> World:
    """A failure that repeats in CI and passes when its tests run alone: no culprit can be shown."""
    row = case(2642)
    world = World(row)
    test = next(iter(row["tests"]))
    world.failing = lambda: [test]  # CI says it fails
    row["tests"][test] = {"never": True}  # running it alone says it does not
    return world


def test_within_the_limit_an_unsettled_red_main_is_waited_for():
    world = unsettled()
    decision = play(world, minute=30)
    assert decision.action == AR.WAIT and "is restored to 6f6b0ff700" in " ".join(decision.reasons)
    assert world.pushed == [] and world.issues == []


def test_past_the_limit_main_goes_back_to_its_last_green_tree_in_one_revert():
    world = unsettled()
    decision = play(world, minute=65)
    assert decision.action == AR.REVERT and decision.restore
    (push,) = world.pushed
    assert [sha for sha, _ in push["commits"]] == list(reversed(world.shas[1:])), "newest first"
    assert all(mainline == 1 for _, mainline in push["commits"])
    assert push["head"] == world.shas[-1] and push["tree"] == world.shas[0]
    assert push["message"].count("Auto-Revert-Of: ") == 3 and "Bypass-Reason:" in push["message"]


def test_a_restore_keeps_every_landing_and_tells_every_pull_request():
    world = unsettled()
    play(world, minute=65)
    kept = next(i for i in world.issues if i["labels"] == ["reverted-work"])
    assert kept["body"].count("- [ ] ") == 3 and set(kept["assignees"]) == {
        "dev-2630",
        "dev-2638",
        "dev-2629",
    }
    assert f"git cherry-pick -m 1 {full('236cf75c2e')}" in kept["body"]
    assert [n for n, _ in world.comments] == [2629, 2638, 2630]
    assert all("f" * 40 in body for _, body in world.comments), (
        "the reopen of a reverted pull request reads this id"
    )


@pytest.mark.parametrize(
    "checks,minute,action",
    [
        ("running", 65, AR.WAIT),
        ("passing", 65, AR.WAIT),
        ("failing", 65, AR.REVERT),
        ("running", 125, AR.REVERT),
    ],
)
def test_a_repair_on_the_way_holds_the_restore_back_for_a_limited_time(checks, minute, action):
    world = unsettled()
    world.fixes = [{"number": 7, "checks": checks}]
    assert play(world, minute=minute).action == action


def test_a_red_that_the_last_green_head_shares_is_never_reverted_however_long_it_lasts():
    world = World(case(2854))
    assert play(world, minute=10_000).action == AR.NOT_OURS and world.pushed == []


def test_a_probe_that_could_not_run_is_not_taken_as_evidence():
    world = World(case(2752))
    broken = MR.Findings(unsettled="the job died")
    for minute, action in ((30, AR.WAIT), (90, AR.WAIT), (125, AR.ASK)):
        decision = decide(world, minute=minute, findings=broken)
        assert decision.action == action, decision.reasons
    assert decision.recommend


def test_findings_for_another_head_are_not_used():
    world = World(case(2752))
    found = MR.Findings(
        green=world.shas[0], head="0" * 40, tests=list(world.tests), proven=True, culprits={"t": 0}
    )
    assert decide(world, findings=found).action == AR.WAIT


# -- a red revert, and the cap ----------------------------------------------------------------


def test_a_third_revert_in_one_red_spell_asks():
    row = case(2648)
    row["landings"].append({"sha": "aaaa", "files": ["x.py"], "reverts": 1})
    row["landings"].append({"sha": "bbbb", "files": ["x.py"], "pull": 5})
    row["judged"], row["tests"] = "bbbb", {"tests/test_x.py::test_x": {"has": [5]}}
    world = World(row)
    decision = play(world, minute=65)
    assert decision.action == AR.ASK and "already made 2 revert(s)" in " ".join(decision.reasons)
    assert world.pushed == []


def test_a_test_broken_mended_and_broken_again_is_pinned_on_the_newest_break():
    row = case(2648)
    row["tests"] = {"tests/test_schema_drift.py::test_schema_matches": {"one_of": [2619, 2644]}}
    world = World(row)
    plan = MR.Plan(
        **{**decide(world).plan, "suspects": [0]}
    )  # evidence that points at the wrong one
    found = MR.investigate(plan, world)
    assert found.proven and set(found.culprits.values()) == {2}, found.trail


def test_two_culprits_are_both_reverted():
    row = case(2752)
    row["tests"] = {
        "tests/test_a.py::test_a": {"has": [2739]},
        "tests/test_b.py::test_b": {"has": [2730]},
    }
    world = World(row)
    decision = play(world)
    assert [r["pull"] for r in decision.reverting] == [2730, 2739]


def test_the_cap_on_runs_settles_nothing():
    world = World(case(2626))
    plan = MR.Plan(**{**decide(world).plan, "max_runs": 3})
    found = MR.investigate(plan, world)
    assert found.runs == 3 and not found.proven and "cap of 3" in found.unsettled


def test_a_test_that_passes_and_fails_on_one_commit_is_not_pinned_on_a_landing():
    world = World(case(2597))
    seen: list[str] = []
    honest = world.at

    def at(sha, tests):
        seen.append(sha)
        again = sha == world.shas[0] and seen.count(sha) > 1
        return dict.fromkeys(tests, MR.FAIL) if again else honest(sha, tests)

    world.at = at
    decision = play(world)
    assert decision.action == AR.WAIT and "passes and fails on the same commit" in " ".join(
        decision.reasons
    )


# -- main is already mended -------------------------------------------------------------------


def test_a_red_commit_with_a_later_green_run_needs_nothing():
    world = World(case(2597))
    world.extra_runs = [world._run("e" * 40, "success", 50, 500)]
    world.branch_head = lambda repo, branch: "e" * 40
    world.commits_between = lambda repo, base, head: []
    assert play(world, minute=65).action == AR.NONE and world.probed == []


def test_main_that_moved_while_the_revert_was_made_is_not_an_ask():
    world = World(case(2752))

    def moved(*_a, **_k):
        raise AR.MainMoved("main moved")

    world.revert_and_push = moved
    decision = play(world)
    assert decision.action == AR.WAIT and world.issues == []


# -- one incident, asked once, closed when green ----------------------------------------------


def test_the_same_question_is_asked_once():
    world, sent = World(case(2752)), []
    for _ in range(3):
        decision = decide(
            world, tags=Tags(at="v1"), findings=MR.investigate(MR.Plan(**decide(world).plan), world)
        )
        AR.carry_out(
            world,
            CONFIG,
            decision,
            git=world,
            act=True,
            sender=lambda r, a: sent.append(a) or "rcpt",
        )
    assert len(world.issues) == 1 and world.comments == []
    assert (
        len({a.dedup_key if hasattr(a, "dedup_key") else str(a) for a in sent}) == 1
        and len(sent) <= 2
    )
    assert world.issues[0]["body"].count("**Needed from you:**") == 1


def test_a_red_that_is_nobody_s_is_kept_on_the_branch_s_one_incident():
    world = World(case(2854))
    play(world)
    play(world)
    (issue,) = world.issues
    assert (
        "ci-incident:branch=main" in issue["body"]
        and "Not reverted: nothing that landed caused this" in issue["body"]
    )
    assert "quarantine" in issue["body"] and world.comments == []
    assert incidents.judged(world, CONFIG, REPO, world.shas[-1])


def test_red_main_issues_close_when_main_is_green_again_and_not_before():
    world = World(case(2752))
    play(world, tags=Tags(at="v1"))
    now = T0 + timedelta(hours=3)
    assert incidents.close_recovered(world, CONFIG, REPO, now=now, act=True) == []
    world.extra_runs = [world._run("e" * 40, "success", 90, 500)]
    assert (
        incidents.close_recovered(world, CONFIG, REPO, now=now, act=False) == [900]
        and world.closed == []
    )
    assert incidents.close_recovered(world, CONFIG, REPO, now=now, act=True) == [
        900
    ] and world.closed == [900]


def test_an_issue_a_person_filed_is_theirs_to_close():
    world = World(case(2752))
    play(world, tags=Tags(at="v1"))
    world.issues[0]["user"] = {"type": "User", "login": "someone"}
    world.extra_runs = [world._run("e" * 40, "success", 90, 500)]
    assert (
        incidents.close_recovered(world, CONFIG, REPO, now=T0 + timedelta(hours=3), act=True) == []
    )


def test_issues_from_before_this_are_neither_closed_nor_passed_on():
    """29 were open when this landed, some the only record of work not landed again: a person closes those."""
    world = World(case(2752))
    play(world, tags=Tags(at="v1"))
    old = world.issues[0]
    assert incidents.asks(world, CONFIG, REPO) == [old]
    old["body"] = old["body"].replace("judged=", "gone=")
    world.extra_runs = [world._run("e" * 40, "success", 90, 500)]
    assert incidents.asks(world, CONFIG, REPO) == []
    assert incidents.close_recovered(world, CONFIG, REPO, now=T0 + timedelta(hours=3), act=True) == []


def test_repairs_that_cannot_be_read_hold_a_revert_back_until_the_grace_ends():
    def unreadable(repo, label):
        raise CIClientError("HTTP 403")

    world = World(case(2752))
    world.repairs = unreadable
    decision = play(world, minute=30)
    assert decision.action == AR.WAIT and "could not be read" in " ".join(decision.reasons) and world.pushed == []
    assert play(world, minute=130).action == AR.REVERT
