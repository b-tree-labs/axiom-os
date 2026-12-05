# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The escapes, replayed against a reads map recorded for real (#2441, point 5).

``tests/reads_map_fixtures/bounded-set-map.json`` was recorded by running a bounded set with the
recorder on (``AXIOM_TEST_READS_OUT``, ``-n 0``): the two scan tests #2595 missed, the settings
test #2610 missed, ``test_chat_expose.py`` (#2605), and ten unrelated tests from
``tests/test_testmon_blast_radius.py``. ``pr-<n>-changes.txt`` is each pull request's real diff
(``git diff --name-status --no-renames <merge>^1 <merge>``). Re-record the map with the command
in the release extension's spec ("The reads map") when the scanned files move.

(b) and (d) record their own small map in a throwaway repository, because they need a test that
reads a design page, and this repository's own design-page tests are not in the bounded set.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "reads_map_fixtures"
PLUGIN = "axiom.extensions.builtins.release.order_plugin"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


blast = _load("testmon_blast_radius_replay", ROOT / "scripts" / "testmon_blast_radius.py")
skip_rules = _load("check_skip_rules_replay", ROOT / "scripts" / "check_skip_rules.py")

RECORDED = json.loads((FIXTURES / "bounded-set-map.json").read_text())
SCAN_2595 = (
    "tests/infra/test_chain_level_claims_ratchet.py::test_an_extension_with_no_debt_claims_level_b",
    "src/axiom/extensions/builtins/chat/tests/test_mvp_02_a5_chat_tools_are_mcp_tools.py"
    "::test_mvp_02_a5_every_capability_chat_offers_is_an_mcp_tool",
)
SETTINGS_2610 = (
    "tests/routing_acceptance/test_p0.py::test_p0_5_a1_every_setting_that_is_read_or_shown_has_a_default"
)
UNRELATED = "tests/test_testmon_blast_radius.py::"


def _changes(number: int) -> list[str]:
    return (FIXTURES / f"pr-{number}-changes.txt").read_text().splitlines()


def test_the_recorded_map_is_a_real_recording_of_the_bounded_set():
    assert RECORDED["schema"] == 1 and len(RECORDED["sha"]) == 40
    tests = RECORDED["tests"]
    assert set(SCAN_2595) <= set(tests) and SETTINGS_2610 in tests
    # The ten unrelated tests read no repository file, so they have no entry at all.
    assert not any(key.startswith(UNRELATED) for key in tests)


def test_a_the_2595_diff_selects_both_scan_tests_it_missed():
    """Acceptance (a). #2595 changed a manifest and added skills; testmon chose 237 tests by
    imports and neither scan test was among them."""
    selected = blast.reads_selection(RECORDED, _changes(2595))
    assert set(SCAN_2595) <= set(selected), selected
    # Negative controls: nothing unrelated is selected, and the diff's docs-only part alone
    # (a spec page no recorded test reads) selects neither scan test.
    assert not any(key.startswith(UNRELATED) for key in selected)
    assert blast.reads_selection(RECORDED, ["M\tdocs/specs/spec-axiom-schedule.md"]) == []


def test_the_2610_diff_selects_the_settings_scan_it_missed():
    selected = blast.reads_selection(RECORDED, _changes(2610))
    assert SETTINGS_2610 in selected
    assert SETTINGS_2610 not in blast.reads_selection(RECORDED, ["M\tdocs/specs/spec-model-routing.md"])


def test_the_2605_diff_names_the_tests_that_loaded_the_manifests_it_changed():
    """#2605 changed one extension's manifest. The map names the tests that read the manifests in
    this recording. It does not name the secret-field test that failed on main: that test used
    the extension registry an earlier test in the same process had already loaded and cached, so
    the read was credited to the earlier test (the cache gap in ``reads_map``'s docstring)."""
    selected = blast.reads_selection(RECORDED, _changes(2605))
    assert SCAN_2595[1] in selected
    assert not any(key.startswith(UNRELATED) for key in selected)


# --- (b) and (d): a design-page test, recorded for real -------------------------------------------


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture(scope="module")
def design_map(tmp_path_factory) -> dict:
    root = tmp_path_factory.mktemp("design") / "repo"
    (root / "docs" / "design").mkdir(parents=True)
    (root / "docs" / "design" / "shell.md").write_text("# shell\nMUST: one header\n")
    (root / "docs" / "notes").mkdir()
    (root / "docs" / "notes" / "log.md").write_text("unread\n")
    (root / "data").mkdir()
    (root / "data" / "a.json").write_text("{}\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_design.py").write_text(
        textwrap.dedent(
            """
            from pathlib import Path
            DESIGN = Path(__file__).resolve().parents[1] / "docs" / "design"

            def test_every_design_page_names_its_rules():
                pages = sorted(DESIGN.glob("*.md"))
                assert pages and all("MUST" in p.read_text() for p in pages)
            """
        )
    )
    (root / "tests" / "test_data.py").write_text(
        textwrap.dedent(
            """
            from pathlib import Path
            def test_reads_data_only():
                assert (Path(__file__).resolve().parents[1] / "data" / "a.json").read_text()
            """
        )
    )
    _git(root, "init", "-q")
    who = ["-c", "user.email=t@example.invalid", "-c", "user.name=t"]
    _git(root, *who, "add", "-A")
    _git(root, *who, "commit", "-qm", "seed")
    out = root.parent / "partials"
    env = {
        "PATH": os.environ["PATH"],
        "PYTHONPATH": str(ROOT / "src"),
        "HOME": str(root),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTEST_ADDOPTS": f"-p {PLUGIN}",
        "AXIOM_TEST_READS_OUT": str(out),
    }
    run = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", "tests"],
        cwd=root, env=env, capture_output=True, text=True, check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    target = root.parent / "map.json"
    merged = subprocess.run(
        [sys.executable, "-m", "axiom.extensions.builtins.release.reads_map", "merge",
         "--out", str(target), "--root", str(root), str(out)],
        env=env, capture_output=True, text=True, check=False,
    )
    assert merged.returncode == 0, merged.stdout + merged.stderr
    return json.loads(target.read_text())


DESIGN_TEST = "tests/test_design.py::test_every_design_page_names_its_rules"
DATA_TEST = "tests/test_data.py::test_reads_data_only"


def test_b_adding_a_design_page_selects_the_test_that_reads_the_design_pages(design_map):
    """Acceptance (b): a docs-only change (a new page under docs/design/) selects the test."""
    assert blast.reads_selection(design_map, ["A\tdocs/design/new-page.md"]) == [DESIGN_TEST]
    assert blast.reads_selection(design_map, ["M\tdocs/design/shell.md"]) == [DESIGN_TEST]
    # Negative controls: a doc no test reads, and the data test is never pulled in by docs.
    assert blast.reads_selection(design_map, ["A\tdocs/notes/other.md", "M\tdocs/notes/log.md"]) == []
    assert blast.reads_selection(design_map, ["M\tdata/a.json"]) == [DATA_TEST]


def _decide(tmp_path, monkeypatch, capsys, changed: list[str], reads: Path | None) -> list[str]:
    diff = tmp_path / "changed.txt"
    diff.write_text("\n".join(changed) + "\n")
    include = tmp_path / "include.txt"
    argv = ["--reads-select", "--reads-map", str(reads or tmp_path / "absent.json")]
    argv += ["--changed-files", str(diff), "--reads-out", str(include)]
    argv += ["--base-time", str(RECORDED["commit_time"])]
    assert blast.main(argv) == 0
    note = [line for line in capsys.readouterr().out.splitlines() if line.startswith("reads_note=")]
    collect = "========= 237/37335 tests collected (37098 deselected) in 9.80s =========\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(collect))
    key = f"testmon-sha-Linux-3.13-{RECORDED['sha']}"
    argv = ["--decide", "--map-key", key, "--changed-files", str(diff)]
    argv += ["--database", str(tmp_path / "absent.db"), "--reads-note", note[0].split("=", 1)[1]]
    assert blast.main(argv) == 0
    return capsys.readouterr().out.splitlines() + [f"include={include.read_text()!r}"]


def test_c_removing_the_map_gives_todays_decision_byte_for_byte(tmp_path, monkeypatch, capsys):
    """Acceptance (c), on the real #2595 diff: no map names nothing and the decision is the one
    decide() alone makes today; with the map the same diff names the scan tests."""
    changed = _changes(2595)
    today = blast.decide(
        "========= 237/37335 tests collected (37098 deselected) in 9.80s =========\n",
        f"testmon-sha-Linux-3.13-{RECORDED['sha']}",
        changed,
        1 / 3,
        tmp_path / "absent.db",
    )
    without = _decide(tmp_path, monkeypatch, capsys, changed, None)
    assert without[0] == f"testmon decision: {today.reason}; reads map: absent"
    assert without[1:] == [f"mode={today.mode}", f"n={today.n}", "include=''"]
    # Negative control: with the recorded map the same diff does name tests.
    reads = tmp_path / "map.json"
    reads.write_text(json.dumps(RECORDED))
    with_map = _decide(tmp_path, monkeypatch, capsys, changed, reads)
    assert all(test in with_map[-1] for test in SCAN_2595)
    assert with_map[0].startswith(f"testmon decision: {today.reason}; reads map: ")
    assert "named at" in with_map[0]


def _docs_rule():
    return skip_rules.Rule("replay:docs/**", lambda p: skip_rules.glob_matches("docs/**", p), skip_rules._everyone)


def test_d_a_docs_skip_pattern_fails_on_the_recorded_design_test(design_map):
    """Acceptance (d): ``docs/**`` skips a change the design test reads, named precisely."""
    left, stale = skip_rules.check(design_map, [_docs_rule()], [])
    assert {(f.path, f.kind, f.test) for f in left} == {
        ("docs/design/shell.md", "file", DESIGN_TEST),
        ("docs/design", "dir", DESIGN_TEST),
    }
    assert stale == []


def test_d_negative_control_passes_when_no_recorded_test_reads_docs(design_map):
    only_data = {**design_map, "tests": {DATA_TEST: design_map["tests"][DATA_TEST]}}
    assert skip_rules.check(only_data, [_docs_rule()], []) == ([], [])
