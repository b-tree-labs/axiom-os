# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The pull-request selection takes the tests whose recorded reads a change touches (#2441, point 2).

Testmon chooses from executed Python. ``scripts/testmon_blast_radius.py --reads-select`` adds
every test that read a changed file or scanned a directory a file was added to, changed in or
removed from, and the run's ``testmon reads:`` line says how many that added. A map that is
absent, unreadable, of another schema or stale adds nothing: the decision is today's.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
from pathlib import Path

_SCRIPT = Path(__file__).parent.parent / "scripts" / "testmon_blast_radius.py"
_spec = importlib.util.spec_from_file_location("testmon_blast_radius_reads", _SCRIPT)
assert _spec and _spec.loader
blast = importlib.util.module_from_spec(_spec)
sys.modules["testmon_blast_radius_reads"] = blast
_spec.loader.exec_module(blast)

_TIP = "76bd82a28e7477f797a4816e454c85eed94ad30e"
_KEY = f"testmon-sha-Linux-3.13-{_TIP}"
_NARROW = "=========== 731/24984 tests collected (24253 deselected) in 9.80s ===========\n"
_DAY = 86400
_NOW = 1_800_000_000

_MAP = {
    "schema": 1,
    "kind": "axiom-test-reads",
    "sha": _TIP,
    "commit_time": _NOW - 2 * _DAY,
    "python": "3.13.5",
    "tests": {
        "tests/test_manifests.py::test_every_manifest": {
            "files": ["src/ext/a/manifest.toml", "src/ext/b/manifest.toml"],
            "dirs": ["src/ext", "src/ext/a", "src/ext/b"],
        },
        "tests/test_pages.py::test_pages_render": {
            "files": ["docs/design/page.md"],
            "dirs": ["docs/design"],
        },
        "tests/test_listing.py": {"files": [], "dirs": ["data"]},
        "tests/test_other.py::test_unrelated": {"files": ["README.md"], "dirs": []},
    },
}


def _write(tmp_path: Path, body: dict | str) -> Path:
    path = tmp_path / ".testmondata.reads.json"
    path.write_text(body if isinstance(body, str) else json.dumps(body))
    return path


# --- loading: every way the map can be untrustworthy names nothing ---------------------------------


def test_a_fresh_map_loads(tmp_path):
    body, status = blast.load_reads(_write(tmp_path, _MAP), _NOW)
    assert body is not None and status == _TIP[:8]


def test_absent_unreadable_other_schema_and_stale_maps_are_not_used(tmp_path):
    assert blast.load_reads(tmp_path / "nope.json", _NOW) == (None, "absent")
    assert blast.load_reads(_write(tmp_path, "{not json"), _NOW) == (None, "unreadable")
    assert blast.load_reads(_write(tmp_path, {**_MAP, "schema": 2}), _NOW) == (
        None,
        "schema 2, wanted 1",
    )
    stale = {**_MAP, "commit_time": _NOW - 15 * _DAY}
    body, status = blast.load_reads(_write(tmp_path, stale), _NOW)
    assert body is None and status.startswith("stale, recorded 15 days before the base commit")
    # The limit is configurable, and a map inside it is used (negative control).
    assert blast.load_reads(_write(tmp_path, stale), _NOW, max_age_days=30)[0] is not None
    assert blast.load_reads(_write(tmp_path, _MAP), None) == (None, "age unknown")


# --- selection ------------------------------------------------------------------------------------


def _select(*changed: str) -> list[str]:
    return blast.reads_selection(_MAP, list(changed))


def test_a_changed_read_file_names_the_test_that_read_it():
    assert _select("M\tsrc/ext/a/manifest.toml") == ["tests/test_manifests.py::test_every_manifest"]
    assert _select("M\tsrc/ext/a/code.py") == ["tests/test_manifests.py::test_every_manifest"]
    # Negative control: a file nobody read, in a directory nobody scanned.
    assert _select("M\tsrc/other/thing.py") == []


def test_a_file_added_to_a_scanned_directory_names_the_scanning_test():
    assert _select("A\tdata/three.toml") == ["tests/test_listing.py"]
    assert _select("D\tdata/one.toml") == ["tests/test_listing.py"]
    assert _select("A\tdocs/design/new-page.md") == ["tests/test_pages.py::test_pages_render"]
    # Negative control: the same kind of change one directory over.
    assert _select("A\tdocs/other/new-page.md") == []


def test_a_new_directory_names_the_test_that_scanned_its_parent():
    """``src/ext/c/`` did not exist, so no test scanned it; ``src/ext`` gains an entry."""
    assert _select("A\tsrc/ext/c/manifest.toml") == ["tests/test_manifests.py::test_every_manifest"]
    # Modified (not added) under an unscanned directory does not walk up: the listing is the same.
    assert _select("M\tsrc/ext/c/deep/file.txt") == []


def test_a_bare_path_reads_as_modified():
    assert _select("docs/design/page.md") == ["tests/test_pages.py::test_pages_render"]


# --- the CLI step CI runs before testmon's collect -------------------------------------------------


def _reads_select(tmp_path, capsys, changed: list[str], body=_MAP, base_time=_NOW) -> tuple[list[str], list[str]]:
    reads = tmp_path / "map.json"
    if body is not None:
        reads.write_text(json.dumps(body))
    diff = tmp_path / "changed.txt"
    diff.write_text("\n".join(changed) + "\n")
    out = tmp_path / "include.txt"
    argv = ["--reads-select", "--reads-map", str(reads), "--changed-files", str(diff)]
    argv += ["--reads-out", str(out), "--base-time", str(base_time)]
    assert blast.main(argv) == 0
    return capsys.readouterr().out.splitlines(), out.read_text().splitlines()


def test_reads_select_writes_the_named_tests_and_a_note(tmp_path, capsys):
    lines, named = _reads_select(tmp_path, capsys, ["M\tdocs/design/page.md"])
    assert named == ["tests/test_pages.py::test_pages_render"]
    assert f"reads_note=1 named at {_TIP[:8]}" in lines and "reads_named=1" in lines


def test_reads_select_with_no_map_names_nothing_and_says_absent(tmp_path, capsys):
    lines, named = _reads_select(tmp_path, capsys, ["M\tdocs/design/page.md"], body=None)
    assert named == [] and "reads_note=absent" in lines


# --- the decision line ------------------------------------------------------------------------------


def _decide_lines(tmp_path, monkeypatch, capsys, collect: str, note: str | None) -> list[str]:
    diff = tmp_path / "changed.txt"
    diff.write_text("M\tsrc/axiom/a.py\n")
    monkeypatch.setattr(sys, "stdin", io.StringIO(collect))
    argv = ["--decide", "--map-key", _KEY, "--changed-files", str(diff)]
    argv += ["--database", str(tmp_path / "absent")]
    if note is not None:
        argv += ["--reads-note", note]
    assert blast.main(argv) == 0
    return capsys.readouterr().out.splitlines()


def test_the_decision_line_names_how_many_tests_the_map_added(tmp_path, monkeypatch, capsys):
    collect = "testmon reads: re-included 3 tests (4 named by the reads map)\n" + _NARROW
    lines = _decide_lines(tmp_path, monkeypatch, capsys, collect, f"4 named at {_TIP[:8]}")
    assert lines[0].endswith(f"; reads map: +3 tests (4 named at {_TIP[:8]})"), lines[0]


def test_the_added_tests_count_toward_the_cap(tmp_path, monkeypatch, capsys):
    """The collect summary counts the re-included tests, so the existing cap sees them: a
    selection pushed past a third of the suite by the map falls back to the full run."""
    broad = "testmon reads: re-included 9000 tests (9000 named by the reads map)\n"
    broad += "========= 9731/24984 tests collected (15253 deselected) in 9.80s ==========\n"
    lines = _decide_lines(tmp_path, monkeypatch, capsys, broad, f"9000 named at {_TIP[:8]}")
    assert "mode=full" in lines and "past the cap" in lines[0]
    assert "reads map: +9000 tests" in lines[0]


def test_an_include_that_did_not_apply_says_so(tmp_path, monkeypatch, capsys):
    collect = "testmon reads: not applied: testmon is not selecting in this run\n" + _NARROW
    lines = _decide_lines(tmp_path, monkeypatch, capsys, collect, "1 named at abcdef12")
    assert "reads map: not applied, testmon is not selecting in this run" in lines[0]


def test_without_a_map_the_decision_is_todays_byte_for_byte(tmp_path, monkeypatch, capsys):
    """Acceptance (c). The decision (mode, n, total, reason) is exactly today's; the line only
    gains its reads field. Today's line is computed by decide() alone, which this change does
    not touch."""
    today = blast.decide(_NARROW, _KEY, ["M\tsrc/axiom/a.py"], 1 / 3, tmp_path / "absent")
    for note in (None, "absent", "stale, recorded 20 days before the base commit (limit 14)"):
        lines = _decide_lines(tmp_path, monkeypatch, capsys, _NARROW, note)
        expected_field = note or "absent"
        assert lines[0] == f"testmon decision: {today.reason}; reads map: {expected_field}"
        assert lines[1:] == [f"mode={today.mode}", f"n={today.n}"]
