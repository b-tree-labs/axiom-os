# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Run a few named tests at a commit, in a scratch worktree (``main_restore.Prober``).

It runs in a job that holds no write token and no secret, because it executes the code that just
broke main. It only reads git objects the checkout already has, adds and removes its own worktree,
and never pushes. The interpreter that runs this module runs the tests.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

from axiom.extensions.builtins.release.main_restore import (
    ABSENT,
    FAIL,
    PASS,
    ProbeError,
    RevertConflict,
)

_OUTCOME = re.compile(
    r"^(PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\s+(\S+\.py(?:::.*?)?)(?:\s+-\s.*)?$"
)
_COLLECTED = re.compile(r"^(\S+\.py::.+)$")
_SHA = re.compile(r"^[0-9a-f]{7,40}$")
#: pytest's exit codes that mean "the tests ran": all passed, some failed, none collected.
_RAN = frozenset({0, 1, 5})
_SET = "RIVET_PROBE_SET_"


class GitProber:
    def __init__(
        self,
        root: Path,
        *,
        prepare: str = "",
        minutes: float = 25,
        env: dict | None = None,
        clock=time.monotonic,
    ) -> None:
        self.root = Path(root)
        self.prepare = prepare
        self.env = dict(os.environ if env is None else env)
        self.clock = clock
        self.deadline = clock() + minutes * 60
        #: tree sha -> outcomes, so a revert that gives a tree already run is not run again.
        self._trees: dict[str, dict[str, str]] = {}

    # -- the Prober seam

    def at(self, sha: str, tests: Sequence[str]) -> dict[str, str]:
        return self._probe(sha, (), tests)

    def reverted(
        self, head: str, commits: Sequence[tuple[str, int | None]], tests: Sequence[str]
    ) -> dict[str, str]:
        return self._probe(head, commits, tests)

    # -- the work

    def _left(self) -> float:
        left = self.deadline - self.clock()
        if left <= 1:
            raise ProbeError("the time cap for running tests was reached")
        return left

    def _run(
        self, args: Sequence[str], cwd: Path, env: dict | None = None
    ) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                list(args),
                cwd=cwd,
                env=env or self.env,
                capture_output=True,
                text=True,
                check=False,
                stdin=subprocess.DEVNULL,
                timeout=self._left(),
            )
        except subprocess.TimeoutExpired as exc:
            raise ProbeError(f"{args[0]} did not finish before the time cap") from exc
        except OSError as exc:
            raise ProbeError(f"{args[0]} could not run: {exc}") from exc

    def _git(self, *args: str, cwd: Path | None = None) -> str:
        done = self._run(["git", *args], cwd or self.root)
        if done.returncode != 0:
            said = (done.stderr or done.stdout or "").strip().splitlines()
            raise ProbeError(f"git {args[0]}: {said[-1] if said else done.returncode}")
        return done.stdout.strip()

    def _probe(
        self, sha: str, commits: Sequence[tuple[str, int | None]], tests: Sequence[str]
    ) -> dict[str, str]:
        for value in (sha, *(c for c, _ in commits)):
            if not _SHA.match(value):
                raise ProbeError(f"not a commit id: {value!r}")
        home = Path(tempfile.mkdtemp(prefix="rivet-probe-"))
        tree = home / "tree"
        try:
            self._git("worktree", "add", "-q", "--detach", str(tree), sha)
            for commit, mainline in commits:
                args = [
                    "revert",
                    "--no-commit",
                    *(["-m", str(mainline)] if mainline else []),
                    commit,
                ]
                try:
                    self._git(*args, cwd=tree)
                except ProbeError as exc:
                    raise RevertConflict(f"{commit[:10]} does not revert cleanly ({exc})") from exc
            key = self._git("write-tree", cwd=tree)
            # Only a revert reuses a result: the same commit asked for twice is run twice on purpose.
            if commits and set(tests) <= set(self._trees.get(key, {})):
                return {t: self._trees[key][t] for t in tests}
            out = self._tests(tree, tests)
            self._trees.setdefault(key, {}).update(out)
            return out
        finally:
            # `worktree remove --force` drops only this scratch tree.
            subprocess.run(
                ["git", "worktree", "remove", "--force", str(tree)],
                cwd=self.root,
                env=self.env,
                capture_output=True,
                check=False,
                stdin=subprocess.DEVNULL,
            )
            shutil.rmtree(home, ignore_errors=True)

    def _tests(self, tree: Path, tests: Sequence[str]) -> dict[str, str]:
        env = {
            **self.env,
            "PYTHONPATH": str(tree / "src") if (tree / "src").is_dir() else str(tree),
        }
        if self.prepare:
            done = self._run(
                [*shlex.split(self.prepare)], self.root, {**self.env, "RIVET_PROBE_TREE": str(tree)}
            )
            if done.returncode != 0:
                raise ProbeError(f"the prepare command failed: {_last(done)}")
        out = {t: ABSENT for t in tests}
        left = [t for t in tests if (tree / t.split("::", 1)[0]).is_file()]
        # First as the repository's own default selection runs them, as the unit job does. What that
        # leaves out (integration tests) runs the way its job does: no default options, and each
        # variable named RIVET_PROBE_SET_<NAME> given as <NAME>.
        extra = {k.removeprefix(_SET): v for k, v in self.env.items() if k.startswith(_SET)}
        for options, more in (([], {}), (["-o", "addopts="], extra)):
            if left:
                found = self._pass(tree, left, options, {**env, **more})
                out.update(found)
                left = [t for t in left if t not in found]
        return out

    def _pass(
        self, tree: Path, tests: Sequence[str], options: Sequence[str], env: dict
    ) -> dict[str, str]:
        """Outcomes of the ``tests`` this selection collects; the others are left out of the answer."""
        base = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "--color=no", *options]
        files = sorted({t.split("::", 1)[0] for t in tests})
        listed = self._run([*base, "--collect-only", "-q", *files], tree, env)
        lines = listed.stdout.splitlines()
        known = {m.group(1).strip() for line in lines if (m := _COLLECTED.match(line))}
        broken = {
            m.group(2) for line in lines if (m := _OUTCOME.match(line)) and m.group(1) == "ERROR"
        }
        if listed.returncode not in _RAN and not broken:
            raise ProbeError(f"the tests could not be collected: {_last(listed)}")
        # A file that does not import fails every test in it.
        out = {t: FAIL for t in tests if t.split("::", 1)[0] in broken}
        wanted = [
            t
            for t in tests
            if t not in out
            and (t in known or ("::" not in t and any(k.startswith(t) for k in known)))
        ]
        if not wanted:
            return out
        ran = self._run([*base, "-q", "-rA", "--tb=no", *wanted], tree, env)
        if ran.returncode not in _RAN:
            raise ProbeError(f"pytest did not finish: {_last(ran)}")
        seen: dict[str, str] = {}
        for line in ran.stdout.splitlines():
            match = _OUTCOME.match(line)
            if match:
                name = match.group(2).strip()
                seen[name] = (
                    FAIL
                    if match.group(1) in ("FAILED", "ERROR") or seen.get(name) == FAIL
                    else PASS
                )
        for test in wanted:
            mine = [
                state
                for name, state in seen.items()
                if name == test or ("::" not in test and name.startswith(test))
            ]
            if not mine:
                # A skip is summarised by line number, not by id. It says nothing either way.
                raise ProbeError(f"{test} was skipped here, so it could not be judged")
            out[test] = FAIL if FAIL in mine else PASS
        return out


def _last(done: subprocess.CompletedProcess) -> str:
    said = (done.stderr or done.stdout or "").strip().splitlines()
    return said[-1][:200] if said else f"exit {done.returncode}"


__all__ = ["GitProber"]
