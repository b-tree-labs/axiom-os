# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""KEEL can put back any worktree it reaped: the revert plan for a wrong removal.

Every removal leaves a record (path, repository, branch, head, archive), even
when there was nothing ignored to archive, so a removal is never a dead end.
``restore`` recreates the worktree on its branch (or detached at the recorded
head when it had no branch), unpacks the archived state, and says plainly what
it cannot bring back: regenerable caches such as a virtualenv.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from axiom.extensions.builtins.node import reap
from axiom.extensions.builtins.node.tests.test_keel_reaps_only_finished_worktrees import (
    LATER,
    add_wt,
    git,
    run,
    ws,  # noqa: F401 - fixture
)


def records(state: Path) -> list[dict]:
    path = state / reap.ARCHIVE_DIR / reap.REMOVALS
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_every_removal_leaves_a_record_even_with_nothing_archived(ws, tmp_path):  # noqa: F811
    add_wt(ws, "clean")
    out, state = run(ws, tmp_path)
    (rec,) = records(state)
    assert rec["worktree"] == out["removed"][0]["path"]
    assert rec["branch"] == "feat/clean" and len(rec["head"]) == 40
    assert Path(rec["repo"]).name == "repo" and rec["archive"] == ""
    assert out["removed"][0]["restore"].endswith(rec["worktree"])


def test_a_reaped_worktree_comes_back_with_its_branch_and_state(ws, tmp_path):  # noqa: F811
    wt = add_wt(ws, "stateful")
    (wt / ".env").write_text("SECRET=1\n")
    (wt / ".venv").mkdir()
    out, state = run(ws, tmp_path)
    assert not wt.exists()

    back = reap.restore(state, wt)
    assert back["restored"] is True and wt.exists()
    assert git(wt, "rev-parse", "--abbrev-ref", "HEAD").strip() == "feat/stateful"
    assert (wt / ".env").read_text() == "SECRET=1\n"
    assert back["unpacked"] == [".env"]
    assert any(".venv" in n or "virtualenv" in n for n in back["not_restored"])
    assert records(state)[-1]["restored_at"]


def test_a_detached_worktree_comes_back_at_its_head(ws, tmp_path):  # noqa: F811
    wt = ws / "detached"
    head = git(ws / "repo", "rev-parse", "HEAD").strip()
    git(ws / "repo", "worktree", "add", "-q", "--detach", str(wt), head)
    out, state = run(ws, tmp_path)
    assert [Path(r["path"]).name for r in out["removed"]] == ["detached"]
    back = reap.restore(state, wt)
    assert back["restored"] and git(wt, "rev-parse", "HEAD").strip() == head


def test_restore_never_overwrites_and_names_an_unknown_path(ws, tmp_path):  # noqa: F811
    wt = add_wt(ws, "done")
    _, state = run(ws, tmp_path)
    wt.mkdir()
    (wt / "mine.txt").write_text("keep\n")
    refused = reap.restore(state, wt)
    assert refused["restored"] is False and "exists" in refused["reason"]
    assert (wt / "mine.txt").read_text() == "keep\n"
    unknown = reap.restore(state, ws / "never-reaped")
    assert unknown["restored"] is False and "no removal record" in unknown["reason"]


def test_an_expired_archive_restores_the_checkout_and_says_what_is_lost(ws, tmp_path):  # noqa: F811
    wt = add_wt(ws, "stateful")
    (wt / ".env").write_text("SECRET=1\n")
    _, state = run(ws, tmp_path, retention_days=0.0)
    reap.expire_archives(state, time.time() + LATER + 1)
    back = reap.restore(state, wt)
    assert back["restored"] and wt.exists() and not (wt / ".env").exists()
    assert any("archive" in n and "expired" in n for n in back["not_restored"])


def test_the_skill_restores_by_path(ws, tmp_path, monkeypatch):  # noqa: F811
    from axiom.extensions.builtins.node.skills import restore_worktree

    wt = add_wt(ws, "done")
    _, state = run(ws, tmp_path)
    monkeypatch.setattr(restore_worktree, "_state_dir", lambda ctx: state)
    res = restore_worktree.run({"path": str(wt)})
    assert res.ok and wt.exists() and res.value["restored"]
    missing = restore_worktree.run({})
    assert not missing.ok


def test_the_cli_names_the_verb():
    from axiom.extensions.builtins.node.commands.cli import skill_for

    assert skill_for("restore") == "node.restore_worktree"


@pytest.fixture(autouse=True)
def _no_pr_lookup(monkeypatch):
    monkeypatch.setattr(reap.wtmod, "_pr_state_for_branch", lambda repo, branch: None)
