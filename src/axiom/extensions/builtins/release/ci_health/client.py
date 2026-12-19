# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The forge reads and the few writes CI-health needs, behind one seam.

Every detector takes a ``CIClient``. Tests hand in fixture responses and no
network is touched. ``GhClient`` is the real one: plain ``gh api`` reads, and
``cancel_run``, ``rerun_failed``, ``draft_revert`` and the incident calls as its
only writes.

Billing reads use ``/organizations/<org>/settings/billing/usage``. The older
``/orgs/<org>/settings/billing/actions`` answers 410 and is not called.
"""

from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Callable
from typing import Any, Protocol
from urllib.parse import quote


class CIClientError(RuntimeError):
    """A read failed. The caller reports it and does not guess."""


class CIClient(Protocol):
    def get(self, path: str) -> Any:
        """One forge API path, parsed. Raises ``CIClientError`` when the answer is not JSON."""
        return self._json([path])

    def billing_usage(self, org: str, year: int, month: int) -> list[dict]: ...

    def budgets(self, org: str) -> list[dict]: ...

    def runs(self, repo: str, *, created_since: str, max_pages: int = 10) -> list[dict]: ...

    def jobs(self, repo: str, run_id: int) -> list[dict]: ...

    def job_log(self, repo: str, job_id: int) -> str: ...

    def attempt_jobs(self, repo: str, run_id: int, attempt: int) -> list[dict]: ...

    def annotations(self, repo: str, job_id: int) -> list[str]: ...

    def is_ancestor(self, repo: str, older_sha: str, newer_sha: str) -> bool: ...

    def branch_protection(self, repo: str, branch: str) -> dict | None: ...

    def branch_rules(self, repo: str, branch: str) -> list[dict]: ...

    def cancel_run(self, repo: str, run_id: int) -> None: ...

    def merged_pulls(self, repo: str, *, since: str, base: str) -> list[dict]: ...

    def pull_files(self, repo: str, number: int) -> list[str]: ...

    def draft_revert(self, node_id: str, title: str, body: str) -> str: ...

    def workflow_runs(self, repo: str, workflow: str, branch: str, *, per_page: int = 30) -> list[dict]: ...

    def branch_head(self, repo: str, branch: str) -> str: ...

    def workflow_files(self, repo: str, ref: str) -> dict[str, str]: ...

    def open_issues(self, repo: str, label: str) -> list[dict]: ...

    def create_issue(self, repo: str, title: str, body: str, *, labels, assignees) -> dict: ...

    def edit_issue(self, repo: str, number: int, *, body: str) -> None: ...

    def comment_issue(self, repo: str, number: int, body: str) -> None: ...

    def close_issue(self, repo: str, number: int) -> None: ...

    def commit_files(self, repo: str, sha: str) -> list[str]: ...

    def issue_comments(self, repo: str, number: int) -> list[dict]: ...

    def tags(self, repo: str) -> list[str]: ...

    def rerun_failed(self, repo: str, run_id: int) -> None: ...

    def commit(self, repo: str, sha: str) -> dict: ...

    def commits_between(self, repo: str, base: str, head: str) -> list[dict]: ...


Runner = Any  # callable(list[str]) -> str


#: A job log is several megabytes; its download gets longer than a JSON read.
_LOG_TIMEOUT = 180
#: Pauses before each further read of a job log that is not there yet or came back empty.
LOG_RETRY_PAUSES = (15.0, 30.0)


#: ``gh api`` refuses a response that carries terminal escape sequences unless it is told to
#: allow them, and every job log carries them: the runner colours each command it echoes.
ALLOW_ESCAPES = "--allow-escape-sequences"


def read_log(run: Callable[[list[str]], str], path: str) -> str:
    """One read of a raw log at ``path`` through ``run`` (``gh api`` arguments in, text out).

    The path stays the first argument. A ``gh`` too old to know the flag is asked again without it.
    This is the one place a job log is asked for: the client and the fixer both read through it.
    """
    try:
        return run([path, ALLOW_ESCAPES])
    except Exception as exc:  # noqa: BLE001 - each caller's runner has its own error type
        if "unknown flag" not in str(exc):
            raise
    return run([path])


def _default_runner(args: list[str]) -> str:
    try:
        done = subprocess.run(
            ["gh", "api", *args],
            capture_output=True,
            text=True,
            timeout=_LOG_TIMEOUT if args and str(args[0]).endswith("/logs") else 60,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise CIClientError(f"gh api {args[0] if args else ''}: {exc}") from exc
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip().splitlines()
        raise CIClientError(f"gh api {args[0] if args else ''}: {detail[-1] if detail else done.returncode}")
    return done.stdout


class GhClient:
    """``gh api`` reads, plus ``cancel_run``, ``draft_revert`` and incident writes.

    ``draft_revert`` opens a draft pull request. Nothing here merges anything.
    """

    def __init__(self, runner: Runner | None = None, sleep: Callable[[float], None] | None = None) -> None:
        self._run = runner or _default_runner
        self._sleep = sleep or time.sleep

    def _json(self, args: list[str]) -> Any:
        raw = self._run(args)
        try:
            return json.loads(raw or "null")
        except json.JSONDecodeError as exc:
            raise CIClientError(f"gh api {args[0]}: not JSON") from exc

    def billing_usage(self, org: str, year: int, month: int) -> list[dict]:
        data = self._json([f"/organizations/{org}/settings/billing/usage?year={year}&month={month}"])
        items = data.get("usageItems") if isinstance(data, dict) else None
        return [item for item in items or [] if isinstance(item, dict)]

    def budgets(self, org: str) -> list[dict]:
        try:
            data = self._json([f"/organizations/{org}/settings/billing/budgets"])
        except CIClientError:
            return []
        rows = data.get("budgets") if isinstance(data, dict) else None
        return [row for row in rows or [] if isinstance(row, dict)]

    def runs(self, repo: str, *, created_since: str, max_pages: int = 10) -> list[dict]:
        rows: list[dict] = []
        for page in range(1, max_pages + 1):
            data = self._json(
                [f"repos/{repo}/actions/runs?per_page=100&page={page}&created=%3E%3D{created_since}"]
            )
            batch = data.get("workflow_runs") if isinstance(data, dict) else None
            if not batch:
                break
            rows.extend(row for row in batch if isinstance(row, dict))
            if len(batch) < 100:
                break
        return rows

    def jobs(self, repo: str, run_id: int) -> list[dict]:
        data = self._json([f"repos/{repo}/actions/runs/{int(run_id)}/jobs?per_page=100"])
        rows = data.get("jobs") if isinstance(data, dict) else None
        return [row for row in rows or [] if isinstance(row, dict)]

    def attempt_jobs(self, repo: str, run_id: int, attempt: int) -> list[dict]:
        """The jobs of one attempt of a run (``jobs`` reads only the latest)."""
        data = self._json([f"repos/{repo}/actions/runs/{int(run_id)}/attempts/{int(attempt)}/jobs?per_page=100"])
        rows = data.get("jobs") if isinstance(data, dict) else None
        return [row for row in rows or [] if isinstance(row, dict)]

    def annotations(self, repo: str, job_id: int) -> list[str]:
        """The messages a job's check run carries, where the platform says why it ended."""
        try:
            data = self._json([f"repos/{repo}/check-runs/{int(job_id)}/annotations"])
        except CIClientError:
            return []
        return [str(row.get("message") or "") for row in data if isinstance(row, dict)] if isinstance(data, list) else []

    def read_job_log(self, repo: str, job_id: int) -> str:
        """A job's log, or the reason it could not be read.

        A log that is not there yet, or came back empty, is read again after a pause. When the
        last read failed, its error is raised, so the caller can say why there is no log.
        """
        failed: CIClientError | None = None
        for pause in (0.0, *LOG_RETRY_PAUSES):
            if pause:
                self._sleep(pause)
            try:
                text = read_log(self._run, f"repos/{repo}/actions/jobs/{int(job_id)}/logs")
            except CIClientError as exc:
                failed = exc
                continue
            failed = None
            if (text or "").strip():
                return text
        if failed is not None:
            raise failed
        return ""

    def job_log(self, repo: str, job_id: int) -> str:
        """A job's log; an empty string when there is none or it could not be read."""
        try:
            return self.read_job_log(repo, job_id)
        except CIClientError:
            return ""

    def is_ancestor(self, repo: str, older_sha: str, newer_sha: str) -> bool:
        try:
            data = self._json([f"repos/{repo}/compare/{older_sha}...{newer_sha}"])
        except CIClientError:
            return False
        return isinstance(data, dict) and data.get("status") in {"ahead", "identical"}

    def branch_protection(self, repo: str, branch: str) -> dict | None:
        try:
            data = self._json([f"repos/{repo}/branches/{branch}/protection"])
        except CIClientError:
            return None
        return data if isinstance(data, dict) else None

    def branch_rules(self, repo: str, branch: str) -> list[dict]:
        try:
            data = self._json([f"repos/{repo}/rules/branches/{branch}"])
        except CIClientError:
            return []
        return [row for row in data or [] if isinstance(row, dict)] if isinstance(data, list) else []

    def cancel_run(self, repo: str, run_id: int) -> None:
        self._run(["-X", "POST", f"repos/{repo}/actions/runs/{int(run_id)}/cancel"])

    def merged_pulls(self, repo: str, *, since: str, base: str) -> list[dict]:
        """Pull requests merged into ``base`` since the ``since`` date, newest first."""
        rows: list[dict] = []
        for page in range(1, 11):
            data = self._json(
                [f"repos/{repo}/pulls?state=closed&base={base}&sort=updated&direction=desc&per_page=100&page={page}"]
            )
            if not isinstance(data, list) or not data:
                break
            rows.extend(r for r in data if isinstance(r, dict) and r.get("merged_at"))
            if len(data) < 100 or str(data[-1].get("updated_at") or "")[:10] < since:
                break
        return [r for r in rows if str(r.get("merged_at"))[:10] >= since]

    def pull_files(self, repo: str, number: int) -> list[str]:
        names: list[str] = []
        for page in range(1, 11):
            data = self._json([f"repos/{repo}/pulls/{int(number)}/files?per_page=100&page={page}"])
            if not isinstance(data, list) or not data:
                break
            names.extend(str(r.get("filename") or "") for r in data if isinstance(r, dict))
            if len(data) < 100:
                break
        return [n for n in names if n]

    def workflow_runs(self, repo: str, workflow: str, branch: str, *, per_page: int = 30) -> list[dict]:
        """The newest runs of one workflow file on one branch."""
        data = self._json(
            [f"repos/{repo}/actions/workflows/{workflow}/runs?branch={quote(branch)}&per_page={int(per_page)}"]
        )
        rows = data.get("workflow_runs") if isinstance(data, dict) else None
        return [row for row in rows or [] if isinstance(row, dict)]

    def branch_head(self, repo: str, branch: str) -> str:
        data = self._json([f"repos/{repo}/branches/{quote(branch)}"])
        commit = data.get("commit") if isinstance(data, dict) else None
        return str(commit.get("sha") or "") if isinstance(commit, dict) else ""

    def workflow_files(self, repo: str, ref: str) -> dict[str, str]:
        """Workflow file names and text at ``ref``, read from the forge."""
        rows = self._json([f"repos/{repo}/contents/.github/workflows?ref={quote(ref)}"])
        out: dict[str, str] = {}
        for row in rows if isinstance(rows, list) else []:
            name = str(row.get("name") or "") if isinstance(row, dict) else ""
            if name.endswith((".yml", ".yaml")):
                out[name] = self._run(
                    [f"repos/{repo}/contents/{row['path']}?ref={quote(ref)}", "-H", "Accept: application/vnd.github.raw+json"]
                )
        return out

    def open_issues(self, repo: str, label: str) -> list[dict]:
        data = self._json([f"repos/{repo}/issues?state=open&labels={quote(label)}&per_page=100"])
        return [r for r in data or [] if isinstance(r, dict) and "pull_request" not in r] if isinstance(data, list) else []

    def create_issue(self, repo: str, title: str, body: str, *, labels, assignees) -> dict:
        args = ["-X", "POST", f"repos/{repo}/issues", "-f", f"title={title}", "-f", f"body={body}"]
        args += [item for label in labels for item in ("-f", f"labels[]={label}")]
        args += [item for login in assignees for item in ("-f", f"assignees[]={login}")]
        data = self._json(args)
        return data if isinstance(data, dict) else {}

    def edit_issue(self, repo: str, number: int, *, body: str) -> None:
        self._run(["-X", "PATCH", f"repos/{repo}/issues/{int(number)}", "-f", f"body={body}"])

    def comment_issue(self, repo: str, number: int, body: str) -> None:
        self._run(["-X", "POST", f"repos/{repo}/issues/{int(number)}/comments", "-f", f"body={body}"])

    def close_issue(self, repo: str, number: int) -> None:
        self._run(["-X", "PATCH", f"repos/{repo}/issues/{int(number)}", "-f", "state=closed"])

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        """An issue's comments, oldest first: who wrote each (login and type), when, and the text."""
        rows: list[dict] = []
        for page in range(1, 6):
            data = self._json([f"repos/{repo}/issues/{int(number)}/comments?per_page=100&page={page}"])
            batch = [r for r in data or [] if isinstance(r, dict)] if isinstance(data, list) else []
            rows.extend(batch)
            if len(batch) < 100:
                break
        return rows

    def tags(self, repo: str) -> list[str]:
        """Names of the repository's version tags (``v*``)."""
        names: list[str] = []
        for page in range(1, 11):
            data = self._json([f"repos/{repo}/git/matching-refs/tags/v?per_page=100&page={page}"])
            batch = [r for r in data or [] if isinstance(r, dict)] if isinstance(data, list) else []
            names.extend(str(r.get("ref") or "").removeprefix("refs/tags/") for r in batch)
            if len(batch) < 100:
                break
        return [n for n in names if n]

    def commit_files(self, repo: str, sha: str) -> list[str]:
        """The paths one commit changed. For a merge commit, the merge's diff against its first parent."""
        data = self._json([f"repos/{repo}/commits/{quote(sha)}"])
        rows = data.get("files") if isinstance(data, dict) else None
        return [str(r.get("filename") or "") for r in rows or [] if isinstance(r, dict) and r.get("filename")]

    def rerun_failed(self, repo: str, run_id: int) -> None:
        """Re-run only the failed jobs of one run. The one write the flake classifier makes to Actions."""
        self._run(["-X", "POST", f"repos/{repo}/actions/runs/{int(run_id)}/rerun-failed-jobs"])

    @staticmethod
    def _commit_row(row: dict) -> dict:
        commit = row.get("commit") if isinstance(row.get("commit"), dict) else {}
        author = row.get("author") if isinstance(row.get("author"), dict) else {}
        return {
            "sha": str(row.get("sha") or ""),
            "message": str((commit or {}).get("message") or ""),
            "author_login": str((author or {}).get("login") or ""),
            "parents": [str(p.get("sha") or "") for p in row.get("parents") or [] if isinstance(p, dict)],
        }

    def commit(self, repo: str, sha: str) -> dict:
        """One commit: sha, message, the author's forge login (empty when unlinked), parents."""
        data = self._json([f"repos/{repo}/commits/{quote(sha)}"])
        if not isinstance(data, dict) or not data.get("sha"):
            raise CIClientError(f"commit {sha[:10]}: not found")
        return self._commit_row(data)

    def commits_between(self, repo: str, base: str, head: str) -> list[dict]:
        """Commits reachable from ``head`` and not from ``base``, oldest first (at most 250)."""
        data = self._json([f"repos/{repo}/compare/{quote(base)}...{quote(head)}"])
        rows = data.get("commits") if isinstance(data, dict) else None
        return [self._commit_row(r) for r in rows or [] if isinstance(r, dict)]

    def draft_revert(self, node_id: str, title: str, body: str) -> str:
        """Open a draft revert pull request. Returns its URL."""
        query = (
            "mutation($id:ID!,$title:String!,$body:String!){revertPullRequest("
            "input:{pullRequestId:$id,title:$title,body:$body,draft:true})"
            "{revertPullRequest{url}}}"
        )
        data = self._json(["graphql", "-f", f"query={query}", "-f", f"id={node_id}", "-f", f"title={title}", "-f", f"body={body}"])
        try:
            return str(data["data"]["revertPullRequest"]["revertPullRequest"]["url"])
        except (KeyError, TypeError) as exc:
            raise CIClientError("gh api graphql: revert not created") from exc
