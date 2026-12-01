# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The scope decision's safety rules: merge-base diff, fail open, add-only label, draft."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from axiom.extensions.builtins.release.lander import scope
from axiom.extensions.builtins.release.lander.checks import FULL_LABEL

REPO = Path(__file__).resolve().parents[2]
POLICY = scope.load_policy(REPO / ".github" / "rivet" / "ci-scope.json")


def test_the_axiom_policy_loads_and_names_the_lander_label():
    assert POLICY is not None
    assert POLICY.label == FULL_LABEL


@pytest.mark.parametrize("bad", ["missing", "garbage", "newer"])
def test_a_policy_that_cannot_be_used_runs_everything(tmp_path, bad):
    p = tmp_path / "ci-scope.json"
    if bad == "garbage":
        p.write_text("{not json")
    if bad == "newer":
        p.write_text(json.dumps({"schema": scope.SCHEMA + 1, "risk": []}))
    policy = scope.load_policy(p)
    assert policy is None
    s = scope.decide(["docs/a.md"], [], False, policy)
    assert s.full and s.code


def test_a_docs_only_change_is_narrowed_and_skips_code():
    s = scope.decide(["docs/adrs/adr-1.md"], [], False, POLICY)
    assert not s.full and not s.code and not any(s.groups.values())


def test_a_template_under_dot_github_is_not_a_risk_path():
    assert not scope.decide([".github/PULL_REQUEST_TEMPLATE.md"], [], False, POLICY).full


def test_a_workflow_change_is_full_and_asks_for_the_label():
    s = scope.decide([".github/workflows/ci.yml"], [], False, POLICY)
    assert s.full and s.add_label


def test_the_label_is_never_added_twice_or_removed():
    s = scope.decide([".github/workflows/ci.yml"], [FULL_LABEL], False, POLICY)
    assert s.full and not s.add_label
    s = scope.decide(["docs/a.md"], [FULL_LABEL], False, POLICY)
    assert s.full  # the label stays full even when the risky path left the diff


def test_a_draft_does_not_get_the_label_from_a_path_match():
    s = scope.decide([".github/workflows/ci.yml"], [], True, POLICY)
    assert not s.full and not s.add_label and not s.code


def test_an_explicit_label_wins_over_a_draft():
    assert scope.decide(["docs/a.md"], [FULL_LABEL], True, POLICY).full


def test_an_uncomputable_diff_runs_the_optional_groups():
    s = scope.decide(None, [], False, POLICY)
    assert s.code and all(s.groups.values()) and not s.full


def test_main_the_queue_and_tags_are_always_full():
    assert scope.decide([], [], False, POLICY, is_pull_request=False).full


def test_the_diff_is_taken_from_the_merge_base(tmp_path):
    """A branch behind main must not be charged with main's later changes."""

    def git(*a):
        subprocess.run(
            ["git", *a],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            env={
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@t",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@t",
                "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
            },
        )

    git("init", "-q", "-b", "main")
    (tmp_path / "a.txt").write_text("a")
    git("add", ".")
    git("commit", "-qm", "base")
    git("checkout", "-qb", "pr")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "n.md").write_text("n")
    git("add", ".")
    git("commit", "-qm", "pr")
    git("checkout", "-q", "main")
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github" / "workflows" / "ci.yml").write_text("x")
    git("add", ".")
    git("commit", "-qm", "main moves on")
    assert scope.changed_paths("main", "pr", tmp_path) == ["docs/n.md"]
    assert scope.changed_paths("nope", "pr", tmp_path) is None
