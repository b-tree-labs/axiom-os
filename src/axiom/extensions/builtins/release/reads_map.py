# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Which repository files each test reads: the map a pull request's test selection lacks (#2441).

Testmon follows the Python a test executes. A test that reads a manifest, a design page or a
settings file, or that scans a directory, does not depend on that file in testmon's map, so a
change to the file alone never selects it. Four escapes in two days (#2557, #2595, #2605,
#2610) were all that one shape: the pull request ran a narrowed set, main ran everything and
went red.

Three parts. The two plugins live in ``reads_plugin`` (they need pytest); this module is the
map's format and the join, standard library only, so the job that joins shard results runs it
without installing anything:

``Recorder``
    A plugin for a FULL run. ``sys.addaudithook`` sees every ``open`` and every directory read
    (``os.listdir``, ``os.scandir``, ``glob.glob``; ``Path.iterdir``, ``rglob`` and ``os.walk``
    arrive as ``os.scandir``). Each event is credited to the test whose protocol is running.
    Reads made while a test module is collected (a parametrize over a directory) and while a
    module- or class-scoped fixture is set up are credited to the test FILE, which stands for
    every test in it. Only paths under the repository root count; ``.git``, virtualenvs,
    ``site-packages``, ``__pycache__``, ``.pytest_cache``, ``.testmondata*``, writes, and the
    reads the import system and traceback formatting make are not reads of a test. Each process
    (each xdist worker) writes one partial file at the end of its session.
``Include``
    A plugin for a pull request's run. It takes the tests the map names and takes them out of
    testmon's deselection, so they are collected and run on top of testmon's choice.
``merge``
    Joins the partial files into the one map, keeps only paths git tracks (a pull request can
    change nothing else), and stamps the schema, the commit and the Python version.

Both plugins are registered by ``order_plugin`` from the environment
(``AXIOM_TEST_READS_OUT``, ``AXIOM_TEST_READS_INCLUDE``), so the run stays one bare pytest and a
pytest that a test launches stays inert. Neither may change a verdict: every failure in here is
a warning and a missing map.

Known gaps, each in the safe direction for a full run and named for the selection: reads in a
subprocess a test starts are not seen (the audit hook is per process); a session-scoped
fixture's reads are credited to the test that first requested it; and a file read once and kept
for the process (a registry built on first use and cached) is credited only to the test that
triggered the read in each process, not to the later tests that use the cached result. Testmon
has the same gap for a module's import-time lines. Replaying #2605 against a recorded map shows
it: the tests that loaded the manifests are named, the secret-field test that used the cached
registry later is not.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

SCHEMA = 1
KIND = "axiom-test-reads"
#: The map's name beside ``.testmondata``. ``.testmondata*`` is ignored by git and by the recorder.
MAP_NAME = ".testmondata.reads.json"
PARTIAL_PREFIX = "reads-"
REINCLUDE_LINE = "testmon reads:"

def python_version() -> str:
    return ".".join(str(part) for part in sys.version_info[:3])


def tracked_paths(root: Path) -> set[str] | None:
    """Every path git tracks, or None when git cannot say (then nothing is filtered)."""
    try:
        result = subprocess.run(
            ["git", "ls-files", "-z"], cwd=root, capture_output=True, check=False
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    return {entry for entry in result.stdout.decode().split("\0") if entry}


def _dirs_of(files: set[str]) -> set[str]:
    dirs = {"."}
    for path in files:
        parent = PurePosixPath(path).parent
        while str(parent) != ".":
            if str(parent) in dirs:
                break
            dirs.add(str(parent))
            parent = parent.parent
    return dirs


def commit_time(root: Path, sha: str) -> int | None:
    try:
        result = subprocess.run(
            ["git", "show", "-s", "--format=%ct", sha],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    text = result.stdout.strip()
    return int(text) if result.returncode == 0 and text.isdigit() else None


def merge(
    partials: Iterable[Path],
    sha: str,
    committed: int | None,
    tracked: set[str] | None,
) -> dict:
    """One map from the partial files. A partial that cannot be read is a ValueError."""
    tests: dict[str, tuple[set[str], set[str]]] = {}
    pythons: set[str] = set()
    count = 0
    for path in partials:
        try:
            body = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"{path}: {error}") from error
        if body.get("schema") != SCHEMA:
            raise ValueError(f"{path}: schema {body.get('schema')!r}, wanted {SCHEMA}")
        count += 1
        pythons.add(str(body.get("python", "")))
        for owner, reads in (body.get("owners") or {}).items():
            entry = tests.setdefault(owner, (set(), set()))
            entry[0].update(reads.get("files") or ())
            entry[1].update(reads.get("dirs") or ())
    tracked_dirs = _dirs_of(tracked) if tracked is not None else None
    out: dict[str, dict[str, list[str]]] = {}
    for owner in sorted(tests):
        files, dirs = tests[owner]
        if tracked is not None:
            files = files & tracked
            dirs = dirs & tracked_dirs
        if files or dirs:
            out[owner] = {"files": sorted(files), "dirs": sorted(dirs)}
    return {
        "schema": SCHEMA,
        "kind": KIND,
        "sha": sha,
        "commit_time": committed,
        "python": sorted(pythons)[0] if len(pythons) == 1 else ",".join(sorted(pythons)),
        "recorded_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "partials": count,
        "tests": out,
    }


def _partials(paths: Iterable[str]) -> list[Path]:
    found: list[Path] = []
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            found += sorted(path.rglob(f"{PARTIAL_PREFIX}*.json"))
        elif path.is_file():
            found.append(path)
    return found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="join per-process test-read files into one map")
    sub = parser.add_subparsers(dest="command", required=True)
    join = sub.add_parser("merge", help="join partial files (or directories of them)")
    join.add_argument("--out", required=True)
    join.add_argument("--sha", default="")
    join.add_argument("--root", default=".")
    join.add_argument("partials", nargs="+")
    args = parser.parse_args(argv)
    root = Path(args.root)
    sha = args.sha or (
        subprocess.run(["git", "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True)
        .stdout.strip()
    )
    partials = _partials(args.partials)
    if not partials:
        print("reads map: no partial files found; no map written", file=sys.stderr)
        return 1
    try:
        body = merge(partials, sha, commit_time(root, sha) if sha else None, tracked_paths(root))
    except ValueError as error:
        print(f"reads map: not written: {error}", file=sys.stderr)
        return 1
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(body, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    print(
        f"reads map: {len(body['tests'])} tests or test files with reads, from "
        f"{body['partials']} partial files, at {sha[:8]} (Python {body['python']})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
