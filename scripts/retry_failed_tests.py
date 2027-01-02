#!/usr/bin/env python3
# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""One more try, alone, for a few tests that failed in a shard of the full unit suite.

Two timing tests failed on a busy runner on the evening of 2027-01-01: one on a pull request that
did not touch it, one on the release commit. Each cost a whole shard again, about eight minutes,
and held up everything behind it. Run alone, such a test says in seconds which kind it is.

The step before this one may not fail the job by itself, so this one is strict. It exits 0 only
when the shard ran to its end, no more than ``MAX_RETRIED`` tests failed, this push changes none
of their files, and every one of them passes now. Each is then named in a warning. Anything that
cannot be read counts as a failure.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

MAX_RETRIED = 3
LAST_FAILED = Path(".pytest_cache/v/cache/lastfailed")


def why_not(failed: Sequence[str], ran: int, selected: int, changed: Sequence[str]) -> str:
    """Why these may not have another try. Empty: they may."""
    if not failed or any("::" not in name for name in failed):
        return "the failure is not one of single tests"
    if len(failed) > MAX_RETRIED:
        return f"{len(failed)} tests failed"
    if ran < selected:
        return f"the run stopped early: {ran} of {selected} tests have a result"
    own = sorted({name.split("::", 1)[0] for name in failed} & set(changed))
    return f"this push changes {own[0]}" if own else ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--junit", required=True, type=Path)
    parser.add_argument("--shard-report", required=True, type=Path)
    parser.add_argument(
        "--changed", required=True, type=Path, help="a file that lists what this push changes"
    )
    args = parser.parse_args(argv)
    try:
        failed = sorted(json.loads(LAST_FAILED.read_text(encoding="utf-8")))
        # Test output inside the report is escaped, so each of these is a test with a result.
        ran = args.junit.read_text(encoding="utf-8").count("<testcase ")
        selected = int(json.loads(args.shard_report.read_text(encoding="utf-8"))["selected"])
        changed = args.changed.read_text(encoding="utf-8").split()
        why = (
            why_not(failed, ran, selected, changed)
            if changed
            else "what this push changes could not be read"
        )
    except (OSError, ValueError, KeyError, TypeError) as error:
        why = f"the results could not be read ({error})"
    if why:
        print(f"no second try: {why}")
        return 1
    print(f"running {len(failed)} failed test(s) once more, alone", flush=True)
    again = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-n",
            "0",
            "-p",
            "no:testmon",
            "-p",
            "no:cacheprovider",
            "--tb=short",
            *failed,
        ]
    )
    if again.returncode != 0:
        return 1
    for name in failed:
        print(f"::warning title=Flaky test::{name} failed, then passed alone on the same commit")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
