# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""How much CI a pull request needs: one decision for the workflow job and the lander.

``decide`` takes the changed paths, the labels, the draft flag and a repo's policy and
returns a ``Scope``: whether the run is full, which optional groups (migrations, webapp,
code) run, whether to add the full-run label, and the paths that made each call. The policy
is data (``.github/rivet/ci-scope.json``), so a repository adopts the rule by adding a file, not by
copying shell.

Safety rules, each held by a test:

* The diff is taken from the merge base (``base...head``), here, so no caller can diff
  against the base tip and count the base branch's own changes as the pull request's.
* Anything not computable (no diff, no policy, an unreadable or newer-schema policy) is a
  full run. A needless run costs minutes; a skipped run can merge untested code.
* The label is added, never removed, and a draft does not get it from a path match: a
  draft's run skips the suite until it is marked ready.

Standard library only, so it runs before any dependency is installed.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

SCHEMA = 1
DEFAULT_LABEL = "ci:full"


@dataclass(frozen=True)
class Policy:
    label: str = DEFAULT_LABEL
    risk: tuple[str, ...] = ()
    docs: tuple[str, ...] = ("docs/**", "**/*.md")
    groups: dict[str, tuple[str, ...]] = field(default_factory=dict)


@dataclass(frozen=True)
class Scope:
    full: bool
    code: bool
    groups: dict[str, bool]
    add_label: bool
    label: str
    reasons: tuple[str, ...]
    risky_paths: tuple[str, ...] = ()


def _regex(pattern: str) -> re.Pattern[str]:
    """GitHub's glob: ``**`` crosses directories, ``*`` stays inside one."""
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern.startswith("**", i):
            out += ".*"
            i += 2
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.compile(out)


def matches(path: str, patterns: tuple[str, ...] | list[str]) -> bool:
    return any(_regex(p).fullmatch(path) for p in patterns)


def load_policy(path: str | Path) -> Policy | None:
    """The policy, or ``None`` when it is missing, unreadable or from a newer schema."""
    try:
        raw = json.loads(Path(path).read_text())
        if int(raw["schema"]) > SCHEMA:
            return None
        return Policy(
            label=str(raw.get("label", DEFAULT_LABEL)),
            risk=tuple(raw.get("risk", ())),
            docs=tuple(raw.get("docs", ("docs/**", "**/*.md"))),
            groups={k: tuple(v) for k, v in raw.get("groups", {}).items()},
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def changed_paths(base: str, head: str, cwd: str | Path = ".") -> list[str] | None:
    """Paths the pull request changed since it branched: the merge-base diff, or ``None``."""
    try:
        done = subprocess.run(
            ["git", "diff", "--name-only", f"{base}...{head}"],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return [p for p in done.stdout.splitlines() if p.strip()]


def _all_on(policy: Policy | None, label: str, reason: str, full: bool = True) -> Scope:
    names = policy.groups if policy else {}
    return Scope(
        full=full,
        code=True,
        groups={g: True for g in names},
        add_label=False,
        label=label,
        reasons=(reason,),
    )


def decide(
    changed: list[str] | None,
    labels: list[str],
    draft: bool,
    policy: Policy | None,
    *,
    is_pull_request: bool = True,
) -> Scope:
    label = policy.label if policy else DEFAULT_LABEL
    if not is_pull_request:
        return _all_on(policy, label, "not a pull request: main, the queue and tags are full")
    if policy is None:
        return _all_on(policy, label, "no usable policy: fail open to a full run")
    present = label in labels
    risky = tuple(p for p in (changed or []) if matches(p, policy.risk))
    reasons: list[str] = []
    if present:
        reasons.append(f"carries {label}")
    if risky:
        reasons.append(f"changes {len(risky)} CI-risk path(s)")
    if present or (risky and not draft):
        return Scope(
            full=True,
            code=True,
            groups={g: True for g in policy.groups},
            add_label=bool(risky) and not present and not draft,
            label=label,
            reasons=tuple(reasons),
            risky_paths=risky,
        )
    if draft:
        return Scope(
            full=False,
            code=False,
            groups={g: False for g in policy.groups},
            add_label=False,
            label=label,
            reasons=tuple(reasons) + ("draft: the suite waits for ready",),
            risky_paths=risky,
        )
    if changed is None:
        return Scope(
            full=False,
            code=True,
            groups={g: True for g in policy.groups},
            add_label=False,
            label=label,
            reasons=("diff not computable: every optional group runs",),
        )
    groups = {g: any(matches(p, pats) for p in changed) for g, pats in policy.groups.items()}
    code = any(not matches(p, policy.docs) for p in changed)
    return Scope(
        full=False,
        code=code,
        groups=groups,
        add_label=False,
        label=label,
        reasons=("narrowed: " + ("code changed" if code else "docs only"),),
        risky_paths=risky,
    )


def github_outputs(scope: Scope) -> list[str]:
    lines = [
        f"full={str(scope.full).lower()}",
        f"code={str(scope.code).lower()}",
        f"add_label={str(scope.add_label).lower()}",
        f"label={scope.label}",
    ]
    lines += [f"{g}={str(on).lower()}" for g, on in sorted(scope.groups.items())]
    return lines


def compare(scope: Scope, current: dict[str, str]) -> list[str]:
    """One line per output where the workflow's own call and the policy's differ.

    ``saving`` is a run the workflow makes and the policy would not; ``wider`` is the
    reverse, a run today's rule skips. Only outputs the workflow reported are compared.
    """
    mine = dict(line.split("=", 1) for line in github_outputs(scope))
    lines = []
    for name in sorted(current):
        if name not in mine or mine[name] == current[name]:
            continue
        kind = "saving" if current[name] == "true" else "wider"
        lines.append(f"{name}: workflow {current[name]}, policy {mine[name]} ({kind})")
    return lines


def main(argv: list[str] | None = None) -> int:
    """``shadow``: report where the policy and the workflow's own call differ. Always exits 0.

    The shadow decides nothing. It prints a few lines for the job summary so the difference
    can be read across real pull requests before the workflow is switched to the policy.
    """
    ap = argparse.ArgumentParser(prog="scope")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sh = sub.add_parser("shadow")
    sh.add_argument("--policy", required=True)
    sh.add_argument("--base")
    sh.add_argument("--head")
    sh.add_argument("--changed", nargs="*", help="changed paths, in place of --base/--head")
    sh.add_argument("--label", action="append", default=[])
    sh.add_argument("--draft", action="store_true")
    sh.add_argument("--current", nargs="*", default=[], help="the workflow's outputs, name=value")
    args = ap.parse_args(argv)

    policy = load_policy(args.policy)
    if args.changed is not None:
        changed: list[str] | None = list(args.changed)
    elif args.base and args.head:
        changed = changed_paths(args.base, args.head)
    else:
        changed = None
    scope = decide(changed, [x for x in args.label if x], args.draft, policy)
    current = dict(c.split("=", 1) for c in args.current if "=" in c)
    print(f"scope shadow: policy says {'full' if scope.full else 'narrowed'} ({'; '.join(scope.reasons)})")
    if policy is None:
        print("scope shadow: no usable policy, so nothing is compared")
        return 0
    if scope.full and not scope.risky_paths and policy.label in args.label:
        unlabelled = decide(changed, [x for x in args.label if x != policy.label], args.draft, policy)
        if not unlabelled.full:
            print(
                f"scope shadow: only the label keeps this run full; no policy risk path changed, "
                f"so without {policy.label} it would be narrowed"
            )
    lines = compare(scope, current)
    if not lines:
        print("scope shadow: agree on every output")
        return 0
    print(f"scope shadow: differ on {len(lines)} output(s)")
    for line in lines:
        print(f"  {line}")
    for path in scope.risky_paths[:10]:
        print(f"  risk path: {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
