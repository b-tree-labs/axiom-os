# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A CI skip rule never skips a file or directory a test reads (#2441, point 4).

``scripts/check_skip_rules.py`` holds every skip pattern the repository has against the reads
map. These checks run it on small maps, with a negative control for each failure, and read the
real workflows so a new path filter is covered without a code change.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_skip_rules", ROOT / "scripts" / "check_skip_rules.py")
assert _spec and _spec.loader
check_skip_rules = importlib.util.module_from_spec(_spec)
sys.modules["check_skip_rules"] = check_skip_rules
_spec.loader.exec_module(check_skip_rules)


def _map(tests: dict) -> dict:
    return {"schema": 1, "kind": "axiom-test-reads", "sha": "a" * 40, "tests": tests}


def _docs_rule():
    return check_skip_rules.Rule(
        "t:docs/**", lambda p: check_skip_rules.glob_matches("docs/**", p), check_skip_rules._everyone
    )


def test_a_docs_pattern_fails_on_a_test_that_reads_a_doc():
    """Acceptance (d)."""
    reads = _map({"tests/test_x.py::test_reads": {"files": ["docs/x.md"], "dirs": []}})
    left, stale = check_skip_rules.check(reads, [_docs_rule()], [])
    assert [(f.rule, f.path, f.test) for f in left] == [("t:docs/**", "docs/x.md", "tests/test_x.py::test_reads")]
    assert stale == []
    line = check_skip_rules.report(left, stale)[0]
    assert "t:docs/**" in line and "docs/x.md" in line and "tests/test_x.py::test_reads" in line


def test_a_docs_pattern_passes_when_no_test_reads_a_doc():
    """Acceptance (d), negative control."""
    reads = _map({"tests/test_x.py::test_reads": {"files": ["src/a.toml"], "dirs": ["src"]}})
    assert check_skip_rules.check(reads, [_docs_rule()], []) == ([], [])


def test_a_scanned_directory_under_a_skip_pattern_fails():
    reads = _map({"tests/test_x.py::test_scan": {"files": [], "dirs": ["docs/design"]}})
    left, _ = check_skip_rules.check(reads, [_docs_rule()], [])
    assert [(f.path, f.kind) for f in left] == [("docs/design", "dir")]
    # A file-shaped pattern (any .md anywhere) does not cover a directory of code.
    md = check_skip_rules.Rule("t:md", lambda p: p.endswith(".md"), check_skip_rules._everyone)
    scan_src = _map({"tests/test_x.py::test_scan": {"files": [], "dirs": ["src"]}})
    assert check_skip_rules.check(scan_src, [md], []) == ([], [])


def test_an_allow_list_entry_excuses_with_a_reason_and_must_keep_matching(tmp_path):
    reads = _map({"tests/test_x.py::test_reads": {"files": ["docs/x.md"], "dirs": []}})
    allow = tmp_path / "allow.json"
    allow.write_text(json.dumps({"allow": [{"rule": "t:docs/**", "path": "docs/*.md", "reason": "measured, harmless"}]}))
    entries = check_skip_rules.load_allow(allow)
    assert check_skip_rules.check(reads, [_docs_rule()], entries) == ([], [])
    # The list can only shrink: an entry that excuses nothing fails.
    clean = _map({"tests/test_x.py::test_reads": {"files": ["src/a.py"], "dirs": []}})
    left, stale = check_skip_rules.check(clean, [_docs_rule()], entries)
    assert left == [] and [e.path for e in stale] == ["docs/*.md"]
    assert "excuses nothing" in check_skip_rules.report(left, stale)[0]
    # An entry without a reason is refused.
    allow.write_text(json.dumps({"allow": [{"rule": "t:docs/**", "path": "docs/*.md"}]}))
    with pytest.raises(ValueError, match="reason"):
        check_skip_rules.load_allow(allow)


def test_a_workflow_path_filter_is_held_against_the_tests_that_workflow_runs():
    workflow = {
        "on": {"pull_request": {"paths": ["src/thing/**"]}},
        "jobs": {"j": {"steps": [{"run": "pytest -q -p no:cacheprovider src/thing/tests"}]}},
    }
    rules = check_skip_rules.workflow_path_rules("w.yml", workflow)
    assert [r.rule for r in rules] == ["w.yml:paths"]
    reads = _map(
        {
            "src/thing/tests/test_a.py::test_one": {"files": ["fixtures/shared.json"], "dirs": []},
            "tests/test_elsewhere.py::test_two": {"files": ["fixtures/shared.json"], "dirs": []},
            "src/thing/tests/test_a.py::test_ok": {"files": ["src/thing/data.json"], "dirs": []},
        }
    )
    left, _ = check_skip_rules.check(reads, rules, [])
    # Only the test the workflow runs, and only the read outside its paths.
    assert [(f.test, f.path) for f in left] == [("src/thing/tests/test_a.py::test_one", "fixtures/shared.json")]
    # Negative control: a workflow that runs no pytest has no rule to check.
    no_tests = {"on": {"pull_request": {"paths": ["x/**"]}}, "jobs": {"j": {"steps": [{"run": "npm ci"}]}}}
    assert check_skip_rules.workflow_path_rules("n.yml", no_tests) == []


def test_the_real_repository_rules_include_every_skip_source():
    ids = {rule.rule for rule in check_skip_rules.repo_rules(ROOT)}
    assert "ci.yml:changes:docs-only" in ids
    assert {"ci-scope.json:docs:docs/**", "ci-scope.json:docs:**/*.md"} <= ids
    assert "pre-push:docs-only" in ids
    assert "forwarder-proofs.yml:paths" in ids


def test_the_ci_docs_only_rule_is_the_regex_the_changes_job_runs():
    import yaml

    workflow = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())
    [rule] = check_skip_rules.ci_docs_only_rules(workflow)
    assert rule.skips("docs/design/x.md") and rule.skips("src/a/README.md")
    assert not rule.skips("src/a/thing.py")


def test_the_cli_runs_locally_against_a_map_file(tmp_path, capsys):
    reads = tmp_path / "map.json"
    reads.write_text(json.dumps(_map({"tests/test_x.py::test_r": {"files": ["docs/x.md"], "dirs": []}})))
    empty = tmp_path / "allow.json"
    empty.write_text('{"allow": []}')
    assert check_skip_rules.main(["--map", str(reads), "--root", str(ROOT), "--allow", str(empty)]) == 1
    out = capsys.readouterr().out
    assert "skip rule ci.yml:changes:docs-only skips a change to docs/x.md, which tests/test_x.py::test_r reads" in out
    reads.write_text(json.dumps(_map({"tests/test_x.py::test_r": {"files": ["src/a.py"], "dirs": []}})))
    assert check_skip_rules.main(["--map", str(reads), "--root", str(ROOT), "--allow", str(empty)]) == 0
    assert check_skip_rules.main(["--map", str(tmp_path / "absent.json"), "--root", str(ROOT)]) == 2
