# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The map of files each test reads, recorded for real by a pytest run (#2441, point 1).

Every test here runs a real pytest in a throwaway git repository with the plugin loaded the way
CI loads it (``PYTEST_ADDOPTS``), then reads what it wrote. Each positive check has a negative
control beside it: a read that must NOT be credited.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from axiom.extensions.builtins.release.reads_map import KIND, SCHEMA, merge, tracked_paths

SRC = Path(__file__).resolve().parents[5]
PLUGIN = "axiom.extensions.builtins.release.order_plugin"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()


def _project(root: Path) -> Path:
    root.mkdir(parents=True)
    (root / "docs" / "design").mkdir(parents=True)
    (root / "docs" / "design" / "page.md").write_text("# a page\n")
    (root / "docs" / "other.md").write_text("unread\n")
    (root / "data").mkdir()
    (root / "data" / "one.toml").write_text("x = 1\n")
    (root / "data" / "two.toml").write_text("x = 2\n")
    (root / "pkg").mkdir()
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "lazy.py").write_text("VALUE = 1\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_reads.py").write_text(
        textwrap.dedent(
            """
            from pathlib import Path

            ROOT = Path(__file__).resolve().parents[1]

            def test_reads_a_page():
                assert (ROOT / "docs" / "design" / "page.md").read_text()

            def test_scans_a_directory():
                assert sorted(p.name for p in (ROOT / "data").glob("*.toml"))

            def test_writes_only(tmp_path):
                (ROOT / "out.txt").write_text("written")
                (tmp_path / "t.txt").write_text("outside the repository")

            def test_imports_lazily():
                import pkg.lazy
                assert pkg.lazy.VALUE == 1

            def test_reads_nothing():
                assert 1 + 1 == 2
            """
        )
    )
    (root / "tests" / "test_collects.py").write_text(
        textwrap.dedent(
            """
            from pathlib import Path
            import pytest

            NAMES = sorted(p.name for p in (Path(__file__).resolve().parents[1] / "data").iterdir())

            @pytest.mark.parametrize("name", NAMES)
            def test_each(name):
                assert name.endswith(".toml")
            """
        )
    )
    _git(root, "init", "-q")
    _git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "add", "-A")
    _git(root, "-c", "user.email=t@example.invalid", "-c", "user.name=t", "commit", "-qm", "seed")
    return root


def _pytest(root: Path, *args: str, cache: bool = False, **env_extra: str) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": f"{SRC}{os.pathsep}{root}",
        "HOME": str(root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_ADDOPTS": f"-p {PLUGIN}",
        **env_extra,
    }
    return subprocess.run(
        # testmon needs the cache provider (its option table reads --lf).
        [sys.executable, "-m", "pytest", "-q", *([] if cache else ["-p", "no:cacheprovider"]), "-o", "addopts=", *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _merged(root: Path, out: Path) -> dict:
    partials = sorted(out.glob("reads-*.json"))
    assert partials, "the run wrote no partial file"
    return merge(partials, _git(root, "rev-parse", "HEAD"), 0, tracked_paths(root))


@pytest.fixture(scope="module")
def recorded(tmp_path_factory) -> tuple[Path, dict]:
    root = _project(tmp_path_factory.mktemp("reads") / "repo")
    out = root.parent / "partials"
    run = _pytest(root, "tests", AXIOM_TEST_READS_OUT=str(out))
    assert run.returncode == 0, run.stdout + run.stderr
    return root, _merged(root, out)


def test_a_file_a_test_opens_is_credited_to_that_test_only(recorded):
    _root, body = recorded
    tests = body["tests"]
    assert tests["tests/test_reads.py::test_reads_a_page"]["files"] == ["docs/design/page.md"]
    # Negative control: a test that read nothing has no entry, and nobody read docs/other.md.
    assert "tests/test_reads.py::test_reads_nothing" not in tests
    assert not any("docs/other.md" in reads["files"] for reads in tests.values())


def test_a_directory_a_test_scans_is_credited_as_a_directory(recorded):
    _root, body = recorded
    reads = body["tests"]["tests/test_reads.py::test_scans_a_directory"]
    assert reads["dirs"] == ["data"]
    assert reads["files"] == []


def test_reads_while_a_module_is_collected_are_credited_to_the_test_file(recorded):
    """A parametrize over a directory runs at collection, before any test: the file stands
    for every test in it."""
    _root, body = recorded
    assert body["tests"]["tests/test_collects.py"]["dirs"] == ["data"]
    assert not any(key.startswith("tests/test_collects.py::") for key in body["tests"])


def test_writes_imports_and_paths_outside_the_repository_are_not_reads(recorded):
    _root, body = recorded
    tests = body["tests"]
    assert "tests/test_reads.py::test_writes_only" not in tests
    assert "tests/test_reads.py::test_imports_lazily" not in tests
    every = {p for reads in tests.values() for p in reads["files"] + reads["dirs"]}
    assert not any(p.startswith((".git", "pkg")) or "__pycache__" in p for p in every), every


def test_the_map_is_versioned_and_names_its_commit_and_python(recorded):
    root, body = recorded
    assert (body["schema"], body["kind"]) == (SCHEMA, KIND)
    assert body["sha"] == _git(root, "rev-parse", "HEAD")
    assert body["python"] == ".".join(map(str, sys.version_info[:3]))
    assert body["commit_time"] == 0 and body["partials"] == 1


def test_nothing_is_recorded_unless_asked(tmp_path):
    root = _project(tmp_path / "repo")
    run = _pytest(root, "tests")
    assert run.returncode == 0, run.stdout + run.stderr
    assert not list(tmp_path.rglob("reads-*.json"))


def test_each_xdist_worker_writes_its_own_partial_and_the_join_equals_a_serial_run(tmp_path):
    pytest.importorskip("xdist")
    root = _project(tmp_path / "repo")
    serial, parallel = tmp_path / "serial", tmp_path / "parallel"
    assert _pytest(root, "tests", "-n", "0", AXIOM_TEST_READS_OUT=str(serial)).returncode == 0
    run = _pytest(root, "tests", "-n", "2", AXIOM_TEST_READS_OUT=str(parallel))
    assert run.returncode == 0, run.stdout + run.stderr
    partials = sorted(parallel.glob("reads-*.json"))
    assert len(partials) == 2, partials  # one per worker, none from the controller
    assert {p.name.split("-")[1] for p in partials} == {"gw0", "gw1"}
    assert _merged(root, parallel)["tests"] == _merged(root, serial)["tests"]


def test_a_pytest_launched_inside_the_run_records_nothing_of_its_own(tmp_path):
    """The nested-session rule order_plugin already keeps: a nested pytest is inert."""
    root = _project(tmp_path / "repo")
    out = tmp_path / "out"
    env = {"AXIOM_TEST_READS_OUT": str(out), "AXIOM_PYTEST_OUTER_SESSION": "1"}
    assert _pytest(root, "tests", **env).returncode == 0
    assert not list(out.glob("reads-*.json"))


def test_merge_refuses_a_partial_of_another_schema(tmp_path):
    bad = tmp_path / "reads-x.json"
    bad.write_text(json.dumps({"schema": 99, "owners": {}}))
    with pytest.raises(ValueError, match="schema 99"):
        merge([bad], "", None, None)


def test_merge_keeps_only_tracked_paths(tmp_path):
    part = tmp_path / "reads-a.json"
    part.write_text(
        json.dumps(
            {
                "schema": SCHEMA,
                "owners": {
                    "t.py::a": {"files": ["kept.md", "runtime/scratch.json"], "dirs": ["docs", "runtime"]},
                    "t.py::b": {"files": ["runtime/x"], "dirs": []},
                },
            }
        )
    )
    body = merge([part], "abc", 1, {"kept.md", "docs/a.md"})
    assert body["tests"] == {"t.py::a": {"files": ["kept.md"], "dirs": ["docs"]}}


# --- the pull-request half: testmon must not deselect what the map names ------------------------


def test_include_takes_named_tests_out_of_testmons_deselection(tmp_path):
    pytest.importorskip("testmon")
    root = _project(tmp_path / "repo")
    assert _pytest(root, "tests", "--testmon-noselect", cache=True).returncode == 0  # writes the map
    (root / "docs" / "design" / "page.md").write_text("# changed, and testmon cannot see it\n")
    plain = _pytest(root, "tests", "--testmon", "--collect-only", cache=True)
    assert "test_reads_a_page" not in plain.stdout, plain.stdout  # the escape, reproduced
    names = tmp_path / "include.txt"
    names.write_text("tests/test_reads.py::test_reads_a_page\ntests/test_collects.py\n")
    run = _pytest(
        root, "tests", "--testmon", "--collect-only", cache=True, AXIOM_TEST_READS_INCLUDE=str(names)
    )
    assert "test_reads_a_page" in run.stdout, run.stdout
    assert "test_each[one.toml]" in run.stdout and "test_each[two.toml]" in run.stdout
    assert "testmon reads: re-included 3 tests (2 named by the reads map)" in run.stdout
    # Negative control: a test the map did not name stays deselected.
    assert "test_reads_nothing" not in run.stdout


def test_include_without_testmon_says_it_was_not_applied(tmp_path):
    root = _project(tmp_path / "repo")
    names = tmp_path / "include.txt"
    names.write_text("tests/test_reads.py::test_reads_a_page\n")
    run = _pytest(root, "tests", "--collect-only", "-p", "no:testmon", AXIOM_TEST_READS_INCLUDE=str(names))
    assert run.returncode == 0, run.stdout + run.stderr
    assert "testmon reads: not applied: testmon is not selecting in this run" in run.stdout
