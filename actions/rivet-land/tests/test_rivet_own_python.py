"""RIVET uses the machine's own Python when it fits, and downloads one when anything is off."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

STEPS = yaml.safe_load((Path(__file__).resolve().parents[1] / "action.yml").read_text())["runs"]["steps"]
OWN = next(s for s in STEPS if s.get("id") == "own_python")
SETUP = next(s for s in STEPS if str(s.get("uses", "")).startswith("actions/setup-python@"))


def _run(wanted: str, python: str | None) -> tuple[int, str, str]:
    """The step's exit code, outputs and path additions, with ``python`` as the machine's python3."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "bin").mkdir()
        fake = root / "bin" / "python3"
        fake.write_text("#!/bin/sh\n" + (f'exec "{python}" "$@"\n' if python else "exit 127\n"))
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        for name in ("out", "path"):
            (root / name).touch()
        env = {"PATH": f"{root / 'bin'}:/usr/bin:/bin", "WANTED": wanted, "RUNNER_TEMP": tmp, "HOME": tmp,
               "GITHUB_OUTPUT": str(root / "out"), "GITHUB_PATH": str(root / "path")}
        done = subprocess.run(["bash", "-eo", "pipefail", "-c", OWN["run"]], env=env, capture_output=True, text=True)
        return done.returncode, (root / "out").read_text(), (root / "path").read_text()


class OwnPythonTest(unittest.TestCase):
    def test_a_python_that_fits_is_used(self) -> None:
        code, out, path = _run("3.11", sys.executable)
        self.assertEqual((code, out.strip()), (0, "ok=true"))
        self.assertTrue(path.strip().endswith(os.path.join("rivet-python", "bin")))

    def test_a_python_that_is_too_old_or_missing_is_downloaded_and_never_fails_the_pass(self) -> None:
        self.assertEqual(_run("3.99", sys.executable), (0, "", ""))
        self.assertEqual(_run("3.11", None), (0, "", ""))

    def test_the_download_is_skipped_only_then(self) -> None:
        self.assertIn("steps.own_python.outputs.ok != 'true'", SETUP["if"])
        self.assertLess(STEPS.index(OWN), STEPS.index(SETUP))
        # Both run in the same passes.
        self.assertIn(" ".join(OWN["if"].split()), " ".join(SETUP["if"].split()))


if __name__ == "__main__":
    unittest.main()
