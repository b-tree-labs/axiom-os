# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The fixer asks the model once per commit.

A repair waits for approval on ``rivet-fix/<number>-<head>``. Attempts are counted by branch and
the same head always has the same branch, so every later pass asked the model again, was refused
the push, and never reached the cap.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.release.fixes import Diagnosis
from axiom.extensions.builtins.release.lander.model import FailingCheck, OpenPull
from axiom.extensions.builtins.release.llm_fixer import LLMFixProvider


class Model:
    def __init__(self, *calls) -> None:
        self.calls, self.asked = list(calls), 0

    def complete_with_tools(self, messages, **kwargs):
        self.asked += 1
        use = [self.calls.pop(0)] if self.calls else []
        return SimpleNamespace(success=True, text="", tool_use=use, error=None)


def call(name, **values):
    return SimpleNamespace(name=name, input=values, tool_id="1")


@pytest.fixture
def world(tmp_path: Path):
    origin, clone = tmp_path / "origin.git", tmp_path / "clone"

    def git(*args, cwd=clone):
        who = ("-c", "user.name=t", "-c", "user.email=t@example.com")
        return subprocess.run(["git", *who, *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    git("clone", "-q", str(origin), str(clone), cwd=tmp_path)
    (clone / "a.py").write_text("x = 1\n")
    git("add", "."), git("commit", "-qm", "base"), git("push", "-q", "origin", "HEAD:main")
    git("checkout", "-qb", "feat/x")
    (clone / "a.py").write_text("x = 2\n")
    git("commit", "-qam", "change"), git("push", "-q", "origin", "feat/x")
    head = git("rev-parse", "HEAD").strip()
    config = tmp_path / "lander.toml"
    config.write_text("[fixer]\nenabled = true\nmax_attempts = 2\n")

    def provider(model):
        found = LLMFixProvider(completer=model, git=lambda a, cwd=None: git(*a, cwd=cwd or clone), gh=lambda a: "")
        found.bind(config=SimpleNamespace(source=str(config), extra_path_rules=None, replaces_human_paths=False, repos=()))
        return found

    pull = OpenPull(number=12, title="t", head_sha=head, head_ref="feat/x", files=("a.py",), checks="failing",
                    failing_checks=(FailingCheck("Lint", ""),))
    return SimpleNamespace(provider=provider, pull=pull, git=git, clone=clone)


LINT = Diagnosis("lint", "Lint failed", ("a.py",))


def test_a_repair_already_written_for_this_commit_is_filed_again_without_the_model(world):
    model = Model(call("replace_in_file", path="a.py", old="x = 2", new="x = 3"), call("finish", fixed=True, summary="set x"))
    first = world.provider(model).draft(LINT, world.pull)
    assert not first.needs_human and first.paths == ("a.py",)
    again = Model()
    second = world.provider(again).draft(LINT, world.pull)
    assert again.asked == 0
    assert (second.needs_human, second.branch, second.paths, second.diff_sha, second.target_ref) == (
        False, first.branch, first.paths, first.diff_sha, "feat/x")


def test_a_commit_the_model_gave_up_on_is_not_asked_about_again(world):
    assert world.provider(Model(call("finish", fixed=False, summary="unclear"))).draft(LINT, world.pull).needs_human
    again = Model()
    fix = world.provider(again).draft(LINT, world.pull)
    assert fix.needs_human and again.asked == 0
    assert "already tried" in fix.reason


def test_a_conflict_already_resolved_for_this_commit_is_not_paid_for_again(world):
    world.git("push", "-q", "origin", "HEAD:refs/heads/rivet-fix/12-" + world.pull.head_sha[:7])
    again = Model()
    fix = world.provider(again).draft(Diagnosis("merge_conflict", "conflict", ("a.py",)), world.pull)
    assert fix.needs_human and again.asked == 0
