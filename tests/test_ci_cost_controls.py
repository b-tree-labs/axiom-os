# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""CI spends its minutes on purpose.

These checks lock the cost controls in the workflows: one interpreter on the
pull-request and main path, the others on a nightly that fails loudly, a venv
cache that is allowed to survive, and a chart workflow that cannot run forever
or pile superseded pull requests on top of each other.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"

VENV_KEY = "hashFiles('**/pyproject.toml', '**/uv.lock', '**/poetry.lock', '**/Pipfile.lock')"


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def _runs(job: dict) -> str:
    return "\n".join(step.get("run", "") for step in job.get("steps", []) if isinstance(step, dict))


def test_pull_requests_and_main_run_only_python_313():
    workflow = _load("ci.yml")
    matrix = workflow["jobs"]["unit-tests"]["strategy"]["matrix"]["python-version"]
    assert matrix == ["3.13"]
    text = (WORKFLOWS / "ci.yml").read_text()
    assert '["3.11","3.12","3.13"]' not in text
    assert "preflight-deps" not in workflow["jobs"]


def test_main_always_finishes_a_run_and_only_pull_requests_cancel():
    """Main keeps one group, so a burst of merges queues one run behind the one in progress
    and GitHub keeps only the newest pending. Nothing already running on main is cancelled:
    with cancel-in-progress true, eleven merges in a row left no verdict at all."""
    concurrency = _load("ci.yml")["concurrency"]
    assert "'main'" in concurrency["group"]
    assert "github.ref" in concurrency["group"]
    # A queue branch is cancelled only by a newer push to the same branch (#2399); main never.
    assert concurrency["cancel-in-progress"] == (
        "${{ github.event_name == 'pull_request' || startsWith(github.ref, 'refs/heads/rivet-queue/') }}"
    )


def test_the_unit_job_waits_for_lint_and_smoke():
    workflow = _load("ci.yml")
    unit = workflow["jobs"]["unit-tests"]
    assert {"smoke", "lint"} <= set(unit["needs"])
    # A job-level skip would report success to branch protection and Smoke is not
    # a required check, so the gate is a failing first step, not an `if:`.
    assert "needs.smoke.result" not in unit["if"]
    gate = next(
        step for step in unit["steps"] if step.get("name") == "Stop when Smoke or Lint failed"
    )
    assert "needs.smoke.result != 'success'" in gate["if"]
    assert "needs.lint.result != 'success'" in gate["if"]


def test_a_push_to_main_skips_the_suite_when_the_merge_queue_already_tested_the_tree():
    gate = _load("ci.yml")["jobs"]["tag-already-green"]
    assert "refs/heads/main" in gate["if"]
    check = _runs(gate)
    assert "event=merge_group" in check
    assert "tree_id" in check


def test_older_interpreters_run_weekly_and_on_demand_with_a_failure_signal():
    # PyYAML 1.1 reads the workflow key `on` as boolean true, so the trigger
    # block is checked from the file text.
    text = (WORKFLOWS / "ci-python-compat.yml").read_text()
    assert "schedule:" in text
    assert "workflow_dispatch:" in text
    assert 'cron: "17 7 * * 1"' in text
    workflow = _load("ci-python-compat.yml")
    assert workflow["jobs"]["unit-tests"]["strategy"]["fail-fast"] is False
    signal = workflow["jobs"]["signal"]
    assert "needs.unit-tests.result != 'success'" in signal["if"]
    text = (WORKFLOWS / "ci-python-compat.yml").read_text()
    assert "::error" in text
    assert "issues.create" in text
    assert "3.11,3.12" in text


def test_a_tag_of_a_commit_already_green_on_main_skips_the_suite_and_still_builds():
    workflow = _load("ci.yml")
    gate = workflow["jobs"]["tag-already-green"]
    assert "refs/tags/v" in gate["if"]
    check = _runs(gate)
    assert "actions/workflows/ci.yml/runs" in check
    assert "git rev-parse HEAD" in check
    build_if = workflow["jobs"]["build"]["if"]
    assert "tag-already-green.outputs.skip == 'true'" in build_if
    unit_if = workflow["jobs"]["unit-tests"]["if"]
    assert "tag-already-green.outputs.skip != 'true'" in unit_if


def test_venv_cache_survives_a_hit_and_is_keyed_on_every_project_file():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = yaml.safe_load(path.read_text())
        for job_name, job in workflow.get("jobs", {}).items():
            for step in job.get("steps", []) or []:
                if not isinstance(step, dict):
                    continue
                with_ = step.get("with") or {}
                if (
                    step.get("uses", "").startswith("actions/cache")
                    and with_.get("path") == ".venv"
                ):
                    key = with_["key"]
                    assert VENV_KEY in key, f"{path.name} {job_name} cache key is {key}"
                    # A venv built on a self-hosted runner holds scripts with that machine's
                    # interpreter path; restored on a hosted runner they fail to execute.
                    # ci-python-compat.yml is hosted-only, so it cannot restore a foreign venv.
                    assert path.name != "ci.yml" or "runner.environment" in key, (
                        f"{path.name} {job_name} venv key is shared across hosted and self-hosted runners"
                    )
                    assert "restore-keys" not in with_, (
                        f"{path.name} {job_name} restores a stale venv"
                    )
                run = step.get("run") or ""
                if "python -m venv --clear" in run:
                    assert "if ! .venv/bin/python" in run, (
                        f"{path.name} {job_name} clears a restored venv unconditionally"
                    )


def test_the_blast_radius_map_prefers_this_commit_then_the_newest_older_map():
    """Selection compares file contents, so an older map is a real diff.

    The exact key is still the base sha. A miss falls back to the newest
    ``testmon-sha-<os>-3.13-`` map, then to a map saved under the previous
    ``testmon-<os>-3.13-`` key, so a pull request does not wait out a main
    run and does not throw away maps already in the cache. A pull request
    still must not save: the key is immutable, and the first one to write
    would store its own tree under the base sha.
    """
    steps = [
        step
        for step in _load("ci.yml")["jobs"]["unit-tests"]["steps"]
        if isinstance(step, dict) and (step.get("with") or {}).get("path") == ".testmondata"
    ]
    assert steps, "the unit job no longer keeps a blast-radius map"
    for step in steps:
        with_ = step["with"]
        assert "testmon-sha-" in with_["key"]
        uses = step.get("uses") or ""
        if uses.startswith("actions/cache/save"):
            assert "restore-keys" not in with_, step.get("name")
            assert "pull_request" in (step.get("if") or "")
            assert "github.sha" in with_["key"]
        else:
            assert "base.sha" in with_["key"]
            fallback = with_.get("restore-keys") or ""
            assert "testmon-sha-${{ runner.os }}-3.13-" in fallback
            assert "testmon-${{ runner.os }}-3.13-" in fallback


def test_pull_requests_force_testmon_selection_and_parallelize_a_large_set():
    """``addopts`` includes ``-m``. Testmon deactivates selection when a mark
    expression is set, so ``pytest --testmon`` collects the whole suite and
    the cap sends every pull request through the full run. ``--testmon-forceselect``
    keeps the marker and the selection. Zero collected tests is a blast
    radius of zero. A large selection uses the same worker count as the full
    suite; a small one passes ``-n 0``, which runs in-process.
    """
    run = _runs(_load("ci.yml")["jobs"]["unit-tests"])
    assert "--testmon --testmon-forceselect --collect-only" in run
    assert "scripts/testmon_blast_radius.py --align .testmondata" in run
    assert "scripts/testmon_blast_radius.py" in run
    assert "-ge 32" in run
    assert '.venv/bin/pytest -n "$blast_workers" --testmon --testmon-forceselect' in run
    assert '.venv/bin/pytest -n "$workers" --testmon-noselect' in run


def test_unit_workers_track_cpus_instead_of_the_physical_default():
    run = _runs(_load("ci.yml")["jobs"]["unit-tests"])
    assert "sched_getaffinity" in run
    assert '.venv/bin/pytest -n "$workers"' in run


def test_node_chart_cancels_superseded_pull_requests_and_times_out():
    workflow = _load("node-chart.yml")
    assert (
        workflow["concurrency"]["cancel-in-progress"]
        == "${{ github.event_name == 'pull_request' }}"
    )
    assert "github.ref" in workflow["concurrency"]["group"]
    for name, job in workflow["jobs"].items():
        assert isinstance(job.get("timeout-minutes"), int), name
        assert job["timeout-minutes"] >= 15, name
    assert workflow["jobs"]["chain"]["timeout-minutes"] >= 60
    assert workflow["jobs"]["zero-gap"]["timeout-minutes"] >= 60


def test_adr_numbers_are_checked_on_docs_only_pull_requests():
    """A docs-only pull request short-circuits Unit Tests, so an ADR-only
    change never ran the numbering tests and could claim a number main
    already holds (main went red on a second ADR-167 on 2026-10-10). Lint is
    required and has no docs-only gate, so the check lives there."""
    workflow = _load("ci.yml")
    lint = workflow["jobs"]["lint"]
    assert "if" not in lint
    assert "changes" not in (lint.get("needs") or [])
    adr_steps = [
        step
        for step in lint["steps"]
        if isinstance(step, dict) and "lint_adr_numbers.py" in (step.get("run") or "")
    ]
    assert len(adr_steps) == 1
    step = adr_steps[0]
    assert "if" not in step
    run = step["run"]
    assert "python scripts/lint_adr_numbers.py\n" in run
    assert "tests/test_adr_numbering.py" in run
    assert "tests/test_lint_adr_numbers.py" in run
    assert lint["name"] == "Lint"


GCP_JOBS = {
    "ci.yml": [
        "smoke",
        "unit-shards",
        "unit-tests",
        "integration-tests",
        "install-path-tests",
        "migration-tests",
        "container-smoke",
    ],
    "semgrep.yml": ["semgrep"],
    "node-chart.yml": ["chain", "zero-gap", "archive", "zero-gap-serving", "zero-gap-overlap"],
}
HOSTED_JOBS = {
    # Under a minute each, so a machine of our own would cost more in starting than in running.
    "ci.yml": ["lint", "changes", "tag-already-green"],
    "loop-guards.yml": ["guards"],
    "ci-full-label.yml": ["restart"],
    "node-chart.yml": ["lint", "changes"],
}


def test_heavy_jobs_route_to_the_gcp_runners_only_by_variable_and_never_for_a_fork():
    """The heavy jobs run on the ephemeral GCP runners (b-tree-labs/ci-runners)
    only when the repository variable CI_RUNNER is `gcp`, and a pull request
    whose head repository is not this repository always stays on a
    GitHub-hosted runner. Unset, everything is GitHub-hosted, so the switch is
    a settings change and needs no CI run."""
    for name, jobs in GCP_JOBS.items():
        workflow = _load(name)
        for job in jobs:
            runs_on = workflow["jobs"][job]["runs-on"]
            assert "vars.CI_RUNNER == 'gcp'" in runs_on, (name, job)
            # When our machines are down, RIVET lists an urgent branch and it runs on GitHub's.
            assert "!contains(vars.CI_HOSTED_REFS, format('|{0}|', github.head_ref || github.ref_name))" in runs_on, (name, job)
            assert (
                "github.event.pull_request.head.repo.full_name == github.repository" in runs_on
            ), (name, job)
            assert "btl-gcp" in runs_on and "self-hosted" in runs_on, (name, job)
            assert runs_on.rstrip(" }").endswith("'ubuntu-24.04'"), (name, job)
    for name, jobs in HOSTED_JOBS.items():
        workflow = _load(name)
        for job in jobs:
            hosted = "ubuntu-24.04" if name == "node-chart.yml" else "ubuntu-slim"
            assert workflow["jobs"][job]["runs-on"] == hosted, (name, job)


def test_node_chart_heavy_jobs_skip_pull_requests_that_do_not_touch_the_chart_and_run_nightly():
    workflow = _load("node-chart.yml")
    on = workflow.get("on") or workflow.get(True)
    assert on["schedule"], "the heavy proof runs nightly"
    filter_run = _runs(workflow["jobs"]["changes"])
    assert (
        'heavy=true" >> "$GITHUB_OUTPUT"; exit 0' in filter_run
    )  # non-PR and diff failure fail open
    for job in GCP_JOBS["node-chart.yml"]:
        assert workflow["jobs"][job]["needs"] == ["changes"], job
        assert workflow["jobs"][job]["if"] == "needs.changes.outputs.heavy == 'true'", job


def test_attest_database_tests_cannot_skip_on_ci():
    """The attest suite proves signing and the append-only trigger; both need Postgres.

    Its fixture once probed ``platform_db_url()``, which the root conftest points at a
    refusing address when nobody chose a database, so all 142 tests skipped on CI even with
    the service container up. The fixture must ride ``real_postgres`` (which fails, not
    skips, under CI), carry no skip of its own, and the unit job must keep its service.
    """
    import ast

    conftest = ROOT / "src/axiom/extensions/builtins/attest/tests/conftest.py"
    source = conftest.read_text()
    fixture = next(
        n
        for n in ast.parse(source).body
        if isinstance(n, ast.FunctionDef) and n.name == "attest_db"
    )
    assert "real_postgres" in [a.arg for a in fixture.args.args]
    assert "pytest.skip" not in source and "skipif" not in source, (
        "attest fixtures must not skip: a skipped test cannot fail"
    )
    assert "postgres" in _load("ci.yml")["jobs"]["unit-tests"]["services"]
