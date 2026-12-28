# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""KEEL decides what each worktree needs, not only whether it is stale (rules W1-W9).

Every test builds real git repositories in a temp directory: the rules are about what
git can prove, so a mock would prove nothing.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.hygiene import worktree_disposition as wd
from axiom.extensions.builtins.hygiene._git_isolation import (
    assert_test_tmp_path,
    git_isolated_env,
)

LATER = 40 * 86400.0  # "now" for tests that need an idle worktree


def _git(cwd: Path, *args: str) -> str:
    assert_test_tmp_path(cwd)
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=git_isolated_env()
    ).stdout


def _commit(cwd: Path, name: str, text: str, msg: str) -> None:
    (cwd / name).parent.mkdir(parents=True, exist_ok=True)
    (cwd / name).write_text(text)
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", msg)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare", "-b", "main")
    r = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(origin), "repo")
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "T")
    _git(r, "checkout", "-q", "-b", "main")
    _commit(r, "README.md", "seed\n", "init")
    _git(r, "push", "-q", "-u", "origin", "main")
    return r


def _branch(repo: Path, name: str, *, push: bool = False) -> Path:
    target = repo.parent / name.replace("/", "-")
    _git(repo, "worktree", "add", "-q", "-b", name, str(target))
    _git(target, "config", "user.email", "t@example.com")
    _git(target, "config", "user.name", "T")
    if push:
        _git(target, "push", "-q", "-u", "origin", name)
    return target


def _only(repo: Path, **kw) -> wd.Disposition:
    out = wd.assess_repo(repo, now=kw.pop("now", time.time() + LATER), **kw)
    assert len(out) == 1, out
    return out[0]


def test_w2_a_squash_merged_branch_is_removable_by_content(repo: Path):
    wt = _branch(repo, "feat/a", push=True)
    _commit(wt, "a.txt", "one\n", "a1")
    _commit(wt, "a.txt", "one\ntwo\n", "a2")
    # main gets the same result as ONE different commit (a squash): not an ancestor, no patch-equivalent
    _commit(repo, "a.txt", "one\ntwo\n", "feat: a (#1)")
    _git(repo, "push", "-q", "origin", "main")
    d = _only(repo)
    assert d.action == wd.REMOVE
    assert "W2" in d.rules


def test_w1_a_cherry_picked_branch_is_removable_by_patch(repo: Path):
    wt = _branch(repo, "feat/b", push=True)
    _commit(wt, "b.txt", "b\n", "b1")
    sha = _git(wt, "rev-parse", "HEAD").strip()
    _git(repo, "cherry-pick", sha)
    _git(repo, "push", "-q", "origin", "main")
    d = _only(repo)
    assert d.action == wd.REMOVE
    assert "W1" in d.rules


def test_w3_a_closed_pr_with_unique_work_is_review_not_removal(repo: Path):
    wt = _branch(repo, "feat/c", push=True)
    _commit(wt, "c.txt", "c\n", "c1")
    _git(wt, "push", "-q", "origin", "feat/c")
    d = _only(repo, pr_state=lambda b: "CLOSED")
    assert d.action == wd.REVIEW
    assert "W3" in d.rules


def test_w4_generated_files_alone_do_not_make_a_landed_worktree_dirty(repo: Path):
    wt = _branch(repo, "feat/d", push=True)
    for rel in (
        ".axi/state.json",
        "runtime/chat.db",
        "node_modules/x/y.js",
        ".testmondata",
        "pkg/x.whl",
        "scripts/hooks/post-merge",
    ):
        p = wt / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    assert _only(repo).action == wd.REMOVE  # nothing unique: branch == main


def test_w4_unstaged_deletions_alone_are_not_work(repo: Path):
    _commit(repo, "docs/one.md", "1\n", "one")
    _commit(repo, "docs/two.md", "2\n", "two")
    _git(repo, "push", "-q", "origin", "main")
    wt = _branch(repo, "feat/e", push=True)
    (wt / "docs/one.md").unlink()
    (wt / "docs/two.md").unlink()
    d = _only(repo)
    assert d.action == wd.REMOVE
    assert "W4" in d.rules


def test_w5_commits_on_no_remote_are_preserved_never_removed(repo: Path):
    wt = _branch(repo, "feat/f")
    _commit(wt, "f.txt", "f\n", "f1")
    d = _only(repo)
    assert d.action == wd.PRESERVE
    assert "W5" in d.rules
    assert "push" in d.reason


def test_w5_real_uncommitted_work_that_main_lacks_is_preserved(repo: Path):
    wt = _branch(repo, "feat/g", push=True)
    (wt / "new.py").write_text("print('mine')\n")
    d = _only(repo)
    assert d.action == wd.PRESERVE
    assert "uncommitted" in d.reason


def test_w5_uncommitted_files_main_already_has_do_not_block_removal(repo: Path):
    _commit(repo, "k.py", "same\n", "k")
    _git(repo, "push", "-q", "origin", "main")
    wt = _branch(repo, "feat/h", push=True)
    (wt / "k.py").write_text("same\n")  # identical to main, e.g. redone by hand
    (wt / "k2.py").write_text("x")
    _commit(repo, "k2.py", "x", "k2")
    _git(repo, "push", "-q", "origin", "main")
    assert _only(repo).action == wd.REMOVE


def test_w6_pushed_unique_work_with_no_pr_goes_stale_into_open_pr(repo: Path):
    wt = _branch(repo, "feat/i", push=True)
    _commit(wt, "i.txt", "i\n", "i1")
    _git(wt, "push", "-q", "origin", "feat/i")
    assert _only(repo).action == wd.OPEN_PR
    assert (
        _only(repo, now=time.time() + 5 * 3600).action == wd.KEEP
    )  # past the activity window, not yet idle


def test_w6_an_open_pr_is_left_alone(repo: Path):
    wt = _branch(repo, "feat/j", push=True)
    _commit(wt, "j.txt", "j\n", "j1")
    _git(wt, "push", "-q", "origin", "feat/j")
    assert _only(repo, pr_state=lambda b: "OPEN").action == wd.KEEP


def test_w7_a_worktree_modified_in_the_last_hours_is_active(repo: Path):
    wt = _branch(repo, "feat/k")
    _commit(wt, "k.txt", "k\n", "k1")
    (wt / "wip.py").write_text("editing now\n")
    d = _only(repo, now=time.time())
    assert d.action == wd.ACTIVE
    assert "W7" in d.rules


def test_w8_detached_and_service_worktrees_are_kept(repo: Path, tmp_path: Path):
    anchor = tmp_path / "svc-anchor"
    _git(repo, "worktree", "add", "-q", "--detach", str(anchor))
    named = _branch(repo, "feat/axiom-service")
    out = {d.path.name: d for d in wd.assess_repo(repo, now=time.time() + LATER)}
    assert out["svc-anchor"].action == wd.KEEP
    assert out[named.name].action == wd.KEEP
    assert all("W8" in d.rules for d in out.values())


def test_the_primary_checkout_and_the_default_branch_are_never_assessed(repo: Path):
    assert wd.assess_repo(repo, now=time.time() + LATER) == []


def test_is_tool_dirt_is_exact_about_what_it_ignores():
    assert wd.is_tool_dirt(".axi/update-state.json")
    assert wd.is_tool_dirt("serving/webapp/node_modules")
    assert wd.is_tool_dirt("scripts/hooks/post-checkout")
    assert not wd.is_tool_dirt("src/pkg/runtime_config.py")
    assert not wd.is_tool_dirt("docs/specs/spec-x.md")


class _Gateway:
    def __init__(self, text: str, success: bool = True):
        self.text, self.success, self.calls = text, success, 0

    def complete(self, prompt, **kw):
        self.calls += 1
        assert kw["task"] == wd.TASK
        return SimpleNamespace(text=self.text, success=self.success)


def test_the_model_only_advises_and_never_changes_the_action(repo: Path):
    wt = _branch(repo, "feat/m", push=True)
    _commit(wt, "m.txt", "m\n", "m1")
    _git(wt, "push", "-q", "origin", "feat/m")
    ds = wd.assess_repo(repo, now=time.time() + LATER)
    assert ds[0].action == wd.OPEN_PR
    gw = _Gateway('{"verdict": "overcome", "why": "main renamed it"}')
    judged = wd.judge_worktrees(ds, repo, completer=gw)
    assert judged[0].action == wd.OPEN_PR
    assert judged[0].advice.startswith("model: overcome")
    assert gw.calls == 1


def test_a_model_that_fails_or_is_absent_leaves_the_result_unchanged(repo: Path):
    wt = _branch(repo, "feat/n", push=True)
    _commit(wt, "n.txt", "n\n", "n1")
    _git(wt, "push", "-q", "origin", "feat/n")
    ds = wd.assess_repo(repo, now=time.time() + LATER)
    assert wd.judge_worktrees(ds, repo, completer=_Gateway("", success=False)) == ds
    assert wd.judge_worktrees(ds, repo, completer=_Gateway("not json")) == ds
    removable = [wd.Disposition(Path("x"), "b", wd.REMOVE, ("W1",), "r")]
    gw = _Gateway("{}")
    assert wd.judge_worktrees(removable, repo, completer=gw) == removable
    assert gw.calls == 0  # nothing ambiguous, nothing asked


def test_the_pile_check_is_registered_in_the_git_audit_and_reports_one_line_per_kind(
    repo: Path, monkeypatch
):
    from axiom.extensions.builtins.hygiene import git_signals as gs

    assert gs.check_worktree_pile in gs.AUDIT_GIT_CHECKS
    monkeypatch.setattr(gs, "_pr_state_lookup", lambda r: lambda b: None)
    monkeypatch.setattr(gs._wd, "judge_worktrees", lambda ds, r, **kw: ds)
    a = _branch(repo, "feat/p1")
    _commit(a, "p1.txt", "p\n", "p1")  # unpushed -> preserve
    monkeypatch.setattr(gs._wd, "ACTIVE_HOURS", 0.0)
    found = gs.check_worktree_pile(repo)
    pres = [f for f in found if "unpreserved" in f.message]
    assert len(pres) == 1
    assert pres[0].severity.name == "WARNING"
    assert "feat/p1" in pres[0].message
    assert all(not f.auto_fixable for f in found)


def test_a_registered_products_state_dir_is_tool_dirt():
    """The product's own state directory (its CLI name) is tool dirt, without naming any product in code."""
    from axiom.extensions.builtins.hygiene import worktree_disposition as wd
    from axiom.infra import branding

    branding.register(branding.BrandingConfig(cli_name="acme"))
    try:
        assert wd.is_tool_dirt("src/.acme/cache/x.json")
        assert wd.is_tool_dirt(".axi/state.json")
        assert not wd.is_tool_dirt("src/acme/module.py")
    finally:
        branding.reset()
