#!/usr/bin/env python3
# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Fail when a CI skip rule skips a change to a file some test reads (#2441).

A path filter decides from file names that a change cannot break the tests, and skips them. A
test that reads ``docs/design/page.md`` or scans ``docs/`` says otherwise, and the filter then
merges a change no test ran against: appkit's docs-only filter did exactly that with four tests
that read the design pages. This check takes the map of what each test reads
(``.testmondata.reads.json``, written by a full run) and every skip rule the repository has:

- the docs-only rule of the ``changes`` job in ``.github/workflows/ci.yml`` (its ``grep -vE``),
- the ``docs`` globs of ``.github/rivet/ci-scope.json``,
- the pre-push hook's docs-only rule (``scripts/testmon_blast_radius.py --docs-only``),
- ``paths-ignore`` and ``paths`` on any workflow's ``pull_request`` trigger, held against the
  tests that workflow runs.

A rule fails on a test-read FILE it matches, and on a test-scanned DIRECTORY it covers (a new
file ``<dir>/x`` would match: a file added there changes the scan and is skipped). Each finding
names the rule, the path and the tests. An entry in the allow-list
(``scripts/ci_skip_rules_allow.json``) excuses a finding only with a reason, and an entry that
excuses nothing fails too, so the list can only shrink.

Run it locally against any map::

    python scripts/check_skip_rules.py --map .testmondata.reads.json

Exit 0 when clean, 1 on a finding or a stale allow-list entry, 2 when the map cannot be read.
Standard library and PyYAML only.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import shlex
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

HERE = Path(__file__).resolve().parent
ALLOW_NAME = "ci_skip_rules_allow.json"
MAP_SCHEMA = 1
_PROBE = "x"
_VALUE_FLAGS = {"-n", "-m", "-k", "-p", "--tb", "--junitxml", "--timeout", "--dist", "--maxfail", "-o", "-c"}


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, HERE / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(name, module)  # a dataclass in it looks its module up there
    spec.loader.exec_module(module)
    return module


_glob = _load("ci_full_label")._regex


def glob_matches(pattern: str, path: str) -> bool:
    return bool(_glob(pattern).fullmatch(path))


@dataclass(frozen=True)
class Rule:
    rule: str  # a stable id: what the allow-list names
    skips: Callable[[str], bool]  # a change to only this path is skipped
    governs: Callable[[str], bool]  # the test ids this rule decides for


def _everyone(_test: str) -> bool:
    return True


@dataclass(frozen=True)
class Finding:
    rule: str
    path: str
    kind: str  # "file" or "dir"
    test: str


def _workflows(root: Path) -> list[tuple[str, dict]]:
    import yaml

    found = []
    for path in sorted((root / ".github" / "workflows").glob("*.y*ml")):
        try:
            body = yaml.safe_load(path.read_text())
        except Exception:
            continue
        if isinstance(body, dict):
            found.append((path.name, body))
    return found


def _trigger(body: dict) -> dict:
    on = body.get("on", body.get(True))
    return on if isinstance(on, dict) else {}


def ci_docs_only_rules(workflow: dict, name: str = "ci.yml") -> list[Rule]:
    """The ``changes`` job's docs-only test: every ``grep -vE '<regex>'`` in its steps."""
    rules = []
    job = (workflow.get("jobs") or {}).get("changes") or {}
    for step in job.get("steps") or []:
        for regex in re.findall(r"grep -vE '([^']+)'", step.get("run") or ""):
            pattern = re.compile(regex)
            rules.append(
                Rule(f"{name}:changes:docs-only", lambda p, pattern=pattern: bool(pattern.search(p)), _everyone)
            )
    return rules


def scope_docs_rules(policy: dict) -> list[Rule]:
    return [
        Rule(f"ci-scope.json:docs:{glob}", lambda p, glob=glob: glob_matches(glob, p), _everyone)
        for glob in policy.get("docs") or []
    ]


def prepush_docs_only_rule() -> Rule:
    docs_only = _load("testmon_blast_radius").docs_only
    return Rule("pre-push:docs-only", lambda p: docs_only([p]), _everyone)


def _runs_pytest(tokens: list[str], at: int) -> bool:
    """Is ``tokens[at]`` a pytest command, not an argument (``pip install pytest``)?"""
    token = tokens[at]
    if token != "pytest" and not token.endswith("/pytest"):
        return False
    if at == 0:
        return True
    before = tokens[at - 1]
    return before in {"-m", "&&", "||", ";", "|", "then", "do"} or ("=" in before and not before.startswith("-"))


def _pytest_targets(workflow: dict) -> list[str] | None:
    """Paths the workflow's pytest commands name; [] when it runs none; None for a bare pytest."""
    targets: list[str] = []
    seen = False
    for job in (workflow.get("jobs") or {}).values():
        for step in (job or {}).get("steps") or []:
            prefix = str(step.get("working-directory") or "").strip("./")
            for line in (step.get("run") or "").splitlines():
                try:
                    tokens = shlex.split(line, comments=True)
                except ValueError:
                    continue
                for at, token in enumerate(tokens):
                    if not _runs_pytest(tokens, at):
                        continue
                    seen = True
                    paths, skip = [], False
                    for arg in tokens[at + 1 :]:
                        if skip:
                            skip = False
                        elif arg in _VALUE_FLAGS:
                            skip = True
                        elif arg in {";", "&&", "||", "|"}:
                            break
                        elif not arg.startswith(("-", "$")):
                            paths.append(f"{prefix}/{arg}" if prefix else arg)
                    if not paths:
                        return None
                    targets += [p.rstrip("/") for p in paths]
    return targets if seen else []


def workflow_path_rules(name: str, workflow: dict) -> list[Rule]:
    pull = _trigger(workflow).get("pull_request")
    if not isinstance(pull, dict):
        return []
    targets = _pytest_targets(workflow)
    if targets == []:
        return []  # runs no tests: its filter cannot skip one
    if targets is None:
        governs = _everyone
    else:
        def governs(test: str, targets=tuple(targets)) -> bool:
            file = test.split("::", 1)[0]
            return any(file == t or file.startswith(t + "/") for t in targets)
    rules = [
        Rule(f"{name}:paths-ignore:{glob}", lambda p, glob=glob: glob_matches(glob, p), governs)
        for glob in pull.get("paths-ignore") or []
    ]
    wanted = list(pull.get("paths") or [])
    if wanted:
        rules.append(
            Rule(
                f"{name}:paths",
                lambda p, wanted=tuple(wanted): not any(glob_matches(g, p) for g in wanted),
                governs,
            )
        )
    return rules


def repo_rules(root: Path) -> list[Rule]:
    rules: list[Rule] = []
    workflows = _workflows(root)
    for name, body in workflows:
        if name == "ci.yml":
            rules += ci_docs_only_rules(body, name)
        rules += workflow_path_rules(name, body)
    scope = root / ".github" / "rivet" / "ci-scope.json"
    if scope.is_file():
        rules += scope_docs_rules(json.loads(scope.read_text()))
    rules.append(prepush_docs_only_rule())
    return rules


def findings(reads: dict, rules: list[Rule]) -> list[Finding]:
    out: list[Finding] = []
    tests = reads.get("tests") or {}
    for rule in rules:
        cache: dict[str, bool] = {}

        def skips(path: str) -> bool:
            if path not in cache:
                cache[path] = rule.skips(path)
            return cache[path]

        for test, read in tests.items():
            if not rule.governs(test):
                continue
            for path in read.get("files") or ():
                if skips(path):
                    out.append(Finding(rule.rule, path, "file", test))
            for path in read.get("dirs") or ():
                probe = _PROBE if path == "." else str(PurePosixPath(path) / _PROBE)
                if skips(probe):
                    out.append(Finding(rule.rule, path, "dir", test))
    return out


@dataclass(frozen=True)
class Allow:
    rule: str
    path: str
    test: str
    reason: str

    def excuses(self, finding: Finding) -> bool:
        return (
            self.rule == finding.rule
            and glob_matches(self.path, finding.path)
            and glob_matches(self.test, finding.test)
        )


def load_allow(path: Path) -> list[Allow]:
    """The allow-list. An entry with no reason is an error, not an excuse."""
    if not path.is_file():
        return []
    body = json.loads(path.read_text())
    entries = []
    for index, raw in enumerate(body.get("allow") or []):
        reason = str(raw.get("reason") or "").strip()
        if not reason or not raw.get("rule") or not raw.get("path"):
            raise ValueError(f"{path.name} entry {index}: needs rule, path and a reason")
        entries.append(Allow(raw["rule"], raw["path"], raw.get("test") or "**", reason))
    return entries


def check(reads: dict, rules: list[Rule], allow: list[Allow]) -> tuple[list[Finding], list[Allow]]:
    """(findings no entry excuses, entries that excuse nothing)."""
    found = findings(reads, rules)
    used: set[int] = set()
    left = []
    for finding in found:
        hit = [i for i, entry in enumerate(allow) if entry.excuses(finding)]
        used.update(hit)
        if not hit:
            left.append(finding)
    return left, [entry for i, entry in enumerate(allow) if i not in used]


def report(left: list[Finding], stale: list[Allow], limit: int = 200) -> list[str]:
    """One line per rule, test and kind: the path itself, or a count and the first few."""
    lines = []
    grouped: dict[tuple[str, str, str], list[str]] = {}
    for finding in left:
        grouped.setdefault((finding.rule, finding.test, finding.kind), []).append(finding.path)
    for at, ((rule, test, kind), paths) in enumerate(sorted(grouped.items())):
        if at >= limit:
            lines.append(f"... and {len(grouped) - limit} more")
            break
        paths = sorted(paths)
        noun = "file" if kind == "file" else "directory"
        verb = "reads" if kind == "file" else "scans"
        if len(paths) == 1:
            what = paths[0] if kind == "file" else f"a file in {paths[0]}/"
        else:
            shown = ", ".join(paths[:3])
            what = f"any of {len(paths)} {noun} paths ({shown}{', ...' if len(paths) > 3 else ''})"
        lines.append(f"skip rule {rule} skips a change to {what}, which {test} {verb}")
    for entry in stale:
        lines.append(
            f"allow-list entry rule={entry.rule} path={entry.path} test={entry.test} excuses "
            "nothing any more: delete it"
        )
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--map", default=".testmondata.reads.json", help="the reads map")
    parser.add_argument("--root", default=".", help="the repository whose skip rules are checked")
    parser.add_argument("--allow", default=str(HERE / ALLOW_NAME), help="the allow-list file")
    args = parser.parse_args(argv)
    try:
        reads = json.loads(Path(args.map).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"skip-rule check: cannot read the reads map {args.map}: {error}")
        return 2
    if not isinstance(reads, dict) or reads.get("schema") != MAP_SCHEMA:
        print(f"skip-rule check: {args.map} is not a schema {MAP_SCHEMA} reads map")
        return 2
    try:
        allow = load_allow(Path(args.allow))
    except ValueError as error:
        print(f"skip-rule check: {error}")
        return 1
    rules = repo_rules(Path(args.root))
    left, stale = check(reads, rules, allow)
    for line in report(left, stale):
        print(line)
    tests = len(reads.get("tests") or {})
    if left or stale:
        print(
            f"skip-rule check: FAILED, {len({(f.rule, f.path) for f in left})} rule and path pairs "
            f"skip a test's input, {len(stale)} stale allow-list entries "
            f"({len(rules)} rules, {tests} tests with reads, map at {str(reads.get('sha', ''))[:8]})"
        )
        return 1
    print(f"skip-rule check: clean ({len(rules)} rules, {tests} tests with reads, {len(allow)} allowed)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
