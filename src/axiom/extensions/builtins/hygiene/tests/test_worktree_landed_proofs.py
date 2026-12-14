# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""More ways KEEL can prove a worktree's work has landed, and more of what is not work.

Each test is a case a person had to decide by hand because rules W1 to W9 read it as work
to preserve or as a worktree to keep. Real git repositories in a temp directory, as in
``test_worktree_disposition.py``: the rules are about what git can prove.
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
BODY = "".join(f"line {i}\n" for i in range(1, 61))


def _git(cwd: Path, *args: str, ok: bool = True) -> str:
    assert_test_tmp_path(cwd)
    return subprocess.run(
        ["git", *args], cwd=cwd, check=ok, capture_output=True, text=True, env=git_isolated_env()
    ).stdout


def _write(cwd: Path, name: str, text: str) -> None:
    (cwd / name).parent.mkdir(parents=True, exist_ok=True)
    (cwd / name).write_text(text)


def _commit(cwd: Path, name: str, text: str, msg: str) -> None:
    _write(cwd, name, text)
    _git(cwd, "add", name)
    _git(cwd, "commit", "-q", "-m", msg)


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


def _branch(repo: Path, name: str, *, push: bool = True) -> Path:
    target = repo.parent / name.replace("/", "-")
    _git(repo, "worktree", "add", "-q", "-b", name, str(target))
    _ident(target)
    if push:
        _git(target, "push", "-q", "-u", "origin", name)
    return target


def _edit_line(text: str, n: int, new: str) -> str:
    lines = text.splitlines(keepends=True)
    lines[n - 1] = new + "\n"
    return "".join(lines)


def _only(repo: Path, **kw) -> wd.Disposition:
    kw.setdefault("in_use", lambda p: False)
    out = wd.assess_repo(repo, now=kw.pop("now", time.time() + LATER), **kw)
    assert len(out) == 1, out
    return out[0]


# --- W3: a merged pull request is proof when its head is this tip ---------------


def _drifted_merged_branch(repo: Path) -> tuple[Path, str]:
    """A branch whose change landed as a squash, after which main rewrote the same line."""
    wt = _branch(repo, "feat/drift")
    _commit(wt, "f.txt", _edit_line(BODY, 5, "five, first try"), "edit five")
    _commit(wt, "f.txt", _edit_line(BODY, 5, "five, from the branch"), "edit five again")
    _git(wt, "push", "-q", "origin", "feat/drift")
    tip = _git(wt, "rev-parse", "HEAD").strip()
    _commit(repo, "f.txt", _edit_line(BODY, 5, "five, from the branch"), "feat: five (#7)")
    _commit(repo, "f.txt", _edit_line(BODY, 5, "five, rewritten later"), "rework five")
    _git(repo, "push", "-q", "origin", "main")
    return wt, tip


def test_w3_a_merged_pull_request_whose_head_is_this_tip_is_landed(repo: Path):
    _, tip = _drifted_merged_branch(repo)
    # W1 and W2 cannot prove it: main no longer contains the branch's line.
    d = _only(repo, pr_state=lambda b: "MERGED", pr_head=lambda b: tip)
    assert d.action == wd.REMOVE
    assert "W3" in d.rules


def test_w3_a_merged_pull_request_with_a_different_head_is_still_review(repo: Path):
    _drifted_merged_branch(repo)
    d = _only(repo, pr_state=lambda b: "MERGED", pr_head=lambda b: "0" * 40)
    assert d.action == wd.REVIEW
    # and with no head known at all, nothing changes from before
    assert _only(repo, pr_state=lambda b: "MERGED").action == wd.REVIEW


# --- W2: uncommitted edits are judged hunk by hunk ------------------------------


def test_w2_an_uncommitted_edit_main_already_has_is_not_work_even_when_the_file_differs(
    repo: Path,
):
    wt = _branch(repo, "feat/hunk")
    _write(wt, "f.txt", _edit_line(BODY, 5, "five, fixed"))  # never committed
    # main lands the same edit, and separately changes a far-away line of the same file
    both = _edit_line(_edit_line(BODY, 5, "five, fixed"), 50, "fifty, unrelated")
    _commit(repo, "f.txt", both, "fix five; touch fifty")
    _git(repo, "push", "-q", "origin", "main")
    d = _only(repo)
    assert d.action == wd.REMOVE, d


def test_w2_an_uncommitted_edit_main_lacks_is_still_preserved(repo: Path):
    wt = _branch(repo, "feat/hunk2")
    _write(wt, "f.txt", _edit_line(BODY, 5, "five, only here"))
    _commit(repo, "f.txt", _edit_line(BODY, 50, "fifty, unrelated"), "touch fifty")
    _git(repo, "push", "-q", "origin", "main")
    d = _only(repo)
    assert d.action == wd.PRESERVE
    assert "W5" in d.rules


# --- W17: a merge of main that adds nothing of its own --------------------------


def test_w17_an_unpushed_merge_of_main_on_a_landed_branch_is_not_work(repo: Path):
    wt = _branch(repo, "feat/merged-main")
    _commit(wt, "g.txt", "g\n", "add g")
    _git(wt, "push", "-q", "origin", "feat/merged-main")
    _commit(repo, "g.txt", "g\n", "feat: g (#9)")  # the squash landing
    _commit(repo, "other.txt", "o\n", "unrelated")
    _git(repo, "push", "-q", "origin", "main")
    _git(wt, "fetch", "-q", "origin")
    _git(wt, "merge", "-q", "--no-edit", "origin/main")  # a local, unpushed merge commit
    assert int(_git(wt, "rev-list", "--count", "HEAD", "--not", "--remotes").strip()) >= 1
    assert _only(repo).action == wd.REMOVE


# --- W10: an operation in progress whose inputs are all landed ------------------


def _stopped_merge(repo: Path, tmp_path: Path) -> Path:
    """A detached worktree stopped mid-merge between two commits that are both on main."""
    side = _branch(repo, "side", push=False)
    _commit(side, "f.txt", _edit_line(BODY, 5, "five, side"), "side five")
    side_tip = _git(side, "rev-parse", "HEAD").strip()
    _git(repo, "worktree", "remove", "--force", str(side))
    _commit(repo, "f.txt", _edit_line(BODY, 5, "five, main"), "main five")
    main_tip = _git(repo, "rev-parse", "HEAD").strip()
    _git(repo, "merge", "-q", "--no-edit", "-X", "ours", side_tip)  # main absorbs the side
    _git(repo, "branch", "-q", "-D", "side")
    _git(repo, "push", "-q", "origin", "main")
    wt = tmp_path / "stopped"
    _git(repo, "worktree", "add", "-q", "--detach", str(wt), side_tip)
    _ident(wt)
    _git(wt, "merge", "--no-edit", main_tip, ok=False)  # conflicts on line five, stops
    assert (Path(_git(wt, "rev-parse", "--absolute-git-dir").strip()) / "MERGE_HEAD").exists()
    return wt


def test_w10_a_stopped_merge_of_two_landed_commits_with_nothing_resolved_is_removable(
    repo: Path, tmp_path: Path
):
    _stopped_merge(repo, tmp_path)
    d = _only(repo)
    assert d.action == wd.REMOVE, d
    assert "W10" in d.rules
    assert "abort" in d.reason


def test_w10_a_conflict_someone_resolved_is_preserved(repo: Path, tmp_path: Path):
    wt = _stopped_merge(repo, tmp_path)
    _write(wt, "f.txt", _edit_line(BODY, 5, "five, resolved by hand"))  # no markers left
    d = _only(repo)
    assert d.action == wd.PRESERVE
    assert "W10" in d.rules and "f.txt" in d.reason


def test_w10_a_hand_edit_beside_a_stopped_merge_is_preserved(repo: Path, tmp_path: Path):
    wt = _stopped_merge(repo, tmp_path)
    _write(wt, "README.md", "seed\nand a note\n")
    d = _only(repo)
    assert d.action == wd.PRESERVE
    assert "README.md" in d.reason


# --- W8: detached is assessed, not kept by default ------------------------------


def test_w8_a_detached_worktree_at_a_landed_commit_is_removable(repo: Path, tmp_path: Path):
    _git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "old-look"))
    d = _only(repo)
    assert d.action == wd.REMOVE


def test_w8_anchors_service_trees_and_trees_in_use_are_still_kept(repo: Path, tmp_path: Path):
    _git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "svc-anchor"))
    _git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "busy"))
    out = {
        d.path.name: d
        for d in wd.assess_repo(repo, now=time.time() + LATER, in_use=lambda p: p.name == "busy")
    }
    assert out["svc-anchor"].action == wd.KEEP
    assert out["busy"].action == wd.KEEP
    assert "running" in out["busy"].reason


def test_a_landed_branch_worktree_with_a_process_in_it_is_kept(repo: Path):
    _branch(repo, "feat/busy")
    d = _only(repo, in_use=lambda p: True)
    assert d.action == wd.KEEP
    assert "W8" in d.rules


# --- W4: more of what a tool writes ---------------------------------------------

OLD_JS, NEW_JS = "dist/assets/index-BrX1X704.js", "dist/assets/index-DLJP97fh.js"
INDEX = '<html><head>\n<title>t</title>\n<script src="/assets/{}"></script>\n</head></html>\n'


def _built(repo: Path) -> Path:
    _write(repo, OLD_JS, "old bundle\n")
    _write(repo, "dist/index.html", INDEX.format(Path(OLD_JS).name))
    _git(repo, "add", "dist")
    _git(repo, "commit", "-q", "-m", "commit the build")
    _git(repo, "push", "-q", "origin", "main")
    wt = _branch(repo, "feat/built")
    (wt / OLD_JS).unlink()
    _write(wt, NEW_JS, "new bundle\n")
    _write(wt, "dist/index.html", INDEX.format(Path(NEW_JS).name))
    return wt


def test_w4_a_rebuild_of_committed_build_output_is_not_work(repo: Path):
    _built(repo)
    assert _only(repo).action == wd.REMOVE


def test_w4_a_hand_edit_inside_a_build_directory_is_still_work(repo: Path):
    wt = _built(repo)
    _write(
        wt, "dist/index.html", INDEX.format(Path(NEW_JS).name).replace("<title>t", "<title>mine")
    )
    d = _only(repo)
    assert d.action == wd.PRESERVE


def test_w4_scratch_logs_at_the_root_and_test_selection_data_are_not_work(repo: Path):
    wt = _branch(repo, "feat/logs")
    for rel in ("push211.log", ".testmondata-journal", "scripts/hooks/post-rewrite"):
        _write(wt, rel, "x")
    assert _only(repo).action == wd.REMOVE
    # a log somebody keeps inside the source tree is not scratch
    _write(wt, "docs/run.log", "kept\n")
    assert _only(repo).action == wd.PRESERVE


# --- the default branch is fetched before anything is judged --------------------


def test_the_default_branch_is_fetched_first_so_a_landing_an_hour_ago_counts(
    repo: Path, tmp_path: Path
):
    wt = _branch(repo, "feat/fresh")
    _commit(wt, "h.txt", "h\n", "add h")
    _git(wt, "push", "-q", "origin", "feat/fresh")
    # somebody else lands it; this clone has not fetched
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", str(tmp_path / "origin.git"), "other")
    _ident(other)
    _commit(other, "h.txt", "h\n", "feat: h (#11)")
    _git(other, "push", "-q", "origin", "main")
    assert _only(repo, fetch=False).action != wd.REMOVE  # stale view: looks unique
    assert _only(repo).action == wd.REMOVE  # default: fetch, then judge
