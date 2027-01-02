#!/usr/bin/env python3
# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0
"""Rehearse the lander on live pull requests before `rivet-land-v1` moves (#2463).

Every repo that runs RIVET follows that tag, so a lander that crashes breaks all of them at
once. This runs the new action's own landing pass, as it runs in those repos (`--act`),
against real repos, and exits 1 when one does not finish; the mirror then leaves the tag
where it is. A report-only pass is not enough: the 0.70.64 crash happened only with `--act`.

    rivet_land_rehearsal.py <actions/rivet-land dir> <owner/repo>...   (GH_TOKEN in the env)

Nothing is written, for two reasons that do not depend on each other: the workflow mints a
read-only token, and `gh` and `git` are wrappers here that answer every write with an empty
success. Those two are the only programs the lander writes through.
"""

from __future__ import annotations

import base64
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

_READS = {
    "issue": {"list", "view"},
    "label": {"list"},
    "pr": {"checks", "diff", "list", "view"},
    "repo": {"view"},
    "run": {"list", "view"},
}
_BODY_FLAGS = ("-f", "-F", "--field", "--raw-field", "--input")
_TIMEOUT = 600
#: "This is a write." Not 1, which is also how Python exits when it crashes.
_WRITE = 3


def is_read(args: list[str]) -> bool:
    """Whether this `gh` call only reads. Anything not known to be a read is a write."""
    if len(args) < 2:
        return False
    if args[0] != "api":
        return args[1] in _READS.get(args[0], set())
    if "graphql" in args:
        # A query from a file or stdin cannot be seen here, so it is not known to be a read.
        hidden = any(a.startswith("--input") for a in args) or any("query=@" in a for a in args)
        return not hidden and not re.search(r"\bmutation\b", " ".join(args))
    for i, arg in enumerate(args):
        method = ""
        if arg in ("-X", "--method"):
            method = args[i + 1] if i + 1 < len(args) else "?"
        elif arg.startswith("--method="):
            method = arg.split("=", 1)[1]
        elif arg.startswith("-X"):
            method = arg[2:]
        if method:
            return method.upper() == "GET"
    return not any(a == f or a.startswith(f + "=") for a in args for f in _BODY_FLAGS)


def allowed(program: str, args: list[str]) -> int:
    """The wrappers' question: 0 runs the real program, _WRITE answers locally."""
    if is_read(args) if program == "gh" else not {"push", "send-pack"} & set(args):
        return 0
    with open(os.environ["REHEARSAL_WRITES"], "a", encoding="utf-8") as fh:
        fh.write(f"{program} {' '.join(args[:2])}\n")
    return _WRITE


def _wrappers(bin_dir: Path, programs: dict[str, str]) -> None:
    """`gh` and `git` for the lander: a read runs the real one, a write is an empty success."""
    bin_dir.mkdir()
    ask = f"{shlex.quote(sys.executable)} {shlex.quote(str(Path(__file__).resolve()))} --allowed"
    for name, real in programs.items():
        wrapper = bin_dir / name
        # Any other answer is an error: nothing runs, and the lander is told it failed.
        wrapper.write_text(
            "#!/bin/sh\n"
            f'{ask} {name} "$@"\n'
            "case $? in\n"
            f'  0) exec {shlex.quote(real)} "$@" ;;\n'
            f"  {_WRITE}) exit 0 ;;\n"
            "  *) exit 70 ;;\n"
            "esac\n"
        )
        wrapper.chmod(0o755)


def _gh(gh: str, *args: str) -> str:
    return subprocess.run([gh, *args], check=True, capture_output=True, text=True).stdout


def _checkout(repo: str, git: str, work: Path) -> dict[str, str]:
    """An empty checkout whose origin can be read. The token stays in the environment."""
    subprocess.run([git, "init", "-q", str(work)], check=True, capture_output=True, text=True)
    url = f"https://github.com/{repo}.git"
    for args in (["remote", "add", "origin", url], ["remote", "set-url", "--push", "origin", "no-push"]):
        subprocess.run([git, "-C", str(work), *args], check=True, capture_output=True, text=True)
    basic = base64.b64encode(f"x-access-token:{os.environ['GH_TOKEN']}".encode()).decode()
    return {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
        "GIT_TERMINAL_PROMPT": "0",
    }


def _attempt(action: Path, repo: str, gh: str, work: Path) -> tuple[bool, str]:
    encoded = json.loads(_gh(gh, "api", f"repos/{repo}/contents/.axiom/release-lander.toml"))
    config = work / "release-lander.toml"
    config.write_bytes(base64.b64decode(encoded["content"]))
    pulls = len(json.loads(_gh(gh, "pr", "list", "--repo", repo, "--limit", "100", "--json", "number")))
    bin_dir = work / "bin"
    git = shutil.which("git") or "/usr/bin/git"
    _wrappers(bin_dir, {"gh": gh, "git": git})
    writes = work / "writes.log"
    writes.touch()
    env = {k: v for k, v in os.environ.items() if k not in {"PR_NUMBER", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"}}
    env.update(_checkout(repo, git, work))
    env.update(
        AXI_STATE_DIR=str(work / "state"),
        EVENT_NAME="schedule",
        LANDER_OUTPUT_FILE=str(work / "lander.json"),
        OPENROUTER_API_KEY="",
        OWNER=repo.split("/")[0],
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        REHEARSAL_WRITES=str(writes),
        REPO=repo,
    )
    proc = subprocess.run(
        [sys.executable, str(action / "scripts" / "rivet_remind.py"), "--act", "--config", str(config)],
        cwd=work,
        env=env,
        capture_output=True,
        text=True,
        timeout=_TIMEOUT,
        check=False,
    )
    if proc.returncode == 0:
        held = len(writes.read_text().splitlines())
        return True, f"finished with {pulls} open pull requests; {held} writes answered locally"
    tail = [line for line in (proc.stderr or proc.stdout).splitlines() if line.strip()][-6:]
    return False, f"exit {proc.returncode}: " + " | ".join(tail)


def rehearse(action: Path, repo: str, gh: str) -> tuple[bool, str]:
    """One repo. A failure is tried once more, so an API blip does not hold a release."""
    note = ""
    for _ in range(2):
        with tempfile.TemporaryDirectory() as tmp:
            try:
                ok, note = _attempt(action, repo, gh, Path(tmp))
            except subprocess.CalledProcessError as exc:
                ok, note = False, f"could not read the repo: {(exc.stderr or '').strip()[:200]}"
            except (KeyError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
                ok, note = False, f"{type(exc).__name__}: {exc}"
        if ok:
            return True, note
    return False, note


def main(argv: list[str]) -> int:
    if argv[1:2] == ["--allowed"]:
        return allowed(argv[2], argv[3:])
    action, repos = Path(argv[1]).resolve(), argv[2:]
    gh = shutil.which("gh")
    if not repos or not gh:
        print("::error::the rehearsal needs gh and at least one repo")
        return 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda repo: rehearse(action, repo, gh), repos))
    # Numbered, not named: the log of a public tool should not list anyone's private repos.
    for number, (ok, note) in enumerate(results, 1):
        print(f"{'' if ok else '::error::'}rehearsal {number} of {len(repos)}: {note}")
    return 0 if all(ok for ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
