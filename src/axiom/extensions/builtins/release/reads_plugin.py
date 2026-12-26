# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The two pytest plugins behind the reads map (``reads_map``): record a full run, widen a narrow one.

``order_plugin`` registers them from the environment. See ``reads_map`` for what they do and why.
"""

from __future__ import annotations

import json
import os
import sys
import warnings
from collections.abc import Iterable
from pathlib import Path

import pytest

from axiom.extensions.builtins.release.reads_map import (
    KIND,
    PARTIAL_PREFIX,
    REINCLUDE_LINE,
    SCHEMA,
    python_version,
)

_SKIP_PARTS = frozenset(
    {".git", ".venv", "venv", "site-packages", "__pycache__", ".pytest_cache", ".mypy_cache",
     ".ruff_cache", "node_modules", ".tox"}
)
_EVENTS = {"open": 0, "os.listdir": 1, "os.scandir": 1, "glob.glob": 2}
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC
_QUIET_CALLERS = ("linecache.py", "tokenize.py")
_QUIET_PACKAGES = ("/_pytest/", "/coverage/", "/testmon/", "/pluggy/", "/xdist/")


class _State:
    """The one audit hook's target. A hook cannot be removed, so it reads this and nothing else."""

    owner: str | None = None
    roots: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = ()
    reads: dict[str, tuple[set[str], set[str]]] = {}


_installed = False


def _magic_free(pattern: str) -> str:
    """The directory part of a glob before its first wildcard."""
    head = []
    for part in pattern.split(os.sep):
        if any(ch in part for ch in "*?["):
            break
        head.append(part)
    return os.sep.join(head) or os.curdir


def _hook(event: str, args: tuple) -> None:
    kind = _EVENTS.get(event)
    if kind is None:
        return
    owner = _State.owner
    if owner is None:
        return
    try:
        raw = args[0]
        if raw is None:
            raw = os.curdir
        elif isinstance(raw, int):
            return
        path = os.fsdecode(raw)
        if kind == 0:
            mode, flags = args[1], args[2]
            if isinstance(mode, str):
                if "w" in mode or "a" in mode or "x" in mode:
                    return
            elif isinstance(flags, int) and flags & _WRITE_FLAGS:
                return
        elif kind == 2:
            path = _magic_free(path)
        full = os.path.abspath(path)
        if full in _State.roots:
            full += os.sep
        for prefix in _State.prefixes:
            if full.startswith(prefix):
                rel = full[len(prefix) :]
                break
        else:
            return
        caller = sys._getframe(1).f_code.co_filename
        if caller.startswith("<frozen importlib") or caller.endswith(_QUIET_CALLERS):
            return
        if any(package in caller for package in _QUIET_PACKAGES):
            return
        parts = rel.split(os.sep)
        if _SKIP_PARTS.intersection(parts) or parts[0].startswith(".testmondata"):
            return
        entry = _State.reads.get(owner)
        if entry is None:
            entry = _State.reads[owner] = (set(), set())
        entry[0 if kind == 0 else 1].add("/".join(parts) if rel else ".")
    except Exception:  # an audit hook that raises aborts the operation it watches
        return


def _file_of(nodeid: str) -> str:
    return nodeid.split("::", 1)[0]


class Recorder:
    """Credit each repository read to the running test. Registered only where tests run."""

    def __init__(self, root: Path, out_dir: Path, label: str) -> None:
        self.root = root
        self.out_dir = out_dir
        self.label = label
        roots = {str(root), str(root.resolve())}
        _State.roots = tuple(roots)
        prefixes = {r + os.sep for r in roots}
        _State.prefixes = tuple(sorted(prefixes, key=len, reverse=True))
        _State.reads = {}
        _State.owner = None
        global _installed
        if not _installed:
            sys.addaudithook(_hook)
            _installed = True

    @staticmethod
    def _as(owner: str | None):
        previous = _State.owner
        _State.owner = owner
        return previous

    @pytest.hookimpl(hookwrapper=True)
    def pytest_make_collect_report(self, collector: pytest.Collector):
        if not isinstance(collector, pytest.File):
            yield
            return
        previous = self._as(collector.nodeid)
        try:
            yield
        finally:
            _State.owner = previous

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem):
        previous = self._as(item.nodeid)
        try:
            yield
        finally:
            _State.owner = previous

    @pytest.hookimpl(hookwrapper=True)
    def pytest_fixture_setup(self, fixturedef, request):
        if fixturedef.scope not in ("module", "class") or _State.owner is None:
            yield
            return
        previous = self._as(_file_of(request.node.nodeid))
        try:
            yield
        finally:
            _State.owner = previous

    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        owners = {
            owner: {"files": sorted(files), "dirs": sorted(dirs)}
            for owner, (files, dirs) in _State.reads.items()
        }
        _State.owner = None
        body = {
            "schema": SCHEMA,
            "kind": KIND + "-partial",
            "python": python_version(),
            "owners": owners,
        }
        try:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            target = self.out_dir / f"{PARTIAL_PREFIX}{self.label}-{os.getpid()}.json"
            temporary = target.with_name(target.name + ".tmp")
            temporary.write_text(json.dumps(body, separators=(",", ":")), encoding="utf-8")
            os.replace(temporary, target)
        except OSError as error:  # never let bookkeeping change the verdict
            warnings.warn(f"test reads not written: {error}", stacklevel=1)


class Include:
    """Take the named tests out of testmon's deselection, before collection starts.

    A key with ``::`` is one test; a key without is a test file, every test in it. Prints one
    ``testmon reads:`` line, which ``scripts/testmon_blast_radius.py --decide`` reads: how many
    tests this added on top of testmon's own choice.
    """

    def __init__(self, keys: Iterable[str]) -> None:
        self.keys = {key.strip() for key in keys if key.strip()}

    @pytest.hookimpl(tryfirst=True)
    def pytest_collection(self, session: pytest.Session) -> None:
        config = session.config
        select = config.pluginmanager.get_plugin("TestmonSelect")
        try:
            if select is None:
                raise LookupError("testmon is not selecting in this run")
            tests = set(select.deselected_tests)
            files = set(select.deselected_files)
            whole = {key for key in self.keys if "::" not in key}
            back = {
                name
                for name in tests
                if name in self.keys or _file_of(name) in whole
            }
            reopen = {_file_of(name) for name in back} | (whole & files)
            select.deselected_tests = [name for name in select.deselected_tests if name not in back]
            select.deselected_files = [path for path in select.deselected_files if path not in reopen]
            line = f"{REINCLUDE_LINE} re-included {len(back)} tests ({len(self.keys)} named by the reads map)"
        except Exception as error:  # an include bug must cost the extra tests, nothing else
            line = f"{REINCLUDE_LINE} not applied: {error}"
        reporter = config.pluginmanager.get_plugin("terminalreporter")
        if reporter is not None and not hasattr(config, "workerinput"):
            reporter.write_line(line)


def read_keys(path: str) -> list[str]:
    try:
        return [line for line in Path(path).read_text().splitlines() if line.strip()]
    except OSError:
        return []


