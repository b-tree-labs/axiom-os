"""Keep an urgent fix moving when a repository's own machines are down (#3034).

A repository can send its heavy jobs to its own machines. They stay there: while the machines
are in trouble, whatever runs them retries and repairs, and ordinary work waits. The one
exception is an urgent pull request, and only when the machines are completely down:

* **Down** means that a job has waited for one longer than ``own_runner_down_minutes`` and that
  no job ran on one, or started on one, in that time. A busy or slow machine is not down.
* RIVET then writes the urgent branch into the repository variable ``CI_HOSTED_REFS`` and starts
  the stuck runs again. The workflows read that list in ``runs-on``, and a rerun reads it fresh,
  so those runs go to GitHub's machines. Batches built meanwhile hold urgent ones only.
* When a job starts on one of the machines again, or nothing waits for them, the list is emptied.

Anything that cannot be read counts as "not down": an unknown never spends money.
"""

from __future__ import annotations

import re
import time
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta

VARIABLE = "CI_HOSTED_REFS"
_RUNS = "[.workflow_runs[] | {id, branch: .head_branch, sha: .head_sha}]"
_JOBS = "[.jobs[] | {status, labels, created_at, started_at, runner: .runner_name}]"
#: How long a cancelled run may take to end before its rerun is left to the next pass.
_CANCEL_SECONDS = 30
#: A branch name that could break the list is never written to it.
_SAFE_REF = re.compile(r"[\w./+-]+")


def listed(text: str) -> set[str]:
    return {ref for ref in text.split("|") if ref}


def _when(text: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


class OwnMachines:
    """One landing pass's view of them. Off unless ``own_runner_label`` is set."""

    def __init__(self, queue) -> None:
        self.q = queue
        self.sleep = time.sleep
        self.label = queue.cfg.own_runner_label.lower()
        self.refs: set[str] | None = None
        #: Runs with a job that waits for a machine: (run, branch, commit).
        self.stuck: list[tuple[str, str, str]] = []
        self.said = ""
        self._down: bool | None = None
        self._unsure = False

    @property
    def _acts(self) -> bool:
        return bool(self.label) and self.q.writes and {"merge", "rerun"} <= self.q.allowed

    # ---- are they down?

    def _own_jobs(self, run_id: object) -> list[Mapping]:
        jobs = self.q._json(["api", f"repos/{self.q.repo}/actions/runs/{run_id}/jobs?per_page=100", "--jq", _JOBS])
        if not isinstance(jobs, list):
            raise LookupError("its jobs could not be read")
        return [j for j in jobs if self.label in {str(x).lower() for x in j.get("labels") or []}]

    def _runs(self, status: str, size: int) -> list[Mapping]:
        runs = self.q._json(
            ["api", f"repos/{self.q.repo}/actions/runs?status={status}&per_page={size}", "--jq", _RUNS])
        if not isinstance(runs, list):
            raise LookupError("the runs could not be read")
        return runs

    def down(self) -> bool:
        if self._down is None:
            try:
                self._down = self._look()
            except LookupError as exc:
                print(f"::warning::RIVET cannot tell whether the repository's own machines work: {exc}")
                self._down, self._unsure = False, True
        return self._down

    def _look(self) -> bool:
        limit = timedelta(minutes=self.q.cfg.own_runner_down_minutes)
        oldest = timedelta(0)

        def works(job: Mapping) -> bool:
            started = _when(job.get("started_at"))
            return job.get("status") == "in_progress" or bool(
                job.get("status") == "completed" and job.get("runner") and started and self.q.now - started < limit)

        for run in [*self._runs("queued", 50), *self._runs("in_progress", 50)]:
            waits = False
            for job in self._own_jobs(run["id"]):
                if works(job):
                    return False
                created = _when(job.get("created_at"))
                if job.get("status") == "queued" and created:
                    waits, oldest = True, max(oldest, self.q.now - created)
            if waits:
                self.stuck.append((str(run["id"]), str(run.get("branch") or ""), str(run.get("sha") or "")))
        if oldest < limit:
            return False
        # A job that started and ended inside the window is in no active run.
        if any(works(job) for run in self._runs("completed", 20) for job in self._own_jobs(run["id"])):
            return False
        self.said = (f"a job has waited {int(oldest.total_seconds() // 60)} minutes for one of this repository's "
                     "own machines, and none has started a job in that time")
        return True

    # ---- the list

    def _read(self) -> set[str] | None:
        if self.refs is None:
            good, out = self.q._gh(
                ["api", f"repos/{self.q.repo}/actions/variables/{VARIABLE}", "--jq", ".value"])
            if good:
                self.refs = listed(out.strip())
            elif "404" in out:
                self.refs = set()
        return self.refs

    def _write(self, refs: set[str]) -> bool:
        value = f"|{'|'.join(sorted(refs))}|" if refs else "|"
        path = f"repos/{self.q.repo}/actions/variables"
        good, out = self.q._gh(["api", "-X", "PATCH", f"{path}/{VARIABLE}", "-f", f"value={value}"])
        if not good and "404" in out:
            good, out = self.q._gh(["api", "-X", "POST", path, "-f", f"name={VARIABLE}", "-f", f"value={value}"])
        if good:
            self.refs = refs
        else:
            self.said += (f". RIVET could not change {VARIABLE}, so urgent fixes wait too: give its GitHub App "
                          "the repository permission \"Variables: write\"")
            print(f"::error::{self.said} ({out.strip()[:160]})")
        return good

    def allow(self, refs: Iterable[str]) -> bool:
        """Let these branches use GitHub's machines. True when the list holds them."""
        refs = {ref for ref in refs if _SAFE_REF.fullmatch(ref)}
        now = self._read()
        if now is not None and refs <= now:
            return True
        return bool(refs) and self._write((now or set()) | refs)

    # ---- the pass

    def _urgent(self) -> dict[str, str]:
        """Branch and commit of each urgent one that is being tested, alone or in a batch."""
        found = {
            str(row.get("headRefName") or ""): str(row.get("headRefOid") or "")
            for number, row in self.q.rows.items()
            if number in self.q.checking and self.q.urgent(number) and not row.get("isCrossRepository")}
        batch = self.q.batch.testing
        if batch is not None and any(self.q.urgent(n) for n in self.q.batch.under_way()):
            found[batch.ref] = batch.tip
        return {ref: sha for ref, sha in found.items() if ref and sha}

    def relieve(self) -> None:
        """Before the merges: move what is urgent and stuck, or end the exception."""
        if not self._acts:
            return
        urgent = self._urgent()
        if not urgent and not self._read():
            return
        if not self.down():
            if self._read() and not self._unsure:
                self._write(set())
                print("the repository's own machines work again; nothing goes to GitHub's machines now")
            return
        print(f"::warning::{self.said}")
        stuck = [(run, ref) for run, ref, sha in self.stuck if urgent.get(ref) == sha]
        if stuck and self.allow(ref for _, ref in stuck):
            for run, ref in stuck:
                self._again(run, ref)

    def _again(self, run: str, ref: str) -> None:
        api = f"repos/{self.q.repo}/actions/runs/{run}"
        self.q._gh(["api", "-X", "POST", f"{api}/cancel"])
        for _ in range(0, _CANCEL_SECONDS, 3):
            good, out = self.q._gh(["api", api, "--jq", ".status"])
            if good and out.strip() == "completed":
                break
            self.sleep(3)
        good, out = self.q._gh(["api", "-X", "POST", f"{api}/rerun"])
        self.q._reran.add(run)
        print(f"{ref}: run {run} starts again on GitHub's machines" if good
              else f"::warning::{ref}: run {run} could not be started again: {out.strip()[:160]}")

    def only_urgent(self, urgent: Iterable[int]) -> bool:
        """A new batch with these urgent ones should hold nothing else and go to GitHub's machines."""
        return self._acts and bool(set(urgent)) and self.down()

    def notice(self) -> str:
        if not self._down:
            return ""
        return f"**This repository's own machines are down:** {self.said}. Urgent fixes use GitHub's machines; the rest waits."
