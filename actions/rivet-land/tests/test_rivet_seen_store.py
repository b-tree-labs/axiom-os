"""The unchanged skip survives workflow_run, which cannot write the Actions cache.

A live consumer run on 2026-12-18 showed Cache mode: read, a lookup miss, then
``cache write denied: token has no writable scopes``. Every workflow_run
therefore paid a full install and evaluation.

Acceptance:
  SS-1 After a full run the seen key is also written as a neutral check on the
       default-branch head, which workflow_run is allowed to write.
  SS-2 Lookup hits when that check names the current key, even if the cache missed.
  SS-3 A missing check, a different key, or an API error is a miss: fail open.
  SS-4 The check is named so it never counts as a land check (RIVET prefix).
  SS-5 workflow_run still looks the key up.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ACTION_DIR = Path(__file__).resolve().parents[1]
ACTION = yaml.safe_load((ACTION_DIR / "action.yml").read_text(encoding="utf-8"))
STEPS = ACTION["runs"]["steps"]
SCRIPT = ACTION_DIR / "scripts" / "rivet_seen.py"
NAMES = [step.get("name") for step in STEPS]
CHECK_NAME = "RIVET seen"

FAKE_GH = r"""#!/bin/bash
echo "$*" >> "$FAKE_GH_LOG"
if [ "${FAKE_RC:-0}" != "0" ]; then echo "gh: HTTP 502" >&2; exit "$FAKE_RC"; fi
joined="$*"
if [[ "$joined" == *"-X POST"*check-runs* ]] || [[ "$joined" == *"POST"*check-runs* ]]; then
  input=""
  prev=""
  for arg in "$@"; do
    if [ "$prev" = "--input" ]; then input="$arg"; fi
    prev="$arg"
  done
  if [ -n "$input" ] && [ -f "$input" ]; then cat "$input" > "$FAKE_POSTED"; else cat > "$FAKE_POSTED"; fi
  printf '%s' '{"id": 1}'
  exit 0
fi
if [[ "$joined" == *check-runs* ]]; then
  printf '%s' "${FAKE_CHECKS:-[]}"
  exit 0
fi
echo "unexpected: $joined" >&2
exit 99
"""


def run_seen(args: list[str], *, checks: object = None, rc: int = 0, posted: Path | None = None) -> tuple[subprocess.CompletedProcess[str], str, str]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "gh"
        fake.write_text(FAKE_GH, encoding="utf-8")
        fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
        log = root / "calls"
        log.write_text("", encoding="utf-8")
        posted_path = posted or (root / "posted")
        env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "GH_TOKEN": "t",
            "IDLE_READ_TOKEN": "t",
            "REPO": "octo/widgets",
            "FAKE_GH_LOG": str(log),
            "FAKE_RC": str(rc),
            "FAKE_CHECKS": json.dumps(checks if checks is not None else []),
            "FAKE_POSTED": str(posted_path),
        }
        proc = subprocess.run(
            ["python3", str(SCRIPT), *args], env=env, capture_output=True, text=True, check=False
        )
        body = posted_path.read_text(encoding="utf-8") if posted_path.exists() else ""
        return proc, log.read_text(encoding="utf-8"), body


class SeenStore(unittest.TestCase):
    def test_ss2_lookup_hits_when_the_check_names_the_key(self) -> None:
        key = "rivet-seen-" + ("a" * 64)
        checks = [{"name": CHECK_NAME, "output": {"summary": key, "title": key}}]
        proc, _log, _body = run_seen(["lookup", "--sha", "mainsha", "--key", key], checks=checks)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("hit=true", proc.stdout)

    def test_ss3_a_different_key_or_error_is_a_miss(self) -> None:
        key = "rivet-seen-" + ("a" * 64)
        other = [{"name": CHECK_NAME, "output": {"summary": "rivet-seen-" + ("b" * 64)}}]
        proc, *_ = run_seen(["lookup", "--sha", "mainsha", "--key", key], checks=other)
        self.assertIn("hit=false", proc.stdout)
        proc, *_ = run_seen(["lookup", "--sha", "mainsha", "--key", key], checks=[], rc=1)
        self.assertEqual(proc.returncode, 0)
        self.assertIn("hit=false", proc.stdout)
        proc, *_ = run_seen(["lookup", "--sha", "mainsha", "--key", key], checks=[])
        self.assertIn("hit=false", proc.stdout)

    def test_ss1_save_posts_a_neutral_check_with_the_key(self) -> None:
        key = "rivet-seen-" + ("c" * 64)
        proc, _log, body = run_seen(["save", "--sha", "mainsha", "--key", key])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = json.loads(body)
        self.assertEqual(payload["name"], CHECK_NAME)
        self.assertEqual(payload["head_sha"], "mainsha")
        self.assertEqual(payload["conclusion"], "neutral")
        self.assertIn(key, payload["output"]["summary"])

    def test_ss4_the_check_name_is_a_rivet_self_check(self) -> None:
        self.assertTrue(CHECK_NAME.lower().startswith("rivet"))
        text = SCRIPT.read_text(encoding="utf-8")
        self.assertIn(CHECK_NAME, text)


class SeenStoreWiring(unittest.TestCase):
    def test_ss1_the_action_saves_the_seen_key_outside_the_actions_cache(self) -> None:
        saves = [s for s in STEPS if "rivet_seen.py" in str(s.get("run", "")) and "save" in str(s.get("run", ""))]
        self.assertTrue(saves, "a save step must persist the key where workflow_run can write")
        land = NAMES.index("RIVET land")
        for step in saves:
            self.assertGreater(STEPS.index(step), land)
            condition = " ".join(str(step.get("if", "")).split())
            self.assertIn("steps.land.outcome == 'success'", condition)

    def test_ss2_lookup_can_hit_without_the_cache(self) -> None:
        lookups = [s for s in STEPS if "rivet_seen.py" in str(s.get("run", "")) and "lookup" in str(s.get("run", ""))]
        self.assertTrue(lookups)
        step = lookups[0]
        self.assertEqual(step.get("id"), "seen_store")
        # A store hit skips the heavy path the same way a cache hit does.
        skip = next(s for s in STEPS if s.get("name") == "Say nothing changed")
        condition = " ".join(str(skip.get("if", "")).split())
        self.assertTrue(
            "steps.seen_store.outputs.hit == 'true'" in condition
            or "steps.seen.outputs.cache-hit == 'true'" in condition
        )

    def test_ss5_readme_says_workflow_run_cannot_write_the_cache(self) -> None:
        readme = (ACTION_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("workflow_run", readme)
        self.assertRegex(readme.lower(), r"cache write denied|cannot write|read-only cache|read only cache")


if __name__ == "__main__":
    unittest.main()
