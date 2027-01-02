# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A test that fails now and then does not cost a whole shard, and a broken one still fails it."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "retry_failed_tests.py"
spec = importlib.util.spec_from_file_location("retry_failed_tests", SCRIPT)
retry = importlib.util.module_from_spec(spec)
spec.loader.exec_module(retry)


def _shard(tmp_path: Path, body: str, *, selected: int = 2, changed: str = "src/other.py\n"):
    """A real pytest run that leaves what a shard leaves, then the script."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "test_it.py").write_text(
        "from pathlib import Path\n\n\ndef test_ok():\n    pass\n\n\n" + body
    )
    (tmp_path / "report.json").write_text(json.dumps({"selected": selected}))
    (tmp_path / "changed.txt").write_text(changed)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "AXIOM_TEST_"))}
    first = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--junitxml=junit.xml"], cwd=tmp_path, env=env
    )
    assert first.returncode == 1
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--junit",
            "junit.xml",
            "--shard-report",
            "report.json",
            "--changed",
            "changed.txt",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )


FLAKY = (
    "def test_b():\n    seen = Path('seen').exists()\n    Path('seen').touch()\n    assert seen\n"
)


def test_one_that_passes_alone_is_named_and_the_shard_passes(tmp_path):
    done = _shard(tmp_path, FLAKY)
    assert done.returncode == 0, done.stdout
    assert "::warning title=Flaky test::test_it.py::test_b failed, then passed alone" in done.stdout


def test_one_that_fails_again_fails_the_shard(tmp_path):
    assert _shard(tmp_path, "def test_b():\n    assert False\n").returncode == 1


@pytest.mark.parametrize("over", [{"changed": "test_it.py\n"}, {"changed": ""}, {"selected": 9}])
def test_no_second_try_for_its_own_change_or_a_run_that_stopped_early(tmp_path, over):
    done = _shard(tmp_path, FLAKY, **over)
    assert done.returncode == 1 and "no second try" in done.stdout


def test_many_failures_or_a_file_that_does_not_load_are_not_flaky():
    assert retry.why_not([f"t.py::t{n}" for n in range(4)], 9, 9, ["x"])
    assert retry.why_not(["t.py"], 9, 9, ["x"]) and retry.why_not([], 9, 9, ["x"])


def test_nothing_readable_is_a_failure(tmp_path):
    done = subprocess.run(
        [sys.executable, str(SCRIPT), "--junit", "a", "--shard-report", "b", "--changed", "c"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 1


def test_a_failed_shard_always_reaches_the_step_that_can_fail_it():
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["unit-shards"][
        "steps"
    ]
    at = next(i for i, s in enumerate(steps) if s.get("name") == "Run unit tests")
    run, again = steps[at], steps[at + 1]
    assert run["continue-on-error"] is True and run["id"] == "shard"
    assert "retry_failed_tests.py" in again["run"] and "continue-on-error" not in again
    assert "!cancelled()" in again["if"] and "steps.shard.outcome != 'success'" in again["if"]


def test_a_batch_knows_what_it_changes():
    """Its tip has the files of its parent, so a comparison with that parent is always empty."""
    steps = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["unit-shards"][
        "steps"
    ]
    step = next(s for s in steps if s.get("name") == "Changed paths for the test history")
    assert "rivet-queue/*" in step["run"] and "/compare/" in step["run"] and step["env"]["GH_TOKEN"]
