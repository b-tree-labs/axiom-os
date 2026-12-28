# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``-f`` is git's force flag and ``gh``'s raw-field flag; no guard may confuse them.

The lander's guard refused ``gh api graphql -f query=...`` and the lander merged nothing for two
days (see test_lander_ready_means_it_lands.py). The release lock had the same bug: setting the
lock variable (``gh api ... -f name=v``) was refused. ``auto_revert._git`` runs git only, where
``-f`` really is force, so it is right to refuse it there.
"""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest

from axiom.extensions.builtins.release import auto_revert, release_lock

RELEASE = Path(auto_revert.__file__).parent


def test_the_release_lock_can_set_its_variable_through_gh(monkeypatch):
    calls: list[list[str]] = []

    def fake(args, **_kw):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, stdout="{}", stderr="")

    monkeypatch.setattr(subprocess, "run", fake)
    forge = release_lock.GhLockForge("owner/repo")
    forge.set_variable("owner/repo", "AXIOM_RELEASE_LOCK", "1")
    assert calls and calls[0][:3] == ["gh", "api", "-X"]
    assert "-f" in calls[0]


@pytest.mark.parametrize("flag", ["--force", "--force-with-lease", "--admin", "+main"])
def test_the_release_lock_still_refuses_real_force_flags(flag):
    with pytest.raises(release_lock.ForgeWriteFailed):
        release_lock._refuse_force(["api", flag])


def test_auto_revert_refuses_git_force_flags(tmp_path):
    git = auto_revert.GitRevert(tmp_path)
    for args in (
        ["push", "-f", "origin", "x"],
        ["push", "--force", "origin", "x"],
        ["push", "origin", "+x"],
    ):
        with pytest.raises(auto_revert.RevertFailed):
            git._git(*args)


def _force_guards(tree: ast.AST, source: str):
    """Functions that raise and compare something with the literal ``"-f"``."""
    for fn in ast.walk(tree):
        if not isinstance(fn, ast.FunctionDef):
            continue
        has_raise = any(isinstance(n, ast.Raise) for n in ast.walk(fn))
        has_flag = any(
            isinstance(n, ast.Constant)
            and n.value == "-f"
            and isinstance(parent, (ast.Compare, ast.Set, ast.Tuple))
            for parent in ast.walk(fn)
            for n in ast.iter_child_nodes(parent)
        )
        if has_raise and has_flag:
            yield fn.name, ast.get_source_segment(source, fn) or ""


def test_no_force_guard_in_the_release_package_matches_a_bare_dash_f():
    """A guard that tests for ``-f`` must say which command it guards: it names ``gh`` (and lets
    the field flag through) or it names ``git`` (where ``-f`` is force)."""
    bad = []
    for path in sorted(RELEASE.rglob("*.py")):
        source = path.read_text()
        for name, body in _force_guards(ast.parse(source), source):
            if '"gh"' not in body and '"git"' not in body:
                bad.append(f"{path.relative_to(RELEASE)}:{name}")
    assert not bad, "a force guard matches -f without checking the command: " + ", ".join(bad)
