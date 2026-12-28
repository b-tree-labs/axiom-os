# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What KEEL says about a worktree beyond "landed or not" (rules W12 to W19).

Each case is one a person had to work out by hand during a walk of a real pile: a commit
that missed its merge, a branch name reused after its pull request finished, the same
change sitting in two worktrees, a pull request closed on purpose, an upstream pointing
at another branch, and instructions that still call a dead worktree current.
Real git repositories in a temp directory.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from axiom.extensions.builtins.hygiene import worktree_disposition as wd
from axiom.extensions.builtins.hygiene._git_isolation import (
    assert_test_tmp_path,
    git_isolated_env,
)

LATER = 40 * 86400.0
BODY = "".join(f"line {i}\n" for i in range(1, 41))


def _git(cwd: Path, *args: str, ok: bool = True) -> str:
    assert_test_tmp_path(cwd)
    return subprocess.run(
        ["git", *args], cwd=cwd, check=ok, capture_output=True, text=True, env=git_isolated_env()
    ).stdout


def _commit(cwd: Path, name: str, text: str, msg: str) -> str:
    (cwd / name).parent.mkdir(parents=True, exist_ok=True)
    (cwd / name).write_text(text)
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", msg)
    return _git(cwd, "rev-parse", "HEAD").strip()


def _ident(cwd: Path) -> None:
    _git(cwd, "config", "user.email", "t@example.com")
    _git(cwd, "config", "user.name", "T")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare", "-b", "main")
    r = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(origin), "repo")
    _ident(r)
    _git(r, "checkout", "-q", "-b", "main")
    _commit(r, "README.md", "seed\n", "init")
    _commit(r, "f.txt", BODY, "body")
    _git(r, "push", "-q", "-u", "origin", "main")
    return r


def _branch(repo: Path, name: str, *, push: bool = True, at: str | None = None) -> Path:
    target = repo.parent / name.replace("/", "-")
    args = ["worktree", "add", "-q", "-b", name, str(target)]
    _git(repo, *args, *([at] if at else []))
    _ident(target)
    if push:
        _git(target, "push", "-q", "-u", "origin", name)
    return target


def _line(text: str, n: int, new: str) -> str:
    lines = text.splitlines(keepends=True)
    lines[n - 1] = new + "\n"
    return "".join(lines)


def _all(repo: Path, **kw) -> dict[str, wd.Disposition]:
    kw.setdefault("in_use", lambda p: False)
    out = wd.assess_repo(repo, now=kw.pop("now", time.time() + LATER), **kw)
    return {d.path.name: d for d in out}


def _only(repo: Path, **kw) -> wd.Disposition:
    out = _all(repo, **kw)
    assert len(out) == 1, out
    return next(iter(out.values()))


# --- W19: commits made after the merged pull request's head ---------------------


def _late_commit(repo: Path, *, lands: bool) -> tuple[Path, str]:
    wt = _branch(repo, "feat/late")
    head = _commit(wt, "a.txt", "a\n", "the part that was merged")
    _commit(repo, "a.txt", "a\n", "feat: a (#3)")  # the pull request lands at `head`
    _commit(wt, "b.txt", "b\n", "one more thing, pushed too late")
    _commit(wt, "CHANGELOG.md", "notes for b\n", "changelog for b")
    _git(wt, "push", "-q", "origin", "feat/late")
    if lands:
        _commit(repo, "b.txt", "b\n", "feat: b, from another branch (#4)")
        _commit(repo, "CHANGELOG.md", "notes, rewritten at release\n", "release notes")
    _git(repo, "push", "-q", "origin", "main")
    return wt, head


def test_w19_a_commit_that_missed_its_merge_is_named_and_a_follow_up_is_asked_for(repo: Path):
    _, head = _late_commit(repo, lands=False)
    d = _only(repo, pr_state=lambda b: "MERGED", pr_head=lambda b: head)
    assert d.action == wd.REVIEW
    assert "W19" in d.rules
    assert "2 commit(s)" in d.reason and "follow-up" in d.reason


def test_w19_late_commits_that_landed_by_another_route_are_removable(repo: Path):
    _, head = _late_commit(repo, lands=True)
    d = _only(repo, pr_state=lambda b: "MERGED", pr_head=lambda b: head)
    assert d.action == wd.REMOVE, d
    assert "W19" in d.rules
    # the changelog differs on main, as it always does; that alone does not block
    assert "CHANGELOG.md" in d.reason


# --- W14: a branch name reused after its pull request finished ------------------


def test_w14_new_work_on_a_finished_pull_requests_branch_name_is_not_read_as_landed(repo: Path):
    old = _branch(repo, "test/proof")
    old_head = _commit(old, "old.txt", "old\n", "the old work")
    _git(old, "push", "-q", "origin", "test/proof")
    _commit(repo, "old.txt", "old\n", "test: old (#5)")
    _git(repo, "push", "-q", "origin", "main")
    _git(repo, "worktree", "remove", "--force", str(old))
    _git(repo, "branch", "-q", "-D", "test/proof")
    # weeks later the same name is used again, from main, and never pushed
    wt = _branch(repo, "test/proof", push=False, at="main")
    _commit(wt, "new.txt", "new\n", "a new proof under the old name")
    d = _only(repo, pr_state=lambda b: "MERGED", pr_head=lambda b: old_head)
    assert d.action == wd.PRESERVE
    assert "W14" in d.rules
    assert "test/proof-r2" in d.reason


# --- W15: the same change in two worktrees --------------------------------------


def test_w15_the_copy_further_from_main_is_removable_and_the_nearer_one_is_kept(repo: Path):
    first = _branch(repo, "docs/names", push=False)
    sha = _commit(first, "names.md", "the names\n", "docs: the names")
    _commit(repo, "other.txt", "o\n", "main moves on")
    _git(repo, "push", "-q", "origin", "main")
    second = _branch(repo, "docs/names-r2", push=False, at="main")
    _git(second, "cherry-pick", sha)
    out = _all(repo)
    assert out[second.name].action == wd.PRESERVE  # the surviving copy is still unpushed
    assert out[first.name].action == wd.REMOVE
    assert "W15" in out[first.name].rules and second.name in out[first.name].reason


def test_w15_two_worktrees_with_different_changes_are_both_preserved(repo: Path):
    a = _branch(repo, "docs/a", push=False)
    _commit(a, "a.md", "a\n", "docs: a")
    b = _branch(repo, "docs/b", push=False)
    _commit(b, "b.md", "b\n", "docs: b")
    out = _all(repo)
    assert {d.action for d in out.values()} == {wd.PRESERVE}


# --- W18: a pull request closed on purpose --------------------------------------


def _closed(repo: Path) -> Path:
    wt = _branch(repo, "fix/dup")
    _commit(wt, "dup.txt", "d\n", "a fix another change made unnecessary")
    _git(wt, "push", "-q", "origin", "fix/dup")
    return wt


def test_w18_closed_with_a_stated_reason_and_safe_on_the_remote_is_removable(repo: Path):
    _closed(repo)
    d = _only(
        repo,
        pr_state=lambda b: "CLOSED",
        pr_closed_reason=lambda b: "Closing as a duplicate: #12 fixes the cause.",
    )
    assert d.action == wd.REMOVE
    assert "W18" in d.rules
    assert "duplicate" in d.reason and "remote" in d.reason


def test_w18_closed_with_no_reason_is_still_review(repo: Path):
    _closed(repo)
    d = _only(repo, pr_state=lambda b: "CLOSED", pr_closed_reason=lambda b: None)
    assert d.action == wd.REVIEW


def test_w18_a_closed_pull_request_with_unpushed_commits_is_never_removable(repo: Path):
    wt = _closed(repo)
    _commit(wt, "more.txt", "m\n", "not pushed")
    d = _only(repo, pr_state=lambda b: "CLOSED", pr_closed_reason=lambda b: "duplicate of #12")
    assert d.action == wd.PRESERVE


def test_a_closing_comment_is_a_reason_only_when_it_says_why():
    assert wd.closing_reason(["LGTM", "Closing as a duplicate: #12 fixes the cause."])
    assert wd.closing_reason(["superseded by the v2 branch"])
    assert wd.closing_reason(["thanks!", "will pick this up next week"]) is None
    assert wd.closing_reason([]) is None


# --- W13: an upstream that names a different branch -----------------------------


def test_w13_an_upstream_pointing_at_another_branch_is_noted_with_the_fix(repo: Path):
    _branch(repo, "feat/other")
    wt = _branch(repo, "feat/mine", push=False)
    _commit(wt, "m.txt", "m\n", "mine")
    _git(wt, "branch", "-q", "--set-upstream-to=origin/feat/other")
    d = _only_named(repo, wt.name)
    assert d.action == wd.PRESERVE
    assert any("W13" in n and "feat/other" in n for n in d.notes)


def _only_named(repo: Path, name: str) -> wd.Disposition:
    return _all(repo)[name]


# --- every disposition says how far behind it is and what it holds --------------


def test_a_disposition_reports_commits_behind_and_its_net_content(repo: Path):
    wt = _branch(repo, "feat/net", push=False)
    _commit(wt, "n1.txt", "1\n", "n1")
    _commit(wt, "n2.txt", "2\n2\n", "n2")
    for i in range(3):
        _commit(repo, f"m{i}.txt", "m\n", f"main {i}")
    _git(repo, "push", "-q", "origin", "main")
    d = _only(repo)
    assert d.behind == 3
    assert d.net == "2 files, +3 -0"
    assert "behind 3" in d.line()


def test_a_kept_worktree_far_behind_is_told_to_rebase_before_building(repo: Path, monkeypatch):
    monkeypatch.setattr(wd, "BEHIND_LIMIT", 2)
    wt = _branch(repo, "feat/old")
    _commit(wt, "o.txt", "o\n", "o")
    _git(wt, "push", "-q", "origin", "feat/old")
    for i in range(3):
        _commit(repo, f"m{i}.txt", "m\n", f"main {i}")
    _git(repo, "push", "-q", "origin", "main")
    d = _only(repo, pr_state=lambda b: "OPEN")
    assert d.action == wd.KEEP
    assert any("behind" in n and "rebase" in n for n in d.notes)


# --- W16: work that says it is waiting on a person ------------------------------


def test_w16_work_that_says_it_waits_on_a_decision_is_noted_with_its_age(repo: Path):
    wt = _branch(repo, "docs/proposal", push=False)
    (wt / "p.md").write_text("a proposal\n")
    _git(wt, "add", "p.md")
    _git(wt, "commit", "-q", "-m", "docs: command names", "-m", "For the owner's review.")
    d = _only(repo)
    assert d.action == wd.PRESERVE
    assert any("W16" in n and "decision" in n and "40 days" in n for n in d.notes)


# --- W12: instructions that name worktrees --------------------------------------


def test_w12_instructions_naming_a_dead_or_removable_worktree_are_reported(
    repo: Path, tmp_path: Path
):
    live = _branch(repo, "feat/live", push=False)
    _commit(live, "l.txt", "l\n", "live work")
    done = _branch(repo, "feat/done")  # == main: removable
    notes = tmp_path / "AGENTS.md"
    notes.write_text(
        "# Notes\n\n"
        f"Current worktrees: `{live.name}` (the live one), `{done.name}` (the chart work),\n"
        "`feat-gone` (the gallery). Read `README.md` first.\n"
    )
    ds = list(_all(repo).values())
    found = wd.stale_worktree_mentions([notes], ds)
    by_name = {m.name: m for m in found}
    assert set(by_name) == {done.name, "feat-gone"}
    assert by_name["feat-gone"].line == 4 and "no such worktree" in by_name["feat-gone"].why
    assert "removal" in by_name[done.name].why
    assert all(m.file == notes for m in found)


def test_w12_a_code_name_in_another_bullet_is_not_read_as_a_worktree(repo: Path, tmp_path: Path):
    live = _branch(repo, "feat/live", push=False)
    _commit(live, "l.txt", "l\n", "live work")
    notes = tmp_path / "AGENTS.md"
    notes.write_text(
        "- Worktree: `feat-old` on its own branch.\n"
        "- Scope: providers are packages (`feat-provider-one`, `feat-provider-two`).\n"
    )
    found = wd.stale_worktree_mentions([notes], list(_all(repo).values()))
    assert [m.name for m in found] == ["feat-old"]


# --- W8: a checkout something depends on says so --------------------------------


def test_w8_a_worktree_marked_to_keep_is_never_proposed_for_removal(repo: Path):
    target = repo.parent / "pinned"
    _git(repo, "worktree", "add", "-q", "--detach", str(target), "main")
    assert _only(repo).action == wd.REMOVE  # landed, detached, nothing running
    state = sorted(wd._state_dir_names())[0]
    (target / state).mkdir(exist_ok=True)
    (target / state / wd.KEEP_MARKER).write_text("an editor profile opens this checkout\n")
    d = _only(repo)
    assert d.action == wd.KEEP
    assert "W8" in d.rules and "editor profile" in d.reason


# --- the repository itself is never a worktree to judge -------------------------


def test_the_bare_repository_of_a_sibling_worktree_layout_is_never_assessed(tmp_path: Path):
    """``git worktree list`` names the bare repository first, with no HEAD. Judging it
    as a detached worktree would propose removing the repository every worktree uses."""
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare", "-b", "main")
    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(origin), "seed")
    _ident(seed)
    _git(seed, "checkout", "-q", "-b", "main")
    _commit(seed, "README.md", "seed\n", "init")
    _git(seed, "push", "-q", "-u", "origin", "main")
    bare = tmp_path / "proj"
    _git(tmp_path, "clone", "-q", "--bare", str(origin), "proj")
    _git(bare, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    _git(bare, "fetch", "-q", "origin")
    wt = tmp_path / "proj-wt-done"
    _git(bare, "worktree", "add", "-q", "-b", "feat/done", str(wt), "origin/main")
    out = wd.assess_repo(wt, now=time.time() + LATER, in_use=lambda p: False)
    assert [d.path.name for d in out] == ["proj-wt-done"]
