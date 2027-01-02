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
POLICY_PATH = REPO / ".github" / "rivet" / "ci-scope.json"
POLICY = scope.load_policy(POLICY_PATH)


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


# --- Shadow: the decision runs beside the workflow's own and reports, without deciding ---


def _shadow(capsys, *argv):
    code = scope.main(["shadow", *argv])
    return code, capsys.readouterr().out


def test_shadow_agrees_when_the_workflow_made_the_same_call(capsys):
    code, out = _shadow(
        capsys,
        "--policy", str(POLICY_PATH),
        "--changed", "docs/guide.md",
        "--current", "full=false", "code=false", "migrations=false", "webapp=false",
    )
    assert code == 0
    assert "agree" in out and "differ" not in out


def test_shadow_names_each_output_that_differs_and_never_fails_the_job(capsys):
    """A template under .github is full today and narrowed by the policy: the saving it shows."""
    code, out = _shadow(
        capsys,
        "--policy", str(POLICY_PATH),
        "--changed", ".github/ISSUE_TEMPLATE/bug.md",
        "--current", "full=true", "code=true", "migrations=true", "webapp=true",
    )
    assert code == 0
    assert "differ" in out
    assert "full: workflow true, policy false" in out


def test_shadow_marks_a_run_the_policy_would_skip_but_the_workflow_runs_as_a_saving(capsys):
    _, out = _shadow(
        capsys,
        "--policy", str(POLICY_PATH),
        "--changed", ".github/ISSUE_TEMPLATE/bug.md",
        "--current", "full=true", "code=true",
    )
    assert "saving" in out


def test_shadow_marks_a_run_the_policy_adds_as_a_gap_in_todays_rule(capsys):
    _, out = _shadow(
        capsys,
        "--policy", str(POLICY_PATH),
        "--changed", ".github/workflows/ci.yml",
        "--current", "full=false", "code=true",
    )
    assert "wider" in out


def test_shadow_with_no_usable_policy_says_so_and_still_exits_zero(capsys, tmp_path):
    code, out = _shadow(
        capsys,
        "--policy", str(tmp_path / "absent.json"),
        "--changed", "src/x.py",
        "--current", "full=false", "code=true",
    )
    assert code == 0
    assert "no usable policy" in out


def test_shadow_says_when_only_the_label_keeps_a_run_full(capsys):
    """Today's rule adds the label itself, so agreement can hide a run the policy would narrow."""
    _, out = _shadow(
        capsys,
        "--policy", str(POLICY_PATH),
        "--changed", ".github/ISSUE_TEMPLATE/bug.md",
        "--label", "ci:full",
        "--current", "full=true", "code=true",
    )
    assert "agree" in out
    assert "only the label" in out
