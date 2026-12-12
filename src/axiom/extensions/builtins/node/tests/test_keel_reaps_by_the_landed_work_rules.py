# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""KEEL's remover decides "finished" by the same rules its report uses, and looks again
before it acts. Real git repositories."""

from __future__ import annotations

import subprocess
import tarfile
import time
from pathlib import Path

import pytest

from axiom.extensions.builtins.hygiene import worktrees as wtmod
from axiom.extensions.builtins.node import reap

LATER = 10 * 86400


def git(cwd: Path, *args: str, ok: bool = True) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid",
         "-c", "commit.gpgsign=false", *args],
        cwd=cwd, check=ok, capture_output=True, text=True,
    ).stdout  # fmt: skip


@pytest.fixture
def ws(tmp_path, monkeypatch):
    monkeypatch.setattr(wtmod, "_pr_state_for_branch", lambda repo, branch: None)
    monkeypatch.setattr(reap.wd, "pr_head_lookup", lambda repo: lambda branch: None)
    root = tmp_path / "ws"
    repo = root / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q", "-b", "main")
    (repo / "a.txt").write_text("".join(f"line {i}\n" for i in range(30)))
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "init")
    return root


def add_wt(ws: Path, name: str) -> Path:
    wt = ws / name
    git(ws / "repo", "worktree", "add", "-q", "-b", f"feat/{name}", str(wt), "main")
    return wt


def commit(cwd: Path, name: str, text: str, msg: str) -> str:
    (cwd / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-q", "-m", msg)
    return git(cwd, "rev-parse", "HEAD").strip()


def run(ws, tmp_path, *, apply=True, **cfg):
    state = tmp_path / "state"
    out = reap.reap(
        ws, state, reap.ReapConfig(**cfg), apply=apply, cwds=[],
        venvs=[tmp_path / "no-venv"], now=time.time() + LATER,
    )  # fmt: skip
    return out, state


def reasons(out):
    return {Path(s["path"]).name: s["reason"] for s in out["skipped"]}


def names(rows):
    return [Path(r["path"]).name for r in rows]


def test_a_squash_merged_branch_is_finished_with_no_pull_request_lookup(ws, tmp_path):
    wt = add_wt(ws, "squashed")
    commit(wt, "b.txt", "one\n", "first try")
    commit(wt, "b.txt", "one\ntwo\n", "second try")
    commit(ws / "repo", "b.txt", "one\ntwo\n", "feat: b (#7)")  # the squash on main
    out, _ = run(ws, tmp_path)
    assert names(out["removed"]) == ["squashed"] and not wt.exists()
    assert "W" in out["removed"][0]["why"]  # the rule that proved it is recorded


def test_a_merged_pull_request_does_not_cover_a_commit_made_after_it(ws, tmp_path, monkeypatch):
    wt = add_wt(ws, "late")
    head = commit(wt, "b.txt", "b\n", "the merged part")
    commit(ws / "repo", "b.txt", "b\n", "feat: b (#8)")
    commit(wt, "c.txt", "c\n", "pushed two minutes too late")
    monkeypatch.setattr(wtmod, "_pr_state_for_branch", lambda repo, branch: "MERGED")
    monkeypatch.setattr(reap.wd, "pr_head_lookup", lambda repo: lambda branch: head)
    out, _ = run(ws, tmp_path)
    assert out["removed"] == [] and wt.exists()
    assert "late" in reasons(out)


def test_generated_files_do_not_block_and_a_scratch_log_can_come_back(ws, tmp_path):
    wt = add_wt(ws, "dirt")
    (wt / "run.log").write_text("what the last run printed\n")
    (wt / ".testmondata").write_text("selection data\n")
    out, state = run(ws, tmp_path)
    assert names(out["removed"]) == ["dirt"] and not wt.exists()
    with tarfile.open(out["removed"][0]["archive"]) as tf:
        assert tf.getnames() == ["run.log"]  # the cache is not worth keeping
    back = reap.restore(state, wt)
    assert back["restored"] and (wt / "run.log").read_text().startswith("what the last")


def test_a_worktree_that_changed_after_the_plan_is_left_alone(ws, tmp_path):
    wt = add_wt(ws, "moved")
    cfg = reap.ReapConfig()
    now = time.time() + LATER
    cands, _ = reap.plan(ws, cfg, cwds=[], venvs=[tmp_path / "no-venv"], now=now)
    assert names([{"path": c.path} for c in cands]) == ["moved"]
    commit(wt, "new.txt", "n\n", "a session came back and committed")
    r = reap.reap_one(cands[0], tmp_path / "state", cfg, now)
    assert not r["removed"] and wt.exists() and "changed since" in r["reason"]


def test_a_file_written_after_the_plan_is_left_alone(ws, tmp_path):
    wt = add_wt(ws, "written")
    cfg = reap.ReapConfig()
    now = time.time() + LATER
    cands, _ = reap.plan(ws, cfg, cwds=[], venvs=[tmp_path / "no-venv"], now=now)
    (wt / "notes.md").write_text("thought of something\n")
    r = reap.reap_one(cands[0], tmp_path / "state", cfg, now)
    assert not r["removed"] and (wt / "notes.md").exists() and "changed since" in r["reason"]


def test_a_merge_stopped_part_way_is_not_removed_and_says_what_to_do(ws, tmp_path):
    wt = add_wt(ws, "stopped")
    repo = ws / "repo"
    commit(wt, "a.txt", "theirs\n", "one side")
    commit(repo, "a.txt", "ours\n", "other side")
    git(repo, "merge", "-q", "-s", "ours", "--no-edit", "feat/stopped")  # both sides landed
    git(wt, "reset", "-q", "--hard", "main~1")
    git(wt, "merge", "feat/stopped@{1}", ok=False)  # conflicts and stops
    out, _ = run(ws, tmp_path)
    assert out["removed"] == [] and wt.exists()
    assert "merge" in reasons(out)["stopped"]


def test_the_default_branch_is_fetched_before_anything_is_judged(ws, tmp_path, monkeypatch):
    add_wt(ws, "done")
    seen = []
    monkeypatch.setattr(reap.wd, "fetch_default", lambda repo, **kw: seen.append(repo) or True)
    run(ws, tmp_path, apply=False)
    assert len(seen) == 1
