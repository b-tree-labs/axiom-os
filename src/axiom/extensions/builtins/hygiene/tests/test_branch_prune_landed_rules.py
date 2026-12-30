# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Which branches KEEL may delete (rules B1 and B4), local and remote. Real git repos.

B1: a branch is finished when its commits are on the default branch (ancestry, or the
same content after a squash), or a pull request merged at exactly its tip. A merged pull
request is not proof by itself: a commit made after the merge is work.
B4: a branch checked out in a worktree, or used as the head or base of an OPEN pull
request, is never proposed. Deleting a base closes the pull requests stacked on it.
When the open pull requests cannot be read, no remote branch is proposed.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from axiom.extensions.builtins.hygiene import branch_prune as bp
from axiom.extensions.builtins.hygiene._git_isolation import (
    assert_test_tmp_path,
    git_isolated_env,
)


def _git(repo: Path, *args: str) -> str:
    assert_test_tmp_path(repo)
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
        env=git_isolated_env(),
    ).stdout.strip()  # fmt: skip


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    upstream = tmp_path / "upstream.git"
    upstream.mkdir()
    _git(upstream, "init", "-q", "--bare", "-b", "main")
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "test@example.com")
    _git(r, "config", "user.name", "Test")
    _git(r, "remote", "add", "origin", str(upstream))
    (r / "README.md").write_text("seed\n")
    _git(r, "add", "README.md")
    _git(r, "commit", "-q", "-m", "init")
    _git(r, "push", "-q", "-u", "origin", "main")
    return r


def _work(repo: Path, name: str, *files: tuple[str, str], push: bool = True) -> str:
    _git(repo, "checkout", "-q", "-B", name, "main")
    for fname, text in files:
        (repo / fname).write_text(text)
        _git(repo, "add", fname)
        _git(repo, "commit", "-q", "-m", f"{name}: {fname}")
    sha = _git(repo, "rev-parse", "HEAD")
    if push:
        _git(repo, "push", "-q", "-u", "origin", name)
    _git(repo, "checkout", "-q", "main")
    return sha


def _squash_onto_main(repo: Path, *files: tuple[str, str]) -> None:
    for fname, text in files:
        (repo / fname).write_text(text)
        _git(repo, "add", fname)
    _git(repo, "commit", "-q", "-m", "squash (#1)")
    _git(repo, "push", "-q", "origin", "main")


def _prs(merged=None, open_=(), known=True) -> bp.PullRequests:
    return bp.PullRequests(
        merged_heads={b: frozenset(h) for b, h in (merged or {}).items()},
        open_branches=frozenset(open_),
        known=known,
    )


def _local(repo, prs):
    return {b for b, _ in bp.list_merged_local(repo, prs=prs)}


def _remote(repo, prs):
    return {b for b, _ in bp.list_merged_remote(repo, prs=prs)}


# --- B1 ---------------------------------------------------------------------------


def test_b1_a_pull_request_merged_at_this_tip_finishes_the_branch(repo):
    tip = _work(repo, "feat/reviewed", ("a.txt", "a\n"))
    _squash_onto_main(repo, ("a.txt", "a, edited in review\n"))  # content differs
    prs = _prs(merged={"feat/reviewed": [tip]})
    assert "feat/reviewed" in _local(repo, prs)
    assert "feat/reviewed" in _remote(repo, prs)


def test_b1_a_commit_after_the_merged_head_keeps_the_branch(repo):
    head = _work(repo, "feat/late", ("a.txt", "a\n"))
    _squash_onto_main(repo, ("a.txt", "a, edited in review\n"))
    _git(repo, "checkout", "-q", "feat/late")
    (repo / "b.txt").write_text("pushed two minutes too late\n")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "late")
    _git(repo, "push", "-q", "origin", "feat/late")
    _git(repo, "checkout", "-q", "main")
    prs = _prs(merged={"feat/late": [head]})
    assert "feat/late" not in _local(repo, prs)
    assert "feat/late" not in _remote(repo, prs)


def test_b1_a_squash_landed_remote_branch_is_found_without_any_pull_request(repo):
    _work(repo, "feat/squashed", ("a.txt", "one\n"), ("a.txt", "one\ntwo\n"))
    _squash_onto_main(repo, ("a.txt", "one\ntwo\n"))
    assert "feat/squashed" in _remote(repo, _prs())


def test_b1_unlanded_remote_work_is_not_proposed(repo):
    _work(repo, "feat/wip", ("w.txt", "w\n"))
    assert "feat/wip" not in _remote(repo, _prs())


# --- B4 ---------------------------------------------------------------------------


def test_b4_the_base_of_an_open_pull_request_is_never_proposed(repo):
    _work(repo, "feat/base", ("a.txt", "a\n"))
    _squash_onto_main(repo, ("a.txt", "a\n"))  # landed, but a stacked PR targets it
    prs = _prs(open_=["feat/base"])
    assert "feat/base" not in _local(repo, prs)
    assert "feat/base" not in _remote(repo, prs)


def test_b4_a_branch_checked_out_in_a_worktree_is_not_proposed_on_the_remote(repo, tmp_path):
    _work(repo, "feat/here", ("a.txt", "a\n"))
    _squash_onto_main(repo, ("a.txt", "a\n"))
    _git(repo, "worktree", "add", "-q", str(tmp_path / "here"), "feat/here")
    assert "feat/here" not in _remote(repo, _prs())


def test_b4_when_open_pull_requests_cannot_be_read_no_remote_branch_is_proposed(repo):
    _work(repo, "feat/done", ("a.txt", "a\n"))
    _squash_onto_main(repo, ("a.txt", "a\n"))
    assert _remote(repo, _prs(known=False)) == set()
    assert "feat/done" in _local(repo, _prs(known=False))  # local deletes are archived


def test_prune_of_remote_refs_refuses_when_open_pull_requests_are_unknown(repo, tmp_path):
    _work(repo, "feat/done", ("a.txt", "a\n"))
    _squash_onto_main(repo, ("a.txt", "a\n"))
    res = bp.prune(repo, state_dir=tmp_path / "s", remote=True, dry_run=True, prs=_prs(known=False))
    assert res.would_prune == [] and "open pull requests" in res.reason


# --- reading the pull requests ------------------------------------------------------


def test_pull_requests_are_read_in_two_calls_and_merged_heads_are_kept_per_branch(repo):
    calls = []

    def fake(cmd, cwd=None, timeout=None):
        calls.append(cmd)
        if "merged" in cmd:
            rows = [
                {"headRefName": "feat/a", "headRefOid": "1" * 40},
                {"headRefName": "feat/a", "headRefOid": "2" * 40},
            ]
        else:
            rows = [{"headRefName": "feat/top", "baseRefName": "feat/base"}]
        return 0, json.dumps(rows)

    prs = bp.pull_requests(repo, run=fake)
    assert len(calls) == 2
    assert prs.known
    assert prs.merged_heads["feat/a"] == frozenset({"1" * 40, "2" * 40})
    assert prs.open_branches == frozenset({"feat/top", "feat/base"})


def test_a_failed_read_of_open_pull_requests_is_unknown_not_empty(repo):
    def fake(cmd, cwd=None, timeout=None):
        return (1, "") if "open" in cmd else (0, "[]")

    assert not bp.pull_requests(repo, run=fake).known
