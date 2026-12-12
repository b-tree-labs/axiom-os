# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""One setting for how eagerly KEEL clears finished work: cautious, balanced or tidy.

People differ: some want finished worktrees and branches gone the same day, some
want them kept for weeks. ``hygiene.tidiness`` moves the obvious knobs together.
What it never moves: only work proven landed is removed, everything is archived
first, nothing is forced, and branches an open pull request uses are never touched.
"""

from __future__ import annotations

import subprocess
import time
from pathlib import Path

import pytest

from axiom.extensions.builtins.hygiene import tidiness as td
from axiom.extensions.builtins.hygiene import worktree_disposition as wd
from axiom.extensions.builtins.hygiene._git_isolation import (
    assert_test_tmp_path,
    git_isolated_env,
)


def test_three_levels_ordered_from_keeping_most_to_keeping_least():
    assert td.LEVELS == ("cautious", "balanced", "tidy")
    c, b, t = (td.preset(level) for level in td.LEVELS)
    assert c.reap_min_age_hours > b.reap_min_age_hours > t.reap_min_age_hours
    assert c.archive_retention_days > b.archive_retention_days > t.archive_retention_days
    assert c.idle_days > b.idle_days > t.idle_days
    assert c.reap_batch < b.reap_batch < t.reap_batch
    assert not c.prune_remote_branches and b.prune_remote_branches and t.prune_remote_branches
    assert not c.remove_judgment_calls and b.remove_judgment_calls


def test_balanced_is_the_default_and_matches_todays_behaviour():
    b = td.current(get=lambda key, default=None: default)
    assert b.level == "balanced"
    assert (b.reap_min_age_hours, b.reap_batch, b.archive_retention_days, b.idle_days) == (
        24.0,
        5,
        30.0,
        wd.IDLE_DAYS,
    )


def test_an_unknown_level_falls_back_to_balanced_and_says_so():
    t = td.current(get=lambda key, default=None: "neat-freak")
    assert t.level == "balanced" and "neat-freak" in t.note


def test_the_setting_is_declared_with_its_default():
    from axiom.extensions.builtins.settings import store

    assert store._DEFAULTS[td.SETTING] == "balanced"


def test_the_reaper_takes_its_defaults_from_the_level_and_a_config_file_still_wins(
    tmp_path, monkeypatch
):
    from axiom.extensions.builtins.node import reap

    monkeypatch.setattr(td, "current", lambda **kw: td.preset("cautious"))
    cfg = reap.load_config(tmp_path)
    assert (cfg.min_age_hours, cfg.batch, cfg.retention_days) == (168.0, 3, 90.0)
    (tmp_path / reap.CONFIG_FILE).write_text('{"batch": 9}')
    assert reap.load_config(tmp_path).batch == 9


def _git(cwd: Path, *args: str) -> str:
    assert_test_tmp_path(cwd)
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
        env=git_isolated_env(),
    ).stdout  # fmt: skip


@pytest.fixture
def closed_worktree(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    origin.mkdir()
    _git(origin, "init", "-q", "--bare", "-b", "main")
    repo = tmp_path / "repo"
    _git(tmp_path, "clone", "-q", str(origin), "repo")
    for k, v in (("user.email", "t@example.com"), ("user.name", "T")):
        _git(repo, "config", k, v)
    _git(repo, "checkout", "-q", "-b", "main")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "init")
    _git(repo, "push", "-q", "-u", "origin", "main")
    wt = tmp_path / "fix-dup"
    _git(repo, "worktree", "add", "-q", "-b", "fix/dup", str(wt))
    (wt / "d.txt").write_text("d\n")
    _git(wt, "add", "d.txt")
    _git(wt, "-c", "user.email=t@example.com", "-c", "user.name=T", "commit", "-q", "-m", "d")
    _git(wt, "push", "-q", "-u", "origin", "fix/dup")
    return repo


def _closed(repo, level):
    (d,) = wd.assess_repo(
        repo, now=time.time() + 40 * 86400, in_use=lambda p: False,
        pr_state=lambda b: "CLOSED", pr_closed_reason=lambda b: "duplicate of #12",
        tidiness=td.preset(level),
    )  # fmt: skip
    return d


def test_cautious_asks_a_person_about_a_pull_request_closed_with_a_reason(closed_worktree):
    assert _closed(closed_worktree, "balanced").action == wd.REMOVE
    d = _closed(closed_worktree, "cautious")
    assert d.action == wd.REVIEW and "W18" in d.rules and "cautious" in d.reason


def test_cautious_keeps_remote_branches_and_says_how_to_change_it(tmp_path):
    from axiom.extensions.builtins.hygiene import branch_prune as bp

    res = bp.prune(
        tmp_path, state_dir=tmp_path / "s", remote=True, dry_run=True,
        prs=bp.PullRequests(), tidiness=td.preset("cautious"),
    )  # fmt: skip
    assert not res.proceed and "cautious" in res.reason and td.SETTING in res.reason


def test_no_level_removes_unlanded_work():
    for level in td.LEVELS:
        p = td.preset(level)
        assert p.only_landed_work and p.archive_first
