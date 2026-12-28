#!/usr/bin/env python3
"""Persist the unchanged-skip key where workflow_run is allowed to write.

GitHub gives a workflow_run job a read-only Actions cache: lookup works, save
fails with "cache write denied: token has no writable scopes". The seen key is
therefore also stored as a neutral check named ``RIVET seen`` on the default
branch head. That check never counts as a land check.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile

CHECK_NAME = "RIVET seen"


def _token() -> str:
    return os.environ.get("GH_TOKEN") or os.environ.get("IDLE_READ_TOKEN") or ""


def _gh(args: list[str], *, stdin: str | None = None) -> tuple[bool, str]:
    env = os.environ.copy()
    token = _token()
    if token:
        env["GH_TOKEN"] = token
    proc = subprocess.run(
        ["gh", *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or "gh failed")
    return True, proc.stdout


def lookup(repo: str, sha: str, key: str) -> bool:
    if not repo or not sha or not key:
        return False
    good, out = _gh(
        [
            "api",
            f"repos/{repo}/commits/{sha}/check-runs?check_name={CHECK_NAME.replace(' ', '%20')}&filter=latest&per_page=10",
        ]
    )
    if not good:
        return False
    try:
        payload = json.loads(out or "{}")
    except json.JSONDecodeError:
        return False
    runs = payload.get("check_runs") if isinstance(payload, dict) else payload
    if not isinstance(runs, list):
        return False
    for run in runs:
        if not isinstance(run, dict):
            continue
        output = run.get("output") if isinstance(run.get("output"), dict) else {}
        blob = " ".join(str(output.get(field) or "") for field in ("title", "summary", "text"))
        if key in blob or key in str(run.get("name") or ""):
            return True
    return False


def save(repo: str, sha: str, key: str) -> bool:
    if not repo or not sha or not key:
        return False
    payload = {
        "name": CHECK_NAME,
        "head_sha": sha,
        "status": "completed",
        "conclusion": "neutral",
        "output": {"title": key, "summary": key},
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
        json.dump(payload, handle)
        path = handle.name
    good, _ = _gh(["api", "-X", "POST", f"repos/{repo}/check-runs", "--input", path])
    return good


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("lookup", "save"))
    parser.add_argument("--sha", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--repo", default=os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY") or "")
    args = parser.parse_args(argv)
    try:
        if args.action == "lookup":
            hit = lookup(args.repo, args.sha, args.key)
            print(f"hit={'true' if hit else 'false'}")
            out = os.environ.get("GITHUB_OUTPUT")
            if out:
                with open(out, "a", encoding="utf-8") as handle:
                    handle.write(f"hit={'true' if hit else 'false'}\n")
            return 0
        ok = save(args.repo, args.sha, args.key)
        print("saved" if ok else "could not save the seen key; the next run evaluates in full")
        return 0
    except Exception as exc:  # noqa: BLE001 - fail open
        print(f"seen store: {exc}")
        if args.action == "lookup":
            print("hit=false")
            out = os.environ.get("GITHUB_OUTPUT")
            if out:
                with open(out, "a", encoding="utf-8") as handle:
                    handle.write("hit=false\n")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
