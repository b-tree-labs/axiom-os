#!/usr/bin/env python3
# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Replay recent pull requests through the scope decision and compare with what happened.

    python scripts/ci_scope_replay.py --repo b-tree-labs/axiom-os-private --limit 200

For each pull request it applies ``.github/rivet/ci-scope.json`` to the files GitHub lists (already
a merge-base diff) and compares ``full`` with whether the PR actually carried the label.
Prints the disagreements, who applied the label, and the totals. Read-only; needs ``gh``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from axiom.extensions.builtins.release.lander import scope  # noqa: E402


def gh(*args: str) -> str:
    return subprocess.run(["gh", *args], capture_output=True, text=True, check=True).stdout


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument(
        "--policy",
        default=str(Path(__file__).resolve().parents[1] / ".github" / "rivet" / "ci-scope.json"),
    )
    a = ap.parse_args()
    policy = scope.load_policy(a.policy)
    if policy is None:
        print("policy unusable", file=sys.stderr)
        return 2
    prs = json.loads(
        gh(
            "pr",
            "list",
            "-R",
            a.repo,
            "--state",
            "all",
            "--limit",
            str(a.limit),
            "--json",
            "number,isDraft,labels,files",
        )
    )
    tot = {"prs": 0, "labelled": 0, "new_full": 0, "agree": 0}
    over, under = [], []
    for pr in prs:
        names = [lab["name"] for lab in pr["labels"]]
        files = [f["path"] for f in pr["files"]]
        had = policy.label in names
        new = scope.decide(files, [], False, policy).full
        tot["prs"] += 1
        tot["labelled"] += had
        tot["new_full"] += new
        tot["agree"] += had == new
        if had and not new:
            over.append(pr["number"])
        if new and not had:
            under.append(pr["number"])
    print(json.dumps(tot))
    print("labelled today, not full under the policy:", over)
    print("full under the policy, not labelled today:", under)
    return 0


if __name__ == "__main__":
    sys.exit(main())
