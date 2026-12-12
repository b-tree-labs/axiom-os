# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""KEEL sweeps a whole workspace for piling worktrees, on a schedule, and tells a person.

The rules themselves are tested in ``test_worktree_disposition.py``. These tests cover
what a sweep adds: it finds every repo under a workspace root, never acts, says nothing
when nothing needs a person, and says it once per distinct state.
"""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path

import pytest

from axiom.extensions.builtins.hygiene import worktree_disposition as wd
from axiom.extensions.builtins.hygiene._git_isolation import assert_test_tmp_path, git_isolated_env
from axiom.extensions.builtins.hygiene.skills import worktree_pile
from axiom.infra.skills import SkillContext, SkillRegistry


def _git(cwd: Path, *args: str) -> str:
    assert_test_tmp_path(cwd)
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=git_isolated_env()
    ).stdout


def _repo(root: Path, name: str) -> Path:
    origin = root.parent / "origins" / f"{name}.git"  # outside the swept root
    origin.mkdir(parents=True)
    _git(origin, "init", "-q", "--bare", "-b", "main")
    r = root / name
    _git(root, "clone", "-q", str(origin), name)
    _git(r, "config", "user.email", "t@example.com")
    _git(r, "config", "user.name", "T")
    _git(r, "checkout", "-q", "-b", "main")
    (r / "README.md").write_text("seed\n")
    _git(r, "add", "README.md")
    _git(r, "commit", "-q", "-m", "init")
    _git(r, "push", "-q", "-u", "origin", "main")
    return r


def _unpushed_worktree(repo: Path, branch: str) -> Path:
    wt = repo.parent / branch.replace("/", "-")
    _git(repo, "worktree", "add", "-q", "-b", branch, str(wt))
    _git(wt, "config", "user.email", "t@example.com")
    _git(wt, "config", "user.name", "T")
    (wt / f"{branch.replace('/', '_')}.txt").write_text("work\n")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-q", "-m", "work")
    return wt


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def _ctx(tmp_path: Path) -> SkillContext:
    return SkillContext(
        registry=SkillRegistry(), state_dir=tmp_path / "state", logger=logging.getLogger("t")
    )


def _run(workspace: Path, tmp_path: Path, sent: list, **extra):
    params = {
        "root": str(workspace),
        "judge": False,
        "recipients": "@ben.booth",
        "_sender": lambda *a, **k: sent.append((a, k)) or {"ok": True},
        "_pr_state": lambda branch: None,
        "_now": time.time() + 40 * 86400.0,
        **extra,
    }
    return worktree_pile.run(params, _ctx(tmp_path))


def test_the_sweep_finds_every_repo_under_the_root_and_counts_by_action(workspace, tmp_path):
    a, b = _repo(workspace, "alpha"), _repo(workspace, "beta")
    _unpushed_worktree(a, "feat/one")
    _unpushed_worktree(b, "feat/two")
    sent: list = []
    res = _run(workspace, tmp_path, sent)
    assert res.ok
    assert res.value["counts"][wd.PRESERVE] == 2
    assert sorted(r["repo"] for r in res.value["repos"]) == ["alpha", "beta"]


def test_a_person_is_told_once_per_state_and_nothing_is_changed(workspace, tmp_path):
    a = _repo(workspace, "alpha")
    wt = _unpushed_worktree(a, "feat/one")
    before = _git(wt, "rev-parse", "HEAD")
    sent: list = []
    first = _run(workspace, tmp_path, sent)
    assert len(sent) == 1
    assert (
        "preserve" in first.actions_taken[0].lower()
        or "unpreserved" in first.actions_taken[0].lower()
    )
    # the same state again: already told, so quiet
    _run(workspace, tmp_path, sent, _already_sent=set(first.value["alert_keys"]))
    assert len(sent) == 1
    assert wt.exists() and _git(wt, "rev-parse", "HEAD") == before  # it only reports


def test_a_clean_workspace_says_nothing(workspace, tmp_path):
    _repo(workspace, "alpha")
    sent: list = []
    res = _run(workspace, tmp_path, sent)
    assert res.ok and sent == []
    assert res.value["counts"] == {}


def test_only_what_needs_a_person_is_alerted(workspace, tmp_path):
    a = _repo(workspace, "alpha")
    wt = a.parent / "feat-landed"
    _git(a, "worktree", "add", "-q", "-b", "feat/landed", str(wt))  # == main: removable
    sent: list = []
    res = _run(workspace, tmp_path, sent)
    assert res.value["counts"][wd.REMOVE] == 1
    assert sent == []  # removable is reported in the value, not paged to a person


def test_no_recipients_means_report_only(workspace, tmp_path):
    a = _repo(workspace, "alpha")
    _unpushed_worktree(a, "feat/one")
    sent: list = []
    res = _run(workspace, tmp_path, sent, recipients="")
    assert res.ok and sent == []
    assert res.value["counts"][wd.PRESERVE] == 1


def test_the_sweep_is_scheduled_daily_and_hosted_so_a_node_actually_runs_it():
    import tomllib

    manifest = Path(wd.__file__).parent / "axiom-extension.toml"
    data = tomllib.loads(manifest.read_text())
    sched = [s for s in data["extension"]["schedule"] if s["action"] == "hygiene.worktree_pile"]
    assert len(sched) == 1
    assert sched[0]["cadence"]["kind"] == "cron" and sched[0].get("hosted") is True
    skills = [p for p in data["extension"]["provides"] if p.get("name") == "worktree_pile"]
    assert skills and skills[0]["entry"].endswith("skills.worktree_pile:run")
