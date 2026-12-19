# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""RIVET R9 (#2398), first safety net: Dependabot patch bumps that touch only lockfiles land.

Owner decision 2026-12-15: RIVET may land a Dependabot pull request that is a patch-level
bump only, touches only lockfiles, and passes every required check. Everything else from
Dependabot stays with a person. The switch is off unless a repository turns it on.

Acceptance rows, one test or more each:

- R9-A1  off by default: without ``[dependabot] land_patch_lockfile = true`` nothing changes
- R9-A2  on: a Dependabot patch bump that touches only a lockfile lands, recorded as such
- R9-A3  the author must be Dependabot, on a Dependabot branch, with only Dependabot commits
- R9-A4  every dependency must be a patch bump, read from Dependabot's commit metadata;
         a grouped pull request with one minor bump is held, and so is missing metadata
- R9-A5  every changed file must be a lockfile: a lockfile plus a manifest is held, and so are
         a Dockerfile and a workflow
- R9-A6  every required check must be green: a red one is held and not handed to a fixer
- R9-A7  the kill switch stops it like any other landing
- R9-A8  every decision goes in the ledger with its own reason code
- R9-A9  the forge reads the commits of a Dependabot pull request, and nothing else's
- R9-A10 the switch is a true/false value; this repository turns it on
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from axiom.extensions.builtins.release.fixes import Diagnosis, Fix
from axiom.extensions.builtins.release.lander.actor import landing_block, run_actor
from axiom.extensions.builtins.release.lander.adapters import GitHubForge, parse_pr
from axiom.extensions.builtins.release.lander.config import LanderRefused, parse_config
from axiom.extensions.builtins.release.lander.decisions import JsonlDecisionLedger, decision_for
from axiom.extensions.builtins.release.lander.model import OpenPull, PullCommit
from axiom.extensions.builtins.release.lander.report import build_report
from axiom.extensions.builtins.release.tests.test_webhook_handoff import LabelEffects
from axiom.infra.orchestrator.approval import ApprovalGate
from axiom.infra.orchestrator.approval_store import InMemoryActionStore

HEAD = "abc1234567890abc"
REPO = "owner/name"
DEPENDABOT = "app/dependabot"
BOT_COMMITTER = ("dependabot[bot]",)
ROOT = Path(__file__).resolve().parents[6]


@pytest.fixture(autouse=True)
def _no_ambient_database(monkeypatch):
    monkeypatch.delenv("AXIOM_DB_URL", raising=False)


def _message(*updates: tuple[str, str]) -> str:
    """A Dependabot commit message with its ``updated-dependencies`` block."""
    entries = "".join(
        f"- dependency-name: {name}\n"
        f"  dependency-version: 1.2.4\n"
        f"  dependency-type: indirect\n"
        + (f"  update-type: version-update:semver-{kind}\n" if kind else "")
        + "  dependency-group: pip-root\n"
        for name, kind in updates
    )
    return (
        "build(deps): bump the pip-root group with 1 update\n\n"
        "Bumps the pip-root group with 1 update.\n\n"
        "---\nupdated-dependencies:\n" + entries + "...\n\n"
        "Signed-off-by: dependabot[bot] <support@github.com>\n"
    )


PATCH = _message(("idna", "patch"))


def _config(on: bool | None = True, extra: str = "") -> object:
    text = (
        'mode = "warn"\n'
        'language = "python"\n'
        "[raci]\n"
        'approvers = ["@ada:local"]\n'
        'auto_allowed = ["merge"]\n'
    )
    if on is not None:
        text += f"[dependabot]\nland_patch_lockfile = {'true' if on else 'false'}\n"
    return parse_config(text + extra)


def _bot_pull(**kwargs: object) -> OpenPull:
    base: dict[str, object] = dict(
        number=41,
        title="build(deps): bump the pip-root group with 1 update",
        head_sha=HEAD,
        head_ref="dependabot/pip/pip-root-abc123def4",
        author=DEPENDABOT,
        files=("uv.lock",),
        checks="passing",
        mergeable=True,
        commits=(PullCommit(PATCH, BOT_COMMITTER),),
    )
    base.update(kwargs)
    return OpenPull(**base)  # type: ignore[arg-type]


class _Clear:
    """Clear on green; on red, a fixer that would repair it (it must never be asked)."""

    def __init__(self) -> None:
        self.drafted: list[int] = []

    def diagnose(self, pull: OpenPull) -> Diagnosis:
        if pull.checks == "passing" and pull.mergeable is not False:
            return Diagnosis("clear", "checks passing", pull.files)
        return Diagnosis("failing_test", "red", pull.files)

    def draft(self, diagnosis: Diagnosis, pull: OpenPull) -> Fix:
        if diagnosis.kind == "clear":
            return Fix(summary="land", kind="land")
        self.drafted.append(pull.number)
        return Fix(summary=diagnosis.kind, needs_human=True, reason="no fixer configured")


def _act(tmp_path: Path, pulls: list[OpenPull], *, config: object | None = None, environ: dict | None = None):
    effects = LabelEffects()
    provider = _Clear()
    result = run_actor(
        pulls,
        repo=REPO,
        config=config if config is not None else _config(),  # type: ignore[arg-type]
        state_dir=tmp_path,
        effects=effects,
        gate=ApprovalGate(InMemoryActionStore()),
        provider=provider,
        environ=environ if environ is not None else {},
    )
    return result, effects, [r for r in JsonlDecisionLedger(tmp_path).records(REPO) if r.pr]


# -- R9-A1 off by default ------------------------------------------------------------


def test_r9_a1_off_by_default_an_eligible_dependabot_pull_is_still_held(tmp_path: Path):
    config = _config(on=None)
    assert config.dependabot_land_patch_lockfile is False  # type: ignore[attr-defined]
    result, effects, records = _act(tmp_path, [_bot_pull()], config=config)
    assert effects.landed == []
    assert result.outcomes[0].reason == "protected:dependency"
    assert records[0].reason_code == "protected-path"


def test_r9_a1_off_when_set_false():
    reason = landing_block(_bot_pull(), _config(on=False))  # type: ignore[arg-type]
    assert reason == "protected:dependency"


# -- R9-A2 an eligible pull lands ----------------------------------------------------


def test_r9_a2_a_patch_bump_touching_only_a_lockfile_lands(tmp_path: Path):
    result, effects, records = _act(tmp_path, [_bot_pull()])
    assert effects.landed == [(41, effects.sha, "merge")]
    assert result.outcomes[0].status == "landed"
    assert records[0].decision == "land"
    assert records[0].reason_code == "dependabot-patch-lockfile"


@pytest.mark.parametrize(
    "lockfile",
    [
        "uv.lock",
        "poetry.lock",
        "Pipfile.lock",
        "web/package-lock.json",
        "web/npm-shrinkwrap.json",
        "web/pnpm-lock.yaml",
        "web/yarn.lock",
        "web/bun.lock",
        "crates/Cargo.lock",
        "svc/go.sum",
        "ruby/Gemfile.lock",
        "php/composer.lock",
    ],
)
def test_r9_a2_each_known_lockfile_is_admitted(lockfile: str):
    assert landing_block(_bot_pull(files=(lockfile,)), _config()) == ""  # type: ignore[arg-type]


def test_r9_a2_several_lockfiles_in_one_grouped_pull_land():
    grouped = _message(("idna", "patch"), ("certifi", "patch"), ("urllib3", "patch"))
    pull = _bot_pull(files=("uv.lock", "packages/x/uv.lock"), commits=(PullCommit(grouped, BOT_COMMITTER),))
    assert landing_block(pull, _config()) == ""  # type: ignore[arg-type]


# -- R9-A3 the author must be Dependabot --------------------------------------------


def test_r9_a3_a_person_on_a_dependabot_branch_is_held(tmp_path: Path):
    result, effects, records = _act(tmp_path, [_bot_pull(author="mallory")])
    assert effects.landed == []
    assert "dependabot-not-dependabot" in result.outcomes[0].reason
    assert records[0].reason_code == "dependabot-not-dependabot"


def test_r9_a3_dependabot_as_author_on_another_branch_is_held():
    reason = landing_block(_bot_pull(head_ref="topic/sneaky"), _config())  # type: ignore[arg-type]
    assert reason.startswith("protected:dependency")
    assert "dependabot-not-dependabot" in reason


def test_r9_a3_a_commit_a_person_pushed_onto_the_branch_holds_it():
    pushed = (PullCommit(PATCH, BOT_COMMITTER), PullCommit("tweak the lockfile", ("mallory",)))
    reason = landing_block(_bot_pull(commits=pushed), _config())  # type: ignore[arg-type]
    assert "dependabot-foreign-commit" in reason


def test_r9_a3_a_commit_with_no_author_holds_it():
    reason = landing_block(_bot_pull(commits=(PullCommit(PATCH, ()),)), _config())  # type: ignore[arg-type]
    assert "dependabot-foreign-commit" in reason


def test_r9_a3_a_human_pull_touching_a_lockfile_is_unchanged():
    human = _bot_pull(author="ada", head_ref="topic/lock", commits=())
    assert landing_block(human, _config()) == "protected:dependency"  # type: ignore[arg-type]


# -- R9-A4 every dependency must be a patch bump ------------------------------------


def test_r9_a4_a_minor_bump_is_held(tmp_path: Path):
    minor = _bot_pull(commits=(PullCommit(_message(("idna", "minor")), BOT_COMMITTER),))
    result, effects, records = _act(tmp_path, [minor])
    assert effects.landed == []
    assert result.outcomes[0].reason.startswith("protected:dependency")
    assert "dependabot-not-patch" in result.outcomes[0].reason
    assert "idna" in result.outcomes[0].reason
    assert records[0].reason_code == "dependabot-not-patch"


def test_r9_a4_a_major_bump_is_held():
    major = _bot_pull(commits=(PullCommit(_message(("idna", "major")), BOT_COMMITTER),))
    assert "dependabot-not-patch" in landing_block(major, _config())  # type: ignore[arg-type]


def test_r9_a4_a_grouped_pull_with_one_minor_bump_is_held(tmp_path: Path):
    grouped = _message(("idna", "patch"), ("certifi", "minor"), ("urllib3", "patch"))
    pull = _bot_pull(commits=(PullCommit(grouped, BOT_COMMITTER),))
    result, effects, records = _act(tmp_path, [pull])
    assert effects.landed == []
    assert "dependabot-not-patch" in result.outcomes[0].reason
    assert "certifi" in result.outcomes[0].reason
    assert records[0].reason_code == "dependabot-not-patch"


def test_r9_a4_a_dependency_with_no_update_type_is_held():
    unknown = _bot_pull(commits=(PullCommit(_message(("idna", "patch"), ("certifi", "")), BOT_COMMITTER),))
    reason = landing_block(unknown, _config())  # type: ignore[arg-type]
    assert "dependabot-update-type-unknown" in reason
    assert "certifi" in reason


def test_r9_a4_no_metadata_is_held():
    bare = _bot_pull(commits=(PullCommit("Bump idna from 1.2.3 to 1.2.4", BOT_COMMITTER),))
    assert "dependabot-metadata-missing" in landing_block(bare, _config())  # type: ignore[arg-type]


def test_r9_a4_unread_commits_are_held():
    assert "dependabot-metadata-missing" in landing_block(_bot_pull(commits=()), _config())  # type: ignore[arg-type]


def test_r9_a4_the_title_alone_never_admits_it():
    """A title that says patch is not Dependabot's metadata."""
    pull = _bot_pull(
        title="build(deps): bump idna from 1.2.3 to 1.2.4 (semver-patch)",
        commits=(PullCommit(_message(("idna", "minor")), BOT_COMMITTER),),
    )
    assert "dependabot-not-patch" in landing_block(pull, _config())  # type: ignore[arg-type]


# -- R9-A5 every changed file must be a lockfile ------------------------------------


def test_r9_a5_a_lockfile_plus_a_manifest_is_held(tmp_path: Path):
    pull = _bot_pull(files=("pyproject.toml", "uv.lock"))
    result, effects, records = _act(tmp_path, [pull])
    assert effects.landed == []
    assert "dependabot-not-lockfile-only" in result.outcomes[0].reason
    assert "pyproject.toml" in result.outcomes[0].reason
    assert records[0].reason_code == "dependabot-not-lockfile-only"


@pytest.mark.parametrize(
    "path",
    [
        "web/package.json",
        "requirements-dev.txt",
        "docker/Dockerfile",
        ".github/workflows/ci.yml",
        "src/app.py",
    ],
)
def test_r9_a5_anything_but_a_lockfile_is_held(path: str):
    reason = landing_block(_bot_pull(files=("uv.lock", path)), _config())  # type: ignore[arg-type]
    assert reason.startswith("protected:")
    assert "dependabot-not-lockfile-only" in reason


def test_r9_a5_a_workflow_bump_alone_is_held():
    actions = _bot_pull(head_ref="dependabot/github_actions/github-actions-abc", files=(".github/workflows/ci.yml",))
    reason = landing_block(actions, _config())  # type: ignore[arg-type]
    assert reason.startswith("protected:")
    assert "workflow" in reason.split(" ", 1)[0]
    assert "dependabot-not-lockfile-only" in reason


def test_r9_a5_a_lockfile_under_another_protected_path_is_held():
    reason = landing_block(_bot_pull(files=("security/uv.lock",)), _config())  # type: ignore[arg-type]
    assert "dependabot-protected-path" in reason


def test_r9_a5_no_files_read_is_held():
    """An empty file list is unread, not "nothing but lockfiles"."""
    pull = _bot_pull(files=())
    config = _config()
    from axiom.extensions.builtins.release.lander.dependabot import patch_lockfile_verdict

    verdict = patch_lockfile_verdict(pull, config)  # type: ignore[arg-type]
    assert verdict is not None and not verdict.eligible
    assert verdict.code == "dependabot-not-lockfile-only"


# -- R9-A6 every required check must be green ---------------------------------------


@pytest.mark.parametrize("checks", ["failing", "pending", "unknown"])
def test_r9_a6_a_check_that_is_not_green_holds_it(tmp_path: Path, checks: str):
    effects = LabelEffects()
    provider = _Clear()
    result = run_actor(
        [_bot_pull(checks=checks)],
        repo=REPO,
        config=_config(),  # type: ignore[arg-type]
        state_dir=tmp_path,
        effects=effects,
        gate=ApprovalGate(InMemoryActionStore()),
        provider=provider,
        environ={},
    )
    assert effects.landed == []
    assert effects.applied == []
    assert result.outcomes[0].status != "landed"


def test_r9_a6_red_is_never_handed_to_a_fixer():
    from axiom.extensions.builtins.release.lander.actor import fixer_block

    assert fixer_block(_bot_pull(checks="failing"), _config()) == "protected:dependency"  # type: ignore[arg-type]


def test_r9_a6_a_check_that_goes_red_before_the_merge_holds_it(tmp_path: Path):
    effects = LabelEffects()
    effects.checks = "failing"
    run_actor(
        [_bot_pull()],
        repo=REPO,
        config=_config(),  # type: ignore[arg-type]
        state_dir=tmp_path,
        effects=effects,
        gate=ApprovalGate(InMemoryActionStore()),
        provider=_Clear(),
        environ={},
    )
    assert effects.landed == []


def test_r9_a6_a_conflict_or_a_draft_still_holds_it():
    assert landing_block(_bot_pull(mergeable=False), _config()) == "conflict"  # type: ignore[arg-type]
    assert landing_block(_bot_pull(draft=True), _config()) == "draft"  # type: ignore[arg-type]
    assert landing_block(
        _bot_pull(labels=("hold: owner review",)), _config(extra='[hold]\nlabels = ["hold: owner review"]\n')  # type: ignore[arg-type]
    ).startswith("held_for_owner_review")


# -- R9-A7 the kill switch ----------------------------------------------------------


def test_r9_a7_the_kill_switch_stops_it(tmp_path: Path):
    result, effects, _ = _act(tmp_path, [_bot_pull()], environ={"AXIOM_LANDER_KILL": "1"})
    assert result.stopped == "kill-switch"
    assert effects.landed == []


def test_r9_a7_land_false_stops_it():
    config = replace(_config(), land=False)  # type: ignore[type-var]
    assert landing_block(_bot_pull(), config).startswith("land = false")  # type: ignore[arg-type]


# -- R9-A8 the ledger ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("reason", "code"),
    [
        ("protected:dependency (dependabot-not-patch: idna is semver-minor)", "dependabot-not-patch"),
        ("protected:dependency (dependabot-not-lockfile-only: pyproject.toml)", "dependabot-not-lockfile-only"),
        ("protected:dependency (dependabot-not-dependabot: author mallory)", "dependabot-not-dependabot"),
        ("protected:dependency (dependabot-foreign-commit: mallory)", "dependabot-foreign-commit"),
        ("protected:dependency (dependabot-metadata-missing: no commits)", "dependabot-metadata-missing"),
        ("protected:dependency (dependabot-update-type-unknown: certifi)", "dependabot-update-type-unknown"),
        ("protected:dependency (dependabot-protected-path: security)", "dependabot-protected-path"),
        ("protected:dependency", "protected-path"),
    ],
)
def test_r9_a8_each_hold_has_its_own_reason_code(reason: str, code: str):
    assert decision_for("escalated", reason) == ("hold", code)


def test_r9_a8_a_landing_under_the_rule_has_its_code():
    assert decision_for("landed", "dependabot-patch-lockfile: idna") == ("land", "dependabot-patch-lockfile")
    assert decision_for("landed", "") == ("land", "")


def test_r9_a8_the_report_does_not_list_an_eligible_pull_for_a_person():
    report = build_report([_bot_pull()], repo=REPO, config=_config(), tier_map=None)  # type: ignore[arg-type]
    assert all(item.number != 41 for item in report.needs_human)
    held = build_report([_bot_pull(files=("pyproject.toml", "uv.lock"))], repo=REPO, config=_config(), tier_map=None)  # type: ignore[arg-type]
    assert [item.number for item in held.needs_human] == [41]


# -- R9-A9 the forge reads Dependabot's commits -------------------------------------


def _gh_commits(message: str, login: str = "dependabot[bot]") -> list[dict]:
    headline, _, body = message.partition("\n")
    return [{"messageHeadline": headline, "messageBody": body.lstrip("\n"), "authors": [{"login": login}]}]


def test_r9_a9_parse_pr_reads_commits():
    pull = parse_pr(
        {
            "number": 41,
            "title": "bump",
            "headRefName": "dependabot/pip/pip-root-abc",
            "headRefOid": HEAD,
            "author": {"login": DEPENDABOT, "is_bot": True},
            "files": [{"path": "uv.lock"}],
            "checks": "passing",
            "commits": _gh_commits(PATCH),
        }
    )
    assert pull.commits[0].authors == ("dependabot[bot]",)
    assert "version-update:semver-patch" in pull.commits[0].message
    assert landing_block(replace(pull, mergeable=True), _config()) == ""  # type: ignore[arg-type]


def test_r9_a9_the_forge_asks_for_commits_only_on_a_dependabot_pull():
    asked: list[list[str]] = []
    rows = [
        {"number": 41, "headRefName": "dependabot/pip/pip-root-abc", "headRefOid": HEAD, "author": {"login": DEPENDABOT}},
        {"number": 42, "headRefName": "topic/x", "headRefOid": HEAD, "author": {"login": "ada"}},
    ]

    def runner(args: list[str]) -> str:
        asked.append(args)
        if args[:2] == ["pr", "list"]:
            return json.dumps(rows)
        if args[:2] == ["pr", "view"]:
            fields = args[args.index("--json") + 1]
            detail: dict = {"files": [{"path": "uv.lock"}], "statusCheckRollup": []}
            if "commits" in fields.split(","):
                detail["commits"] = _gh_commits(PATCH)
            return json.dumps(detail)
        return "null"

    pulls = GitHubForge(runner).list_open(REPO)
    views = {args[2]: args[args.index("--json") + 1] for args in asked if args[:2] == ["pr", "view"]}
    assert "commits" in views["41"].split(",")
    assert "commits" not in views["42"].split(",")
    by_number = {pull.number: pull for pull in pulls}
    assert by_number[41].commits and not by_number[42].commits


# -- R9-A10 the switch --------------------------------------------------------------


def test_r9_a10_the_switch_must_be_true_or_false():
    with pytest.raises(LanderRefused):
        _config(on=None, extra='[dependabot]\nland_patch_lockfile = "yes"\n')
    with pytest.raises(LanderRefused):
        parse_config('dependabot = 1\n[raci]\napprovers = ["@ada:local"]\n')


def test_r9_a10_this_repository_turns_it_on_and_the_example_leaves_it_off():
    own = parse_config((ROOT / ".axiom" / "release-lander.toml").read_text(encoding="utf-8"))
    assert own.dependabot_land_patch_lockfile is True
    example = parse_config((ROOT / "actions" / "rivet-land" / "release-lander.example.toml").read_text(encoding="utf-8"))
    assert example.dependabot_land_patch_lockfile is False
    assert "land_patch_lockfile" in (ROOT / "actions" / "rivet-land" / "release-lander.example.toml").read_text(
        encoding="utf-8"
    )
