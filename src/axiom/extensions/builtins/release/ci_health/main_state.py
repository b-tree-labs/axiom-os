# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""One line about the tip of the default branch (#2344).

``main @ sha: green | red | running 41 min | no conclusive run``

``main_state`` is pure: it takes the branch's workflow runs, the jobs of the
head's failed run and the annotations of those jobs, and answers for one head
from that head's own runs (the rule of ``head.py``, #1782).

A failed job is read one at a time with ``attempts.read_jobs`` (#2037), so
there is one definition of "the infrastructure killed it": exit 137, a lost
or shut-down runner, or a job the platform timed out. Such a job produced no
test result. A run that failed only that way says nothing about the commit, so
the head is ``no conclusive run`` and the line says why; it is never red. A
real failure beside a killed job is red, and only the real one is "failing".

Red names the pull request that started the red spell, read from the first
red commit's message, as ``main_watch`` does for its incident.

``read_main_state`` is the one place that reads a forge for this. It asks for
jobs and annotations only when the head's own run failed, and it never raises:
a forge that cannot be read is ``unknown`` and claims nothing.

Not here: re-running a killed job, cancelling a stuck run, and the revert
offer. Those act; this only says.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from axiom.extensions.builtins.release import attempts
from axiom.extensions.builtins.release.ci_health.client import CIClient, CIClientError
from axiom.extensions.builtins.release.ci_health.config import CIHealthConfig
from axiom.extensions.builtins.release.ci_health.detect import RED as _RED_RUN
from axiom.extensions.builtins.release.ci_health.runs import Run, parse_runs
from axiom.extensions.builtins.release.lander.decisions import pull_number_from_subject

GREEN = "green"
RED = "red"
RUNNING = "running"
NO_CONCLUSIVE_RUN = "no conclusive run"
UNKNOWN = "unknown"

#: What a failed job was.
FAILURE = "failure"
INFRASTRUCTURE = "infrastructure"

#: Job conclusions that are read. A cancelled job follows from another job's
#: failure or from a newer push, and is not a finding of its own.
_READ = frozenset({"failure", "timed_out", "startup_failure", "action_required"})


@dataclass(frozen=True)
class JobFinding:
    name: str
    kind: str
    detail: str = ""


@dataclass(frozen=True)
class MainState:
    branch: str
    sha: str
    state: str
    age_minutes: int = 0
    run_id: int = 0
    run_url: str = ""
    findings: tuple[JobFinding, ...] = ()
    #: The pull request of the first red commit of the spell, 0 when not found.
    introduced_by: int = 0
    first_red_sha: str = ""
    reason: str = ""

    @property
    def failing(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.findings if f.kind == FAILURE)

    @property
    def killed(self) -> tuple[str, ...]:
        return tuple(f.name for f in self.findings if f.kind == INFRASTRUCTURE)

    def line(self) -> str:
        where = f"{self.branch} @ {self.sha[:7] or '?'}"
        if self.state == RUNNING:
            return f"{where}: running {self.age_minutes} min"
        if self.state == RED:
            parts = ["red; failing: " + (", ".join(self.failing) or "checks not named in the run")]
            if self.killed:
                parts.append("killed by infrastructure: " + ", ".join(self.killed))
            if self.introduced_by:
                parts.append(f"red since #{self.introduced_by} ({self.first_red_sha[:7]})")
            elif self.first_red_sha and self.first_red_sha != self.sha:
                parts.append(f"red since {self.first_red_sha[:7]}")
            return f"{where}: " + "; ".join(parts)
        if self.state == NO_CONCLUSIVE_RUN and self.killed:
            return f"{where}: {self.state} ({', '.join(self.killed)} killed by infrastructure, not a code failure)"
        if self.state == UNKNOWN:
            return f"{where}: unknown; {self.reason or 'the forge could not be read'}"
        return f"{where}: {self.state}"

    def to_dict(self) -> dict:
        return {**asdict(self), "failing": list(self.failing), "killed": list(self.killed), "line": self.line()}


def classify_job(job: Mapping, notes: Sequence[str] = ()) -> JobFinding:
    """A failed job is ``infrastructure`` when it produced no test result, else ``failure``."""
    reading = attempts.read_jobs(lambda _job: "", [dict(job)], notes=lambda _job: list(notes))
    kind = INFRASTRUCTURE if reading.kind == attempts.NO_RESULT else FAILURE
    return JobFinding(str(job.get("name") or "a job"), kind, reading.detail)


def _spell_start(runs: Sequence[Run], red: Run) -> Run:
    """The oldest run of the unbroken red spell that ends at ``red``."""
    first = red
    older = [r for r in runs if r.status == "completed" and r.created_at < red.created_at]
    for run in sorted(older, key=lambda r: r.created_at, reverse=True):
        if run.conclusion == "success":
            break
        if run.conclusion in _RED_RUN:
            first = run
    return first


def main_state(
    runs: Sequence[Run],
    jobs: Mapping[int, Sequence[Mapping]] | None = None,
    notes: Mapping[int, Sequence[str]] | None = None,
    *,
    sha: str,
    now: datetime,
    branch: str = "main",
) -> MainState:
    """The state of ``sha`` from its own runs. ``jobs`` is by run id, ``notes`` by job id."""
    jobs, notes = jobs or {}, notes or {}
    own = sorted((r for r in runs if r.head_sha == sha), key=lambda r: (r.created_at, r.run_attempt), reverse=True)
    for run in own:
        at = {"run_id": run.id, "run_url": run.url}
        if run.active:
            age = max(int(round((now - run.started_at).total_seconds() / 60.0)), 0)
            return MainState(branch, sha, RUNNING, age_minutes=age, **at)
        if run.status != "completed":
            continue
        if run.conclusion == "success":
            return MainState(branch, sha, GREEN, **at)
        if run.conclusion not in _RED_RUN:
            continue  # cancelled, skipped, neutral: no result of its own
        findings = tuple(
            classify_job(job, notes.get(int(job.get("id") or 0), ()))
            for job in jobs.get(run.id, ())
            if str(job.get("conclusion") or "").lower() in _READ
        )
        if findings and all(f.kind == INFRASTRUCTURE for f in findings):
            return MainState(branch, sha, NO_CONCLUSIVE_RUN, findings=findings, **at)
        first = _spell_start(runs, run)
        return MainState(
            branch, sha, RED, findings=findings, introduced_by=pull_number_from_subject(first.message), first_red_sha=first.head_sha, **at
        )
    return MainState(branch, sha, NO_CONCLUSIVE_RUN)


def read_main_state(client: CIClient, config: CIHealthConfig, repo: str, *, now: datetime | None = None) -> MainState:
    """Read the forge and answer for the default branch's current head. Never raises."""
    now = now or datetime.now(UTC)
    branch = config.default_branch
    try:
        rows = client.workflow_runs(repo, config.main_workflow, branch, per_page=config.main_runs_read)
        sha = client.branch_head(repo, branch)
    except CIClientError as exc:
        return MainState(branch, "", UNKNOWN, reason=f"the forge could not be read: {exc}")
    if not sha:
        return MainState(branch, "", UNKNOWN, reason="no head found")
    runs = parse_runs(rows, repo, now=now)
    first = main_state(runs, sha=sha, now=now, branch=branch)
    if first.state != RED:
        return first
    jobs: dict[int, list[dict]] = {}
    notes: dict[int, list[str]] = {}
    annotations = getattr(client, "annotations", None)
    try:
        jobs[first.run_id] = [job for job in client.jobs(repo, first.run_id) if isinstance(job, dict)]
    except CIClientError:
        return first
    for job in jobs[first.run_id]:
        job_id = int(job.get("id") or 0)
        if annotations is None or str(job.get("conclusion") or "").lower() not in _READ:
            continue
        try:
            notes[job_id] = [str(note) for note in annotations(repo, job_id)]
        except CIClientError:
            notes[job_id] = []
    return main_state(runs, jobs, notes, sha=sha, now=now, branch=branch)
