"""Caller pattern, landed outputs, and consolidated checks for cheap CI.

Acceptance:
  EF-1 The example caller folds landing events into one concurrency group so a
       burst of workflow_run completions does not start one billed runner per
       check. pull_request reports stay per pull request.
  EF-2 The example lists one combined workflow under workflow_run when CI is
       consolidated, and says not to list every short check workflow.
  EF-3 The action exposes landed and landed-count outputs, written from the
       lander record, so a deploy listener can skip when nothing reached main.
  EF-4 A deploy-after-land example exists and does not start a deploy job when
       the lander landed nothing. Prefer on: push to main when merges use the
       RIVET App.
  EF-5 land-checks matches a single combined job name the same way it matches
       the old per-job names.
  EF-6 The install step skips pip when the pinned axiom-os-lm is already present.
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ACTION_DIR = Path(__file__).resolve().parents[1]
ACTION = yaml.safe_load((ACTION_DIR / "action.yml").read_text(encoding="utf-8"))
EXAMPLE = yaml.safe_load((ACTION_DIR / "caller-example.yml").read_text(encoding="utf-8"))
EXAMPLE_TEXT = (ACTION_DIR / "caller-example.yml").read_text(encoding="utf-8")
README = (ACTION_DIR / "README.md").read_text(encoding="utf-8")
STEPS = ACTION["runs"]["steps"]

sys.path.insert(0, str(ACTION_DIR / "scripts"))
from rivet_queue import counts, load_queue_config, verdict, check_rows  # noqa: E402


class CallerPattern(unittest.TestCase):
    def test_ef1_landing_events_share_one_concurrency_group(self) -> None:
        group = str(EXAMPLE["concurrency"]["group"])
        self.assertNotIn(
            "github.event_name }}-${{",
            group.replace(" ", ""),
            "including event_name splits workflow_run from the land group",
        )
        self.assertIn("pull_request", group)
        # Landing events (schedule, workflow_run, dispatch) collapse together.
        self.assertRegex(group, r"rivet-land|rivet-lander|'land'|\"land\"")

    def test_ef1_pull_request_runs_still_cancel_in_progress(self) -> None:
        cancel = str(EXAMPLE["concurrency"]["cancel-in-progress"])
        self.assertIn("pull_request", cancel)

    def test_ef2_the_example_recommends_one_combined_workflow_run(self) -> None:
        self.assertIn("workflow_run", EXAMPLE_TEXT)
        lowered = EXAMPLE_TEXT.lower() + README.lower()
        self.assertTrue(
            "combined" in lowered or "consolidated" in lowered,
            "docs must name the consolidated-check caller pattern",
        )
        self.assertRegex(
            EXAMPLE_TEXT + README,
            r'workflows:\s*\["CI"\]|workflows: \["CI"\]|one workflow',
        )

    def test_ef2_the_job_skips_a_skipped_workflow_run_without_a_runner(self) -> None:
        condition = " ".join(str(EXAMPLE["jobs"]["rivet"]["if"]).split())
        self.assertIn("workflow_run", condition)
        self.assertIn("skipped", condition)


class LandedOutputs(unittest.TestCase):
    def test_ef3_the_action_declares_landed_outputs(self) -> None:
        outputs = ACTION.get("outputs") or {}
        self.assertIn("landed", outputs)
        self.assertIn("landed-count", outputs)

    def test_ef3_outputs_are_written_from_the_lander_record(self) -> None:
        land = next(s for s in STEPS if s.get("name") == "RIVET land")
        run = land["run"]
        self.assertIn("landed", run)
        self.assertIn("rivet_landed.py", run)

    def test_ef3_a_record_with_no_landed_outcome_counts_zero(self) -> None:
        from rivet_landed import landed_from_record

        self.assertEqual(landed_from_record({"outcomes": [{"number": 1, "status": "held"}]}), [])
        self.assertEqual(
            landed_from_record({"outcomes": [{"number": 2, "status": "landed"}, {"number": 3, "status": "landed"}]}),
            [2, 3],
        )
        self.assertEqual(landed_from_record(None), [])
        self.assertEqual(landed_from_record("not-json"), [])


class DeployExample(unittest.TestCase):
    def test_ef4_a_deploy_example_skips_when_nothing_landed(self) -> None:
        path = ACTION_DIR / "deploy-after-land.example.yml"
        self.assertTrue(path.is_file(), "deploy-after-land.example.yml")
        text = path.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        self.assertIn("push", data[True])
        self.assertIn("main", data[True]["push"]["branches"])
        self.assertIn("rivet-landed", text)
        self.assertRegex(text.lower(), r"nothing landed|landed-count|count.*=.*0")
        self.assertIn("RIVET App", text + README)


class CombinedChecks(unittest.TestCase):
    def test_ef5_one_combined_job_name_in_land_checks_is_enough(self) -> None:
        cfg = load_queue_config({}, {"RIVET_LAND_CHECKS": "PR checks"}, flaky=())
        self.assertTrue(counts("PR checks", (), cfg))
        self.assertFalse(counts("Lint", (), cfg), "old per-job names stop counting once land-checks names the combined job")
        rows = check_rows([
            {
                "__typename": "CheckRun",
                "name": "PR checks",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-12-18T10:00:00Z",
                "detailsUrl": "https://github.com/octo/widgets/actions/runs/1/job/1",
            }
        ])
        found = verdict(rows, (), cfg, lambda _: 1)
        self.assertEqual(found.state, "green")

    def test_ef5_required_combined_check_counts_even_with_empty_land_checks(self) -> None:
        cfg = load_queue_config({}, {}, flaky=())
        self.assertTrue(counts("PR checks", ("PR checks",), cfg))


class InstallSkip(unittest.TestCase):
    def test_ef6_install_skips_pip_when_the_pin_is_already_importable(self) -> None:
        step = next(s for s in STEPS if s.get("name") == "Install axiom-os-lm")
        run = step["run"]
        self.assertIn("axiom-os-lm", run)
        self.assertRegex(run, r"already|importlib.metadata|version\(")

    def test_the_install_does_not_byte_compile(self) -> None:
        step = next(s for s in STEPS if s.get("name") == "Install axiom-os-lm")
        self.assertIn("pip install --disable-pip-version-check --no-compile", step["run"])

    def test_pip_installs_it_when_uv_cannot(self) -> None:
        run = next(s for s in STEPS if s.get("name") == "Install axiom-os-lm")["run"]
        self.assertRegex(run, r"uv pip install [^\n]*; \} \|\|\n\s*python -m pip install [^\n]*axiom-os-lm")


class LandedHelperFile(unittest.TestCase):
    def test_ef3_helper_reads_the_record_file(self) -> None:
        from rivet_landed import write_outputs

        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / "lander.txt"
            out = Path(tmp) / "out"
            record.write_text(json.dumps({"outcomes": [{"number": 9, "status": "landed"}]}), encoding="utf-8")
            out.write_text("", encoding="utf-8")
            write_outputs(record, out)
            text = out.read_text(encoding="utf-8")
            self.assertIn("landed=true", text)
            self.assertIn("landed-count=1", text)
            artifact = Path(tmp) / "rivet-landed.json"
            self.assertTrue(artifact.is_file() or "rivet-landed" in text)


if __name__ == "__main__":
    unittest.main()
