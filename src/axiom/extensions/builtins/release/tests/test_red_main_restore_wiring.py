# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The parts around the red-main decision, each against the real thing it touches: git in throwaway
repositories, JUnit zips, the config file, the hourly watch, the inbox, and the workflow's permissions."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from axiom.extensions.builtins.hygiene._git_isolation import git_isolated_env
from axiom.extensions.builtins.release import auto_revert as AR
from axiom.extensions.builtins.release import main_restore as MR
from axiom.extensions.builtins.release.ci_health import skill as ci_skill
from axiom.extensions.builtins.release.ci_health.client import GhClient, junit_failed_ids
from axiom.extensions.builtins.release.ci_health.config import (
    CIHealthConfig,
    load_ci_health,
    parse_ci_health,
)
from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused
from axiom.extensions.builtins.release.probe import GitProber
from axiom.extensions.builtins.release.tests.test_red_main_is_restored_without_a_person import (
    CONFIG,
    REPO,
    World,
    case,
)
from axiom.infra.skills import SkillContext

REPO_ROOT = Path(__file__).resolve().parents[6]
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


# -- a real repository ------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """origin plus a clone; main is g (green), a, b (breaks the test), c."""
    env = git_isolated_env()
    env.update(
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.org",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.org",
    )
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        if key.startswith("GIT_"):
            monkeypatch.setenv(key, value)
    origin, work = tmp_path / "origin.git", tmp_path / "work"

    def git(*args, cwd=work):
        return subprocess.run(
            ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
        ).stdout.strip()

    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], env=env, check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], env=env, check=True)
    git("remote", "add", "origin", str(origin))
    shas = {}

    def commit(name, **files):
        for path, text in files.items():
            (work / f"{path}.py").write_text(text)
        git("add", "-A")
        git("commit", "-q", "-m", name)
        shas[name] = git("rev-parse", "HEAD")

    commit(
        "g",
        value="VALUE = 1\n",
        test_value="from value import VALUE\n\n\ndef test_value():\n    assert VALUE == 1\n",
    )
    commit("a", other="A = 1\n")
    commit("b", value="VALUE = 2\n")
    commit("c", other="A = 2\n", test_new="def test_new():\n    assert True\n")
    git("push", "-q", "origin", "main")
    return SimpleNamespace(path=work, git=git, commit=commit, shas=shas, env=env)


TEST = "test_value.py::test_value"


def test_a_probe_runs_the_named_tests_at_a_commit_and_leaves_the_checkout_alone(repo):
    prober = GitProber(repo.path, env=repo.env)
    (repo.path / "value.py").write_text("VALUE = 99  # someone's work\n")
    assert prober.at(repo.shas["a"], [TEST, "test_new.py::test_new"]) == {
        TEST: MR.PASS,
        "test_new.py::test_new": MR.ABSENT,
    }
    assert prober.at(repo.shas["c"], [TEST]) == {TEST: MR.FAIL}
    assert prober.reverted(repo.shas["c"], [(repo.shas["b"], None)], [TEST]) == {TEST: MR.PASS}
    assert (repo.path / "value.py").read_text().startswith("VALUE = 99")
    assert (
        repo.git("worktree", "list").count("\n") == 0
        and repo.git("rev-parse", "HEAD") == repo.shas["c"]
    )


def test_the_whole_investigation_on_a_real_repository(repo):
    s = repo.shas
    plan = MR.Plan(
        repo=REPO,
        green=s["g"],
        head=s["c"],
        tests=[TEST],
        landings=[{"head": s[n], "commits": [[s[n], None]]} for n in "abc"],
    )
    found = MR.investigate(plan, GitProber(repo.path, env=repo.env))
    assert found.culprits == {TEST: 1} and found.proven, found.unsettled


def test_a_probe_says_so_when_a_revert_conflicts_a_test_is_skipped_or_time_is_up(repo):
    repo.commit(
        "d",
        value="VALUE = 3\n",
        test_skip="import pytest\n\n\n@pytest.mark.skip\ndef test_s():\n    pass\n",
    )
    prober = GitProber(repo.path, env=repo.env)
    with pytest.raises(MR.RevertConflict):
        prober.reverted(repo.shas["d"], [(repo.shas["b"], None)], [TEST])
    with pytest.raises(MR.ProbeError, match="skipped"):
        prober.at(repo.shas["d"], ["test_skip.py::test_s"])
    with pytest.raises(MR.ProbeError, match="time cap"):
        GitProber(repo.path, env=repo.env, minutes=0).at(repo.shas["a"], [TEST])
    with pytest.raises(MR.ProbeError, match="not a commit id"):
        prober.at("--upload-pack=x", [TEST])


def test_a_file_that_no_longer_imports_fails_its_tests(repo):
    repo.commit("d", test_value="import missing_module\n\n\ndef test_value():\n    pass\n")
    assert GitProber(repo.path, env=repo.env).at(repo.shas["d"], [TEST]) == {TEST: MR.FAIL}


def test_the_prepare_command_gets_the_scratch_tree_and_its_failure_is_no_result(repo):
    ok = GitProber(
        repo.path,
        env=repo.env,
        prepare="python3 -c \"import os; open(os.environ['RIVET_PROBE_TREE'] + '/value.py', 'w').write('VALUE = 1')\"",
    )
    assert ok.at(repo.shas["c"], [TEST]) == {TEST: MR.PASS}
    with pytest.raises(MR.ProbeError, match="prepare"):
        GitProber(repo.path, env=repo.env, prepare="false").at(repo.shas["c"], [TEST])


def _push(repo, names, **kw):
    commits = [(repo.shas[n], None) for n in names]
    return AR.GitRevert(repo.path).revert_and_push(
        commits[0][0],
        mainline=None,
        message="Revert several\n",
        branch="main",
        commits=commits,
        **kw,
    )


def test_several_landings_are_one_ordinary_commit_with_the_green_tree(repo):
    new = _push(repo, "cba", expect_head=repo.shas["c"], expect_tree_of=repo.shas["g"])
    assert repo.git("ls-remote", "origin", "refs/heads/main").split()[0] == new
    assert repo.git("rev-parse", f"{new}^") == repo.shas["c"], "on top of main, nothing rewritten"
    assert repo.git("rev-parse", f"{new}^{{tree}}") == repo.git(
        "rev-parse", f"{repo.shas['g']}^{{tree}}"
    )


def test_nothing_is_pushed_when_main_moved_or_the_tree_is_not_the_green_one(repo):
    before = repo.git("ls-remote", "origin", "refs/heads/main")
    with pytest.raises(AR.MainMoved):
        _push(repo, "b", expect_head=repo.shas["a"])
    with pytest.raises(AR.RevertFailed, match="not the tree"):
        _push(repo, "cb", expect_tree_of=repo.shas["g"])
    assert repo.git("ls-remote", "origin", "refs/heads/main") == before
    assert repo.git("status", "--porcelain") == ""


def test_a_revert_never_touches_a_checkout_with_uncommitted_work(repo):
    (repo.path / "value.py").write_text("VALUE = 99\n")
    with pytest.raises(AR.RevertFailed, match="uncommitted"):
        _push(repo, "b")
    assert (repo.path / "value.py").read_text() == "VALUE = 99\n"


def test_tags_say_whether_a_release_carries_a_commit(repo):
    tags = AR.GitTags(repo.path)
    assert tags.carried(repo.shas["a"]) is None, "no tag at all may be a checkout without tags"
    repo.git("tag", "v1.0.0", repo.shas["a"])
    assert tags.carried(repo.shas["a"]) is True and tags.carried(repo.shas["b"]) is False
    assert tags.at(repo.shas["a"]) == "v1.0.0" and tags.at(repo.shas["b"]) == ""


# -- reading a failing test another way -------------------------------------------------------

REPORT = (
    '<testsuites><testsuite><testcase classname="tests.infra.test_a.TestX" name="test_one"><failure/></testcase>'
    '<testcase classname="tests.test_b" name="test_two[a-b]"><error/></testcase>'
    '<testcase classname="tests.test_b" name="test_ok"/></testsuite></testsuites>'
)


def test_failing_tests_are_read_from_the_reports_of_the_right_attempt():
    assert junit_failed_ids(REPORT) == [
        "tests/infra/test_a.py::TestX::test_one",
        "tests/test_b.py::test_two[a-b]",
    ]
    assert junit_failed_ids("<!DOCTYPE x>" + REPORT) == [] and junit_failed_ids("not xml") == []
    held = io.BytesIO()
    with zipfile.ZipFile(held, "w") as z:
        z.writestr("junit.xml", REPORT)
    rows = [
        {
            "id": i,
            "name": "test-results-3.13-shard-1",
            "created_at": at,
            "size_in_bytes": 10,
            "expired": False,
        }
        for i, at in ((1, "2026-12-01T10:00:00Z"), (2, "2026-12-01T12:00:00Z"))
    ]
    asked: list[str] = []
    client = GhClient(
        lambda args: json.dumps({"artifacts": rows}),
        read_bytes=lambda path: asked.append(path) or held.getvalue(),
    )
    got = client.junit_failures(REPO, 5, since="2026-12-01T11:00:00Z", until="2026-12-01T13:00:00Z")
    assert len(got) == 2 and len(asked) == 1 and "/2/" in asked[0]


# -- configuration ----------------------------------------------------------------------------


def test_a_repository_without_the_table_gets_the_defaults_and_a_wrong_key_is_refused():
    assert parse_ci_health({}).restore == MR.RestoreConfig()
    for table in (
        {"after_minute": 5},
        {"max_reverts": -1},
        {"probe": "yes"},
        {"migrations": ["("]},
        {"probe_max_runs": 0},
    ):
        with pytest.raises(LanderRefused):
            MR.parse_restore({"main_restore": table})


def test_this_repository_s_config_and_prepare_command_exist():
    rules = load_ci_health(REPO_ROOT / ".axiom" / "release-lander.toml").restore
    assert rules.probe and (REPO_ROOT / rules.probe_prepare.split()[-1]).is_file()
    assert (REPO_ROOT / ".github" / "workflows" / rules.workflow).is_file()


# -- the skill --------------------------------------------------------------------------------


@pytest.fixture
def ctx(tmp_path):
    return SkillContext(registry=None, state_dir=tmp_path, logger=None, user_prompt=None)  # type: ignore[arg-type]


def _skill(world, ctx, monkeypatch, *, on="1", kill="", **params):
    from axiom.extensions.builtins.release.skills import auto_revert

    monkeypatch.setenv("AXIOM_AUTO_REVERT", on)
    monkeypatch.setenv("AXIOM_LANDER_KILL", kill)
    monkeypatch.setenv("AXIOM_RELEASE_LOCK", "")
    return auto_revert(
        {
            "repo": REPO,
            "sha": world.judged,
            "act": True,
            "quiet": True,
            "_client": world,
            "_git": world,
            "_sender": lambda r, a: None,
            "_config": CONFIG,
            "_tags": SimpleNamespace(at=lambda s: "", carried=lambda s: False),
            **params,
        },
        ctx,
    )


def test_the_kill_switch_stops_everything(ctx, monkeypatch, tmp_path):
    world = World(case(2921))
    result = _skill(world, ctx, monkeypatch, kill="1", plan_out=str(tmp_path / "plan.json"))
    assert world.pushed == [] and world.issues == [] and not (tmp_path / "plan.json").exists()
    assert "AXIOM_LANDER_KILL" in json.dumps(result.value)


def test_the_three_jobs_hand_over_through_files(ctx, monkeypatch, tmp_path):
    from axiom.extensions.builtins.release.skills import probe_main

    world, plan, out = World(case(2642)), tmp_path / "plan.json", tmp_path / "findings.json"
    assert (
        _skill(world, ctx, monkeypatch, plan_out=str(plan)).value["action"] == AR.PROBE
        and world.pushed == []
    )
    assert probe_main({"plan": str(plan), "out": str(out), "quiet": True, "_prober": world}, ctx).ok
    # The wall clock is far past the limit here, so only a named culprit gives one revert.
    assert _skill(world, ctx, monkeypatch, findings=str(out)).value["action"] == AR.REVERT
    assert [sha[:10] for sha, _ in world.pushed[0]["commits"]] == ["236cf75c2e"]


def test_the_verb_starts_in_a_fresh_process(tmp_path):
    """The probe job's own command: nothing else has imported the package's modules before it."""
    plan = tmp_path / "plan.json"
    plan.write_text(
        json.dumps(
            MR.Plan(
                repo=REPO, green="a" * 40, head="b" * 40, landings=[], tests=["t.py::t"], max_runs=1
            ).to_dict()
        )
    )
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "axiom.extensions.builtins.release.cli",
            "probe-main",
            "--plan",
            str(plan),
            "--out",
            str(tmp_path / "f.json"),
        ],
        cwd=REPO_ROOT,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads((tmp_path / "f.json").read_text())["unsettled"], (
        "a commit that does not exist settles nothing"
    )


def test_a_probe_job_that_died_reverts_nothing(ctx, monkeypatch, tmp_path):
    world = World(case(2642))
    assert (
        _skill(world, ctx, monkeypatch, findings=str(tmp_path / "missing.json")).value["action"]
        == AR.ASK
    )
    assert world.pushed == []


def test_a_repository_with_no_job_to_run_tests_asks_instead_of_waiting_for_one(ctx, monkeypatch):
    world = World(case(2642))
    assert _skill(world, ctx, monkeypatch).value["action"] == AR.ASK and len(world.issues) == 1


# -- the hourly watch keeps the time limit ----------------------------------------------------


def _reading(**kw):
    return SimpleNamespace(
        **{
            "state": ci_skill.RED,
            "red_since": "2026-12-01 13:30Z",
            "head_sha": "h" * 40,
            "verdict_sha": "h" * 40,
            **kw,
        }
    )


class Forge:
    def __init__(self, issues=()):
        self.issues, self.started = list(issues), []

    def open_issues(self, repo, label):
        return [i for i in self.issues if label in i["labels"]]

    def dispatch_workflow(self, repo, workflow, ref, inputs):
        self.started.append((workflow, ref, inputs))


def test_past_the_limit_the_watch_starts_the_judgement_on_main_s_head(monkeypatch):
    monkeypatch.setenv("AXIOM_AUTO_REVERT", "1")
    monkeypatch.delenv("AXIOM_LANDER_KILL", raising=False)
    forge = Forge()
    ci_skill._start_restore(forge, CONFIG, REPO, _reading(), act=True, now=NOW)
    assert forge.started == [("loop-auto-revert.yml", "main", {"sha": "h" * 40})]


@pytest.mark.parametrize("name", ["young", "green", "off", "killed", "running", "judged", "dry"])
def test_the_watch_starts_nothing_when(name, monkeypatch):
    monkeypatch.setenv("AXIOM_AUTO_REVERT", "0" if name == "off" else "1")
    monkeypatch.setenv("AXIOM_LANDER_KILL", "1" if name == "killed" else "")
    reading = _reading(
        **{
            "young": {"red_since": "2026-12-01 14:30Z"},
            "green": {"state": ci_skill.GREEN},
            "running": {"verdict_sha": "x"},
        }.get(name, {})
    )
    label = CONFIG.auto_revert_labels[0]
    forge = Forge(
        [{"labels": [label], "body": f"<!-- loop-auto-revert:judged={'h' * 40} -->"}]
        if name == "judged"
        else []
    )
    ci_skill._start_restore(forge, CONFIG, REPO, reading, act=name != "dry", now=NOW)
    assert forge.started == []


# -- the ask is delivered (#2601) -------------------------------------------------------------


def test_an_inbox_that_dies_with_the_process_is_not_a_delivery(monkeypatch):
    from axiom.extensions.builtins.notifications.inbox import InMemoryInboxStore
    from axiom.extensions.builtins.release.ci_health import alerts

    assert (
        alerts._lasting(SimpleNamespace(inbox_store=InMemoryInboxStore(), channel_configs={}))
        is False
    )
    assert (
        alerts._lasting(
            SimpleNamespace(inbox_store=InMemoryInboxStore(), channel_configs={"mail": {}})
        )
        is True
    )
    assert alerts._lasting(SimpleNamespace(inbox_store=object(), channel_configs={})) is True


def test_the_sweep_beside_the_database_passes_on_an_open_ask():
    from axiom.extensions.builtins.release.ci_health import report

    ask = {
        "repo": REPO,
        "number": 900,
        "title": "Main went red on abc; a person decides",
        "url": "https://forge/issues/900",
    }
    held = report.CIHealthReport(
        NOW.isoformat(), "example-org", (REPO,), 7, None, "ok", "ok", 0.0, asks=[ask]
    )
    calm = SimpleNamespace(alert=False, crossed=(), state="ok", previous="ok")
    (alert,) = [
        a
        for a in report._alerts(held, CIHealthConfig(), calm, acted=False)
        if a.kind == "auto_revert_ask"
    ]
    assert alert.detail == ask["url"]


# -- the workflow -----------------------------------------------------------------------------


def test_the_job_that_runs_main_s_code_holds_no_secret_and_cannot_write():
    text = (REPO_ROOT / ".github/workflows/loop-auto-revert.yml").read_text()
    flow = yaml.safe_load(text)
    probe = flow["jobs"]["probe"]
    assert probe["permissions"] == {"contents": "read"}
    held = json.dumps(probe)
    assert "secrets." not in held and "github.token" not in held and "GH_TOKEN" not in held
    checkout = next(
        s for s in probe["steps"] if str(s.get("uses", "")).startswith("actions/checkout@")
    )
    assert checkout["with"]["persist-credentials"] is False
    assert all("AXIOM_LANDER_KILL != '1'" in job["if"] for job in flow["jobs"].values())
    assert "--force" not in text


def test_the_jobs_that_decide_may_read_the_repairs_they_must_wait_for():
    flow = yaml.safe_load((REPO_ROOT / ".github/workflows/loop-auto-revert.yml").read_text())
    assert (
        flow["permissions"]["pull-requests"] == "read" and flow["permissions"]["checks"] == "read"
    )
    assert "permissions" not in flow["jobs"]["settle"]


def test_the_probe_setup_refuses_to_run_outside_a_ci_job(tmp_path):
    """It installs from a scratch tree and drops databases: never in an environment somebody uses."""
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_ACTIONS"}
    done = subprocess.run(
        [sys.executable, str(REPO_ROOT / ".github/scripts/rivet_probe_prepare.py")],
        env={
            **env,
            "RIVET_PROBE_TREE": str(tmp_path),
            "RIVET_PROBE_PG": "postgresql://localhost/x",
        },
        capture_output=True,
        text=True,
    )
    assert done.returncode != 0 and "only for a CI job" in done.stderr
