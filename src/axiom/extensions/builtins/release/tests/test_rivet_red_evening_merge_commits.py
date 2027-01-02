# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Replay of the evening main stayed red through three merges and nothing named the cause.

The default branch went red at the merge of pull request #2557 (run 46519903595) and stayed red
through two more merges. One unit test failed in every run, in ``Unit Shard (2)``. Three things
kept RIVET from saying so:

1. **No job log was ever read.** ``gh api .../jobs/<id>/logs`` refuses a response that carries
   terminal escape sequences unless it is told to allow them, and every job log carries them (the
   runner colours each command it echoes). The client swallowed the refusal and returned an empty
   log, so every red run read as "failed without a named failing test": re-run, then an ask that
   named no test. Three re-runs and three such asks that evening.
2. **The watch named no culprit.** It read a pull request number only from a squash subject
   (``... (#n)``). This repository lands merge commits (``Merge pull request #n from ...``).
3. **The ask went to the bot.** A merge commit RIVET lands is authored by RIVET's own identity, so
   the author the ask was meant for was never asked.

Recorded with read-only ``gh api`` (``fixtures/rivet_merge_commits``): the branch's workflow runs for
the evening, the jobs of both attempts of the three red runs, the pytest summary of each failed
shard, and the commits. Changed and said so: the organization in the merge subjects is replaced by a
placeholder, the commits' file lists leave out documents (and the second merge's list is cut to five),
and ``failing_test_imports.txt`` is the import lines of the failing test's file, not the whole file.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from axiom.extensions.builtins.release import attempts as run_attempts
from axiom.extensions.builtins.release import auto_revert as AR
from axiom.extensions.builtins.release.ci_health import main_state, main_watch
from axiom.extensions.builtins.release.ci_health.client import CIClientError, GhClient
from axiom.extensions.builtins.release.ci_health.config import CIHealthConfig
from axiom.extensions.builtins.release.ci_health.runs import parse_runs
from axiom.extensions.builtins.release.lander.decisions import pull_number_from_subject
from axiom.extensions.builtins.release.main_restore import RestoreConfig
from axiom.extensions.builtins.release.tests.test_loop_s4_a_commit_that_breaks_main_is_reverted import Forge, Git
from axiom.extensions.builtins.release.watch_integrity import RED

FIX = Path(__file__).parent / "fixtures" / "rivet_merge_commits"
REPO = "example-org/app"
CONFIG = CIHealthConfig(auto_revert_workflows=("ci.yml",), incident_assignees=("owner",))
NO_PROBE = replace(CONFIG, restore=RestoreConfig(probe=False))
NOW = datetime(2026, 11, 30, 23, 30, tzinfo=UTC)
#: Inside main_restore.after_minutes of the first red.
WITHIN = datetime(2026, 11, 30, 22, 44, tzinfo=UTC)
TEST = (
    "src/axiom/extensions/builtins/mcp/tests/test_a_published_name_does_not_collide_with_the_harness.py"
    "::test_no_exposed_name_collides_with_any_supported_harness"
)
REFUSAL = "the response contains terminal escape sequences; pass --allow-escape-sequences to output it anyway"


def _json(name: str):
    return json.loads((FIX / name).read_text(encoding="utf-8"))


ROWS: list[dict] = _json("main_runs.json")
_SHA = {row["head_sha"][:9]: row["head_sha"] for row in ROWS}
GREEN, CULPRIT, DOCS, SECOND, THIRD = (_SHA[s] for s in ("727b90a29", "6946532ea", "4c8bd418c", "18082d9c9", "bcf282789"))
CULPRIT_RUN = 46519903595
IMPORTS = (FIX / "failing_test_imports.txt").read_text(encoding="utf-8")


class Evening(Forge):
    """The recorded evening as it stood when ``head`` was the branch head.

    Runs newer than ``head`` are not there yet. ``attempt`` is the attempt the head's judged run is
    on: 1 before the re-run, 2 after it.
    """

    def __init__(self, *, head: str, judged: str = "", attempt: int = 2) -> None:
        order = [row["head_sha"] for row in sorted(ROWS, key=lambda r: r["created_at"])]
        seen = order[: order.index(head) + 1]
        rows = [dict(row) for row in ROWS if row["head_sha"] in seen]
        for row in rows:
            if row["head_sha"] == (judged or head):
                row["run_attempt"] = attempt
        super().__init__(rows, head=head)
        self.order = ["root", *order]
        self.commits = {}
        for path in FIX.glob("commit_*.json"):
            info = json.loads(path.read_text(encoding="utf-8"))
            self.commits[info["sha"]] = {
                "sha": info["sha"], "message": info["message"], "author_login": info["author"], "parents": info["parents"],
            }
            self.files[info["sha"]] = info["files"]
        self.later = [self.commits[sha] for sha in seen[seen.index(CULPRIT) + 1 :] if sha in self.commits]
        self.excerpts = {
            int(p.name.split("_job_")[1].split(".")[0]): p.read_text(encoding="utf-8")
            for p in FIX.glob("run_*_job_*.log.excerpt.txt")
        }
        self.attempt = {row["id"]: row["run_attempt"] for row in rows}

    def attempt_jobs(self, repo, run_id, attempt):
        path = FIX / f"run_{int(run_id)}.attempt{int(attempt)}.jobs.json"
        return json.loads(path.read_text(encoding="utf-8"))["jobs"] if path.is_file() else []

    def jobs(self, repo, run_id):
        return self.attempt_jobs(repo, run_id, self.attempt.get(int(run_id), 1))

    def job_log(self, repo, job_id):
        return self.excerpts.get(int(job_id), "")


def _decide(forge: Forge, sha: str, *, config=CONFIG, now=NOW) -> AR.RevertDecision:
    return AR.decide(forge, config, REPO, sha, now=now, read_source=lambda path: IMPORTS if path in TEST else None)


# --- the fixture is the evening --------------------------------------------------------------------------


def test_the_recorded_evening_is_a_merge_commit_two_failing_jobs_and_two_merges_on_top():
    by_sha = {row["head_sha"]: row for row in ROWS}
    assert by_sha[CULPRIT]["head_commit"]["message"].startswith("Merge pull request #2557 from ")
    assert [by_sha[s]["conclusion"] for s in (GREEN, CULPRIT, SECOND, THIRD)] == ["success", "failure", "failure", "failure"]
    failed = [j["name"] for j in _json(f"run_{CULPRIT_RUN}.attempt1.jobs.json")["jobs"] if j["conclusion"] == "failure"]
    assert failed == ["Unit Shard (2)", "Unit Tests (3.13)"]


# --- 1. the job log is read ------------------------------------------------------------------------------


def _colour_refusing_gh(calls: list[list[str]]):
    def runner(args):
        calls.append(list(args))
        if "--allow-escape-sequences" not in args:
            raise CIClientError(f"gh api {args[0]}: {REFUSAL}")
        return f"\x1b[36;1mpytest\x1b[0m\nFAILED {TEST} - AssertionError\n"

    return runner


def test_a_job_log_with_colour_codes_is_read_at_the_first_try():
    calls: list[list[str]] = []
    pauses: list[float] = []
    client = GhClient(runner=_colour_refusing_gh(calls), sleep=pauses.append)
    assert TEST in client.job_log(REPO, 142232062670)
    assert len(calls) == 1 and pauses == []
    # The log read keeps its longer timeout, which the runner picks by the path in first place.
    assert calls[0][0].endswith("/actions/jobs/142232062670/logs")


def test_a_gh_too_old_to_know_the_flag_still_reads_the_log():
    calls: list[list[str]] = []

    def runner(args):
        calls.append(list(args))
        if "--allow-escape-sequences" in args:
            raise CIClientError("gh api: unknown flag: --allow-escape-sequences")
        return f"FAILED {TEST} - AssertionError\n"

    client = GhClient(runner=runner, sleep=lambda _s: None)
    assert TEST in client.job_log(REPO, 7)
    assert len(calls) == 2


def test_a_log_that_cannot_be_read_says_why_in_the_reading():
    def runner(args):
        if str(args[0]).endswith("/logs"):
            raise CIClientError("gh api: HTTP 403: Resource not accessible by integration")
        raise AssertionError(args)

    client = GhClient(runner=runner, sleep=lambda _s: None)
    assert client.job_log(REPO, 7) == ""  # the old contract: no log is an empty string
    jobs = [{"id": 7, "name": "Unit Shard (2)", "conclusion": "failure", "steps": [{"name": "Run unit tests", "conclusion": "failure"}]}]
    client.jobs = lambda repo, run_id: jobs  # type: ignore[method-assign]
    client.annotations = lambda repo, job_id: []  # type: ignore[method-assign]
    reading = run_attempts.read_current(client, REPO, 1)
    assert reading.kind == run_attempts.OTHER
    assert "its log could not be read: " in reading.detail
    assert "HTTP 403" in reading.detail


def test_the_fixer_reads_a_failing_job_log_the_same_way():
    from axiom.extensions.builtins.release.llm_fixer import LLMFixProvider

    calls: list[list[str]] = []

    def gh(args):
        calls.append(list(args))
        if "--allow-escape-sequences" not in args:
            raise RuntimeError(f"gh api failed: {REFUSAL}")
        return "\x1b[36;1mruff check\x1b[0m\nE501 line too long\n"

    class Check:
        name, log_url = "Lint", "https://forge.invalid/example-org/app/actions/runs/1/job/55"

    class Pull:
        failing_checks, failure_log = (Check,), ""

    provider = LLMFixProvider(gh=gh)
    provider.repo = REPO
    assert "E501" in provider._log_reader(Pull)("Lint")
    assert calls[0][:2] == ["api", f"repos/{REPO}/actions/jobs/55/logs"]


# --- 2. one reading of a commit subject --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("subject", "number"),
    [
        ("Merge pull request #2557 from example-org/feat/agent-provider-seam", 2557),
        ("fix(agents): the verb says what it is not (#2564)", 2564),
        # The trailing number is the pull request; one before it is an issue the title mentions.
        ("feat(release): the decision ledger outlives a workflow run (#2390) (#2569)", 2569),
        ("docs: mention (#12) in passing", 0),
        ("a direct push", 0),
    ],
)
def test_one_reading_of_the_pull_request_in_a_commit_subject(subject: str, number: int):
    assert pull_number_from_subject(subject) == number
    rows = [
        {**ROWS[-1], "id": 1, "head_sha": "g", "conclusion": "success", "created_at": "2026-11-30T21:00:00Z"},
        {**ROWS[-1], "id": 2, "head_sha": "r", "conclusion": "failure", "created_at": "2026-11-30T21:30:00Z",
         "head_commit": {"message": subject}},
    ]
    forge = Forge(rows, head="r")
    assert main_watch.read_main(forge, CONFIG, REPO, now=NOW).culprit_pr == number
    state = main_state.main_state(parse_runs(rows, REPO, now=NOW), sha="r", now=NOW)
    assert state.introduced_by == number


def test_no_ci_health_module_keeps_its_own_pattern_for_the_pull_request_in_a_subject():
    folder = Path(main_watch.__file__).parent
    own = [p.name for p in sorted(folder.glob("*.py")) if re.search(r're\.compile\([^)\n]*\(#\(\\d\+\)', p.read_text("utf-8"))]
    assert own == []


def test_the_watch_names_2557_all_evening():
    for head in (CULPRIT, SECOND, THIRD):
        reading = main_watch.read_main(Evening(head=head), CONFIG, REPO, now=NOW)
        assert reading.state == RED
        assert reading.first_red_sha == CULPRIT
        assert reading.culprit_pr == 2557
        assert "Likely culprit: #2557." in main_watch.render_status(reading)


def test_the_one_line_about_main_names_2557_with_two_merges_on_top():
    forge = Evening(head=THIRD)
    state = main_state.read_main_state(forge, CONFIG, REPO, now=NOW)
    assert state.state == main_state.RED
    assert state.failing == ("Unit Shard (2)", "Unit Tests (3.13)")
    assert "red since #2557 (6946532)" in state.line()


# --- 3. the decision, step by step ----------------------------------------------------------------------------


def test_first_judgement_names_the_test_and_its_shard_and_re_runs_once():
    forge = Evening(head=CULPRIT, attempt=1)
    decision = _decide(forge, CULPRIT)
    said = " ".join(decision.reasons)
    assert "without a named failing test" not in said
    assert "test_no_exposed_name_collides_with_any_supported_harness" in said and "Unit Shard (2)" in said
    # Its first failure on main, in a file the merge did not change: the existing rule re-runs it once.
    assert decision.action == AR.RERUN, decision.reasons
    assert decision.pull == 2557


def test_after_the_re_run_the_decision_is_about_2557_and_reaches_the_person_who_wrote_it():
    # The re-run finished red at 22:39Z; a documents merge had landed on top at 22:34Z.
    forge = Evening(head=DOCS, judged=CULPRIT, attempt=2)
    decision = _decide(forge, CULPRIT)
    assert decision.pull == 2557
    assert decision.author == "benjaminbooth", "the merge is RIVET's own commit; the change is its author's"
    assert "the same test failed in the first run and in the re-run" in " ".join(decision.attempts)
    assert "pull request #2557" in decision.render()
    # The existing blame rules decide between a revert and an ask: the failing guard scans every
    # exposed name, and its failure names a tool, not a file this merge changed. A scan guard is
    # blamed only for a file its own failure names, so nothing is reverted and a person is asked.
    assert decision.action == AR.PROBE, decision.reasons
    decision = _decide(forge, CULPRIT, config=NO_PROBE)
    assert decision.action == AR.ASK, decision.reasons
    assert decision.blamed == [] and [c["test"] for c in decision.cleared] == [TEST]
    git, sent = Git(), []
    AR.carry_out(forge, CONFIG, decision, git=git, act=True, sender=lambda r, a: sent.append(r) or "rcpt")
    assert git.calls == []
    issue = forge.issues[0]
    assert "#2557" in issue["title"]
    assert issue["assignees"] == ["benjaminbooth"]
    assert TEST in issue["body"] and "Unit Shard (2)" in issue["body"] and "pull request #2557" in issue["body"]
    assert "without a named failing test" not in issue["body"]
    assert "@benjaminbooth:github" in sent[0]


def test_the_same_failure_judged_against_a_merge_that_changed_the_guards_package_is_revert_2557():
    # Synthetic, and said so: one file of the guard's own package is added to the merge's recorded
    # files. The rules are the existing ones; with a blamed test and merges on top, it is a revert.
    forge = Evening(head=DOCS, judged=CULPRIT, attempt=2)
    forge.files[CULPRIT] = [*forge.files[CULPRIT], "src/axiom/extensions/builtins/mcp/harness_collisions.py"]
    # Two merges landed on top, and one of them may be the repair: the tests are run first.
    assert _decide(forge, CULPRIT).action == AR.PROBE
    decision = _decide(forge, CULPRIT, config=NO_PROBE)
    assert decision.action == AR.REVERT, decision.reasons
    assert decision.render().splitlines()[0].endswith(": revert pull request #2557")
    git = Git()
    AR.carry_out(forge, CONFIG, decision, git=git, act=True, sender=lambda r, a: None)
    assert [c["sha"] for c in git.calls] == [CULPRIT] and git.calls[0]["mainline"] == 1
    assert "@benjaminbooth" in git.calls[0]["message"]
    assert "#2557" in forge.issues[0]["title"]


@pytest.mark.parametrize("later", ["second", "third"])
@pytest.mark.parametrize("attempt", [1, 2])
def test_the_two_merges_on_top_are_not_re_run_and_not_asked_about(later: str, attempt: int):
    sha = SECOND if later == "second" else THIRD
    forge = Evening(head=sha, attempt=attempt)
    decision = _decide(forge, sha, now=WITHIN)
    assert decision.action == AR.NONE, decision.reasons
    said = " ".join(decision.reasons)
    assert "predates this commit" in said and CULPRIT[:10] in said
    AR.carry_out(forge, CONFIG, decision, git=Git(), act=True, sender=lambda r, a: None)
    assert forge.reruns == [] and forge.issues == []
    # Past the time limit main is what matters, not whose commit it was.
    assert _decide(forge, sha).action == AR.PROBE


def test_a_squash_commit_still_asks_its_own_author():
    forge = Forge(
        [
            {**ROWS[-1], "id": 1, "head_sha": "g0", "conclusion": "success", "created_at": "2026-11-30T21:00:00Z"},
            {**ROWS[-1], "id": 2, "head_sha": "c1", "conclusion": "failure", "created_at": "2026-11-30T21:30:00Z",
             "run_attempt": 1},
        ]
    )
    forge.fail_run(2)
    forge.files["c1"] = ["src/app/widget.py", "tests/test_widget.py"]
    decision = AR.decide(forge, CONFIG, REPO, "c1", now=NOW)
    assert decision.author == "dev-one" and decision.pull == 41
