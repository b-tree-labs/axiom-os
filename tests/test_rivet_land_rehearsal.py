# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0
"""The lander is rehearsed on live pull requests before `rivet-land-v1` moves (#2463).

Acceptance:
  RH-1 A lander that crashes fails the rehearsal, and the reason is shown.
  RH-2 A lander that finishes passes it, run with `--act` as the real repos run it.
  RH-3 No write reaches GitHub: `gh` writes and `git push` are answered locally.
  RH-4 The mirror moves the tag only after the rehearsal passed, on a read-only token.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("rehearsal", ROOT / "scripts" / "rivet_land_rehearsal.py")
rehearsal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rehearsal)


@pytest.mark.parametrize(
    "line",
    [
        "pr list --repo o/r",
        "pr view 7 --repo o/r --json files",
        "run view 3 --log-failed",
        "api repos/o/r/pulls",
        "api -X GET search/issues -f q=x",
        "api graphql -f query=query($o:String!){repository(owner:$o){id}}",
    ],
)
def test_rh3_a_read_is_passed_on(line):
    assert rehearsal.is_read(line.split())


@pytest.mark.parametrize(
    "line",
    [
        "pr merge 7 --merge",
        "pr comment 7 --body x",
        "pr edit 7 --add-label x",
        "issue create --title x",
        "run rerun 3 --failed",
        "label create x",
        "repo clone o/r",
        "api repos/o/r/check-runs -f name=x",
        "api repos/o/r/check-runs --field=name=x",
        "api -X POST repos/o/r/check-runs",
        "api -XDELETE repos/o/r/git/refs/heads/x",
        "api --method=PATCH repos/o/r/issues/1",
        "api repos/o/r/x --input -",
        "api graphql -f query=mutation{mergePullRequest(input:{}){clientMutationId}}",
        "api graphql --input body.json",
        "api graphql -F query=@merge.graphql",
        "secret set X",
        "pr",
    ],
)
def test_rh3_a_write_or_anything_unknown_is_not(line):
    assert not rehearsal.is_read(line.split())


LANDER = """
import subprocess, sys
assert "--act" in sys.argv
assert subprocess.run(["gh", "pr", "merge", "7"]).returncode == 0
assert subprocess.run(["git", "push", "origin", "HEAD:main"]).returncode == 0
assert subprocess.run(["gh", "pr", "list"], capture_output=True, text=True).stdout.strip() == "[1]"
{end}
"""


def _rehearse(tmp_path, monkeypatch, end: str):
    action = tmp_path / "action"
    (action / "scripts").mkdir(parents=True)
    (action / "scripts" / "rivet_remind.py").write_text(LANDER.format(end=end))
    calls = tmp_path / "calls.log"
    content = json.dumps({"content": base64.b64encode(b"land = true").decode()})
    gh = tmp_path / "gh"
    gh.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"open({str(calls)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n"
        f"print({content!r} if sys.argv[1] == 'api' else '[1]')\n"
    )
    gh.chmod(0o755)
    monkeypatch.setenv("GH_TOKEN", "not-a-token")
    result = rehearsal.rehearse(action, "o/r", str(gh))
    return result, calls.read_text()


def test_rh2_rh3_a_lander_that_finishes_passes_and_writes_nothing(tmp_path, monkeypatch):
    (ok, note), calls = _rehearse(tmp_path, monkeypatch, "")
    assert ok, note
    assert "2 writes answered locally" in note
    assert "merge" not in calls


def test_rh1_a_lander_that_crashes_fails_with_its_reason(tmp_path, monkeypatch):
    (ok, note), _ = _rehearse(tmp_path, monkeypatch, "raise AttributeError('no attribute reason')")
    assert not ok
    assert "no attribute reason" in note


def test_rh3_a_wrapper_that_cannot_decide_runs_nothing(tmp_path):
    ran = tmp_path / "ran"
    real = tmp_path / "real-gh"
    real.write_text(f"#!/bin/sh\ntouch {ran}\n")
    real.chmod(0o755)
    rehearsal._wrappers(tmp_path / "bin", {"gh": str(real)})
    # REHEARSAL_WRITES is not set, so the write cannot be recorded: an error, never a run.
    done = subprocess.run([tmp_path / "bin" / "gh", "pr", "merge", "7"], env={}, capture_output=True)
    assert not ran.exists()
    assert done.returncode == 70


def test_rh4_the_mirror_moves_the_tag_only_after_a_passed_rehearsal():
    wf = yaml.safe_load((ROOT / ".github" / "workflows" / "mirror.yml").read_text())
    steps = wf["jobs"]["mirror"]["steps"]
    names = [s.get("name", "") for s in steps]
    rehearse = names.index("Rehearse the new lander on live pull requests")
    tag = names.index("Keep the rivet-land-v1 tag on the mirror's commit")
    assert rehearse < tag
    assert "steps.rehearsal.outputs.passed == 'true'" in steps[tag]["if"]
    token = steps[names.index("Mint a read-only token for the rehearsal")]["with"]
    granted = {k: v for k, v in token.items() if k.startswith("permission-")}
    assert granted and set(granted.values()) == {"read"}
    assert "continue-on-error" not in steps[rehearse]
