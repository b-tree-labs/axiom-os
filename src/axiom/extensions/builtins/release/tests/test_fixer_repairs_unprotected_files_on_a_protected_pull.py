# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Protected paths hold a merge. They do not stop the tier-1 fixer.

A pull request that also touches auth, a migration or a deploy workflow may
still have a failing test whose repair is an unprotected file (a baseline, a
fixture). The fixer is asked. It still cannot write the protected path. The
merge still waits for the owner. After a named check has already been rerun
and failed again, the lander asks the fixer instead of escalating.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.release.fixes import Diagnosis, Fix
from axiom.extensions.builtins.release.lander.actor import AlreadyCurrent, landing_block, run_actor
from axiom.extensions.builtins.release.lander.config import parse_config
from axiom.extensions.builtins.release.lander.model import FailingCheck, OpenPull
from axiom.extensions.builtins.release.llm_fixer import LLMFixProvider, Workspace
from axiom.infra.orchestrator.approval import ApprovalGate
from axiom.infra.orchestrator.approval_store import InMemoryActionStore

NOW = datetime.now(UTC)
HEAD = "abcdef1234"
PROTECTED = ("src/auth/session.py", "tests/census_baseline.txt")
BASELINE = "tests/census_baseline.txt"


def _pull(**kwargs) -> OpenPull:
    done = (NOW - timedelta(hours=8)).strftime("%Y-%m-%dT%H:%M:%SZ")
    base = dict(
        number=12,
        title="census",
        head_sha=HEAD,
        head_ref="feat/census",
        files=PROTECTED,
        checks="failing",
        mergeable=True,
        failing_checks=(FailingCheck("Backend unit tests", "", completed_at=done),),
        failure_log="AssertionError: census baseline entries must be deleted",
    )
    base.update(kwargs)
    return OpenPull(**base)


class Watched:
    """Records that the model was asked. Does not repair."""

    def __init__(self) -> None:
        self.called = False

    def complete_with_tools(self, messages, **kwargs):
        del messages, kwargs
        self.called = True
        return SimpleNamespace(success=True, text="", tool_use=[], error=None)


def _llm(tmp_path: Path, model: Watched) -> LLMFixProvider:
    cfg = tmp_path / "lander.toml"
    cfg.write_text("[fixer]\nenabled = true\nmax_attempts = 2\n", encoding="utf-8")

    def git(args, cwd=None):
        del cwd
        if args[0] == "ls-remote":
            return ""
        if args[0] == "worktree" and args[1] == "add":
            Path(args[-2]).mkdir(parents=True, exist_ok=True)
        return ""

    provider = LLMFixProvider(completer=model, git=git, gh=lambda args: "")
    provider.bind(
        config=SimpleNamespace(
            source=str(cfg), extra_path_rules=None, replaces_human_paths=False, repos=()
        )
    )
    return provider


def test_a_protected_pull_with_a_failing_test_is_handed_to_the_llm_fixer(tmp_path: Path):
    """A protected path is a merge hold, not a reason to skip the model."""
    model = Watched()
    provider = _llm(tmp_path, model)
    pull = _pull()
    diagnosis = Diagnosis("failing_test", pull.failure_log, pull.files)
    fix = provider.draft(diagnosis, pull)
    assert fix.reason != "human_route"
    assert model.called, fix.reason


def test_the_fixer_still_cannot_write_a_protected_path(tmp_path: Path):
    (tmp_path / "src" / "auth").mkdir(parents=True)
    (tmp_path / "src" / "auth" / "session.py").write_text("OK = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "census_baseline.txt").write_text("old\n", encoding="utf-8")
    workspace = Workspace(
        tmp_path,
        commands={},
        protected=lambda rel: rel.startswith("src/auth/"),
        log_reader=lambda name: "",
        check_names=("Backend unit tests",),
    )
    with pytest.raises(PermissionError, match="protected"):
        workspace.write_file("src/auth/session.py", "OK = 0\n")
    workspace.write_file(BASELINE, "new\n")
    assert (tmp_path / "src" / "auth" / "session.py").read_text(encoding="utf-8") == "OK = 1\n"
    assert (tmp_path / BASELINE).read_text(encoding="utf-8") == "new\n"
    assert workspace.written == {BASELINE}


def test_merge_of_a_protected_pull_still_requires_owner_approval():
    config = parse_config(
        'mode = "warn"\nland = true\n[raci]\napprovers = ["@ada:local"]\nauto_allowed = ["merge"]\n'
    )
    green = _pull(checks="passing", failing_checks=(), failure_log="")
    assert landing_block(green, config).startswith("protected:")


class _RepairFixes:
    """A fixer that edits only an unprotected baseline on a protected pull request."""

    name = "repair"

    def __init__(self) -> None:
        self.asked = 0

    def diagnose(self, pull: OpenPull) -> Diagnosis:
        if pull.checks == "passing":
            return Diagnosis("clear", "green", pull.files)
        return Diagnosis("failing_test", pull.failure_log, pull.files)

    def draft(self, diagnosis: Diagnosis, pull: OpenPull) -> Fix:
        del diagnosis
        self.asked += 1
        return Fix(
            summary="drop stale census rows",
            diff="baseline\n",
            kind="failing_test",
            writer="rivet-llm",
            paths=(BASELINE,),
        )


class _Effects:
    def __init__(self, *, reran: int = 0) -> None:
        self.sha = HEAD
        self.applied: list[str] = []
        self.landed: list[tuple[int, str, str]] = []
        self.reran = reran
        self.asked_rerun: list[str] = []
        self.checks = "failing"

    def main_green_at(self, base: str):
        del base
        return NOW - timedelta(hours=1)

    def head(self, number: int) -> str:
        del number
        return self.sha

    def update_branch(self, number: int, sha: str) -> str:
        del number, sha
        raise AlreadyCurrent("already current")

    def rerun_failed_once(self, sha: str) -> int:
        self.asked_rerun.append(sha)
        return self.reran

    def apply(self, number: int, fix: Fix, head_sha: str) -> str:
        del number
        assert head_sha == self.sha
        self.applied.append(fix.diff)
        self.sha = "fedcba9876"
        self.checks = "passing"
        return self.sha

    def rerun(self, number: int, sha: str) -> str:
        del number, sha
        return self.checks

    def land(self, number: int, sha: str, method: str) -> None:
        self.landed.append((number, sha, method))

    def add_label(self, *args):
        del args

    remove_label = add_label


def _config(**kwargs):
    config = parse_config(
        'mode = "warn"\nland = true\n'
        "[raci]\n"
        'approvers = ["@ada:local"]\n'
        'auto_approver = "@reviewer:local"\n'
        'auto_allowed = ["merge", "repair", "rerun", "update_branch"]\n'
    )
    return replace(config, **kwargs) if kwargs else config


def test_an_unprotected_repair_on_a_protected_pull_is_applied_and_the_merge_stays_held(
    tmp_path: Path,
):
    """The repair's own paths decide approval. Landing still waits on the owner."""
    provider = _RepairFixes()
    effects = _Effects()
    config = _config()
    recent = (NOW - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = run_actor(
        [_pull(failing_checks=(FailingCheck("Backend unit tests", "", completed_at=recent),))],
        repo="owner/name",
        config=config,
        state_dir=tmp_path,
        effects=effects,
        gate=ApprovalGate(InMemoryActionStore()),
        provider=provider,
    )
    assert provider.asked >= 1
    assert effects.applied == ["baseline\n"]
    assert effects.landed == []
    assert result.outcomes[0].reason != "human_route"
    assert str(result.outcomes[0].reason).startswith("protected:")
    held = landing_block(
        _pull(checks="passing", failing_checks=(), failure_log="", head_sha=effects.sha),
        config,
    )
    assert held.startswith("protected:")


def test_after_a_named_check_is_rerun_and_fails_again_the_lander_asks_the_fixer(tmp_path: Path):
    """One rerun is the flake check. A second failure is a repair, not a decision."""
    provider = _RepairFixes()
    effects = _Effects(reran=0)
    result = run_actor(
        [_pull()],
        repo="owner/name",
        config=_config(),
        state_dir=tmp_path,
        effects=effects,
        gate=ApprovalGate(InMemoryActionStore()),
        provider=provider,
    )
    assert HEAD in effects.asked_rerun
    assert provider.asked >= 1, result.outcomes[0].reason
    assert effects.applied == ["baseline\n"]
    assert "run again" not in result.outcomes[0].reason
    assert effects.landed == []
