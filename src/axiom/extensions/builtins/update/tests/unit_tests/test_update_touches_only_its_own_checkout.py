# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""`axi update` updates the package it runs from, whatever folder it is run in.

It took the project of the current folder. Run inside another repository, it installed that
repository and its 31 dependencies into Axiom's environment, said "Dependencies already
current", and left Axiom where it was (2026-12-28).
"""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.update import cli


def _checkout(path):
    (path / ".git").mkdir(parents=True)
    (path / "pyproject.toml").write_text('[project]\nname = "x"\n')
    return path


@pytest.fixture
def elsewhere(tmp_path, monkeypatch):
    """Standing in another repository, which the working-folder lookup would pick."""
    other = _checkout(tmp_path / "another-project")
    monkeypatch.chdir(other)
    monkeypatch.setattr("axiom.REPO_ROOT", other)
    return other


def _installed(monkeypatch, url: str | None, editable: bool = True):
    record = json.dumps({"url": url, "dir_info": {"editable": editable}}) if url else None
    monkeypatch.setattr(cli, "distribution", lambda name: SimpleNamespace(read_text=lambda f: record))


def test_an_editable_install_updates_its_own_checkout(tmp_path, elsewhere, monkeypatch):
    own = _checkout(tmp_path / "own checkout")
    _installed(monkeypatch, own.as_uri())
    updater = cli.Updater()
    assert updater.repo_root == own
    assert updater.from_source


@pytest.mark.parametrize("url", [None, "https://example.org/axiom.whl"])
def test_a_released_install_never_installs_the_folder_it_is_run_in(elsewhere, monkeypatch, url):
    _installed(monkeypatch, url, editable=False)
    ran = []

    def run(cmd, **kwargs):
        ran.append((cmd, kwargs.get("cwd")))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(cli.subprocess, "run", run)
    updater = cli.Updater()
    assert not updater.from_source
    updater._update_deps()
    assert ran
    assert not [cmd for cmd, cwd in ran if "-e" in cmd or cwd == elsewhere]


def test_a_check_names_nothing_from_the_folder_it_is_run_in(elsewhere, monkeypatch):
    _installed(monkeypatch, None)
    updater = cli.Updater(dry_run=True)
    for step in ("_check_git_status", "_check_package_version", "_check_migrations", "_check_agents"):
        monkeypatch.setattr(updater, step, lambda: None)
    monkeypatch.setattr(updater, "_check_deps", lambda: pytest.fail("read another project's packages"))
    updater.check_updates()


def test_a_checkout_that_is_gone_is_not_used(tmp_path, elsewhere, monkeypatch):
    _installed(monkeypatch, (tmp_path / "deleted").as_uri())
    assert not cli.Updater().from_source


def test_a_released_install_never_pulls_the_repository_around_it(tmp_path, monkeypatch):
    around = _checkout(tmp_path / "app")
    inside = around / ".venv" / "site-packages"
    inside.mkdir(parents=True)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: pytest.fail(f"ran {a[0]}"))
    updater = cli.Updater(repo_root=inside)
    updater._git_pull()
    updater._check_git_status()
    assert [r.message for r in updater.results] == ["Not a git repository, skipping pull"]
