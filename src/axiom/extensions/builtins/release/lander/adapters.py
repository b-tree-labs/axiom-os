# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Forge and CI adapters.

GitHub is implemented with the ``gh`` CLI. The token stays in the host
environment (``GH_TOKEN`` or ``GITHUB_TOKEN``); it is never placed on
the command line. GitLab is a stub: merge trains are named and not wired.
A CI adapter reports observed suite minutes; it does not start runs.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Protocol

from axiom.extensions.builtins.release.actions_spend import learn_suite_minutes
from axiom.extensions.builtins.release.lander import stacks
from axiom.extensions.builtins.release.lander.checks import (
    LAND_ON_REQUIRED,
    NOT_RUN,
    SUCCESS,
    active_runs,
    check_verdict,
    ci_never_ran,
    deciding_checks,
    is_self_check,
    latest_runs,
    read_required,
    reported_names,
    split_failing,
    tests_never_started,
)
from axiom.extensions.builtins.release.lander.model import (
    FailingCheck,
    OpenPull,
    commits_from,
    parse_time,
)
from axiom.extensions.builtins.release.lander.reviews import review_fields
from axiom.extensions.builtins.release.lander.status import advisory_status, refuse_status_post
from axiom.extensions.builtins.release.lander.tickets import TicketRouter

_LIST_FIELDS = ",".join(
    (
        "number",
        "title",
        "headRefName",
        "headRefOid",
        "baseRefName",
        "author",
        "labels",
        "updatedAt",
        "createdAt",
        "isDraft",
        "mergeable",
        "mergeStateStatus",
        "url",
        "body",
        "additions",
        "deletions",
        "isCrossRepository",
        "autoMergeRequest",
    )
)

_REOPENED = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
    "pullRequest(number:$number){timelineItems(last:5,itemTypes:[REOPENED_EVENT]){"
    "nodes{... on ReopenedEvent{createdAt}}}}}}"
)


#: The last ready-for-review event of a pull request: the run that counts as evidence is one
#: that started after it (``checks.check_verdict``). Only that event type is asked for, and
#: only ``ReadyForReviewEvent`` nodes are read from the answer.
_READY = (
    "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){"
    "pullRequest(number:$number){timelineItems(last:5,itemTypes:[READY_FOR_REVIEW_EVENT]){"
    "nodes{__typename ... on ReadyForReviewEvent{createdAt}}}}}}"
)


def ready_time(raw: object) -> datetime | None:
    """The newest ``ReadyForReviewEvent`` time in a GraphQL answer; None when there is none.

    Raises ``ValueError`` when the answer is not the shape the query asks for.
    """
    try:
        nodes = raw["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"]  # type: ignore[index]
    except (KeyError, TypeError) as exc:
        raise ValueError("timeline answer has no nodes") from exc
    if not isinstance(nodes, list):
        raise ValueError("timeline nodes are not a list")
    times = [
        parse_time(node["createdAt"])
        for node in nodes
        if isinstance(node, dict) and node.get("__typename") == "ReadyForReviewEvent" and node.get("createdAt")
    ]
    return max(times) if times else None


class ForgeUnavailable(RuntimeError):
    """The forge could not be read, or the adapter is only a stub."""


class Forge(Protocol):
    name: str

    def list_open(self, repo: str) -> list[OpenPull]:
        """Open pull requests. Raises ForgeUnavailable when it cannot."""

    def suite_samples(self, repo: str) -> list[int]:
        """Observed suite durations in minutes. Empty when unknown."""


class CIAdapter(Protocol):
    name: str

    def suite_minutes(self, repo: str) -> int:
        """A single suite cost for ``repo``."""


def _label_names(raw: object) -> tuple[str, ...]:
    names: list[str] = []
    if not isinstance(raw, list):
        return ()
    for item in raw:
        if isinstance(item, str):
            names.append(item)
        elif isinstance(item, dict) and item.get("name"):
            names.append(str(item["name"]))
    return tuple(names)


def _author(raw: object) -> str:
    if isinstance(raw, dict):
        return str(raw.get("login") or "")
    return str(raw or "")


def _files(raw: object) -> tuple[str, ...]:
    paths: list[str] = []
    if not isinstance(raw, list):
        return ()
    for item in raw:
        if isinstance(item, str):
            paths.append(item)
        elif isinstance(item, dict):
            path = item.get("path") or item.get("filename")
            if path:
                paths.append(str(path))
    return tuple(sorted(set(paths)))


def _mergeable(raw: object) -> bool | None:
    if isinstance(raw, bool) or raw is None:
        return raw
    token = str(raw).upper()
    return {"MERGEABLE": True, "CONFLICTING": False}.get(token)


_FAILED = {
    "FAILURE",
    "TIMED_OUT",
    "ACTION_REQUIRED",
    "STARTUP_FAILURE",
    "ERROR",
}
#: Cancelled is kept on the failing-check list so a cancelled-only head can be
#: refreshed, but it is not a failure of the change.
_CANCELLED = {"CANCELLED"}


def awaiting_approval(rows: object) -> tuple[str, ...]:
    """Workflow runs on a head that wait for a person's approval (``action_required``), by name.

    Such a run finished without running anything: the forge holds it until somebody with
    write access approves it in the Actions tab. RIVET's own runs are left out.
    """
    if not isinstance(rows, list):
        return ()
    names: list[str] = []
    for row in rows:
        if not isinstance(row, dict) or is_self_check(row):
            continue
        if str(row.get("conclusion") or "").lower() == "action_required":
            name = str(row.get("name") or row.get("workflowName") or "a workflow")
            if name not in names:
                names.append(name)
    return tuple(names)


def gate_rollup(items: object, required: tuple[str, ...] = ()) -> object:
    """The rollup rows that decide landing: the required checks, or every check but RIVET's own.

    A required check that has not reported yet becomes a pending row, so a
    partial rollup never reads as green.
    """
    if not isinstance(items, list):
        return items
    rows = [item for item in items if isinstance(item, dict) and not is_self_check(item)]
    if not required:
        return rows
    wanted = set(required)
    kept = [item for item in rows if str(item.get("name") or item.get("context") or "") in wanted]
    seen = {str(item.get("name") or item.get("context") or "") for item in kept}
    kept.extend({"name": name, "status": "PENDING"} for name in sorted(wanted - seen))
    return kept


def failing_checks_from_rollup(items: object) -> tuple[FailingCheck, ...]:
    """Names and log URLs of failing checks. Empty when the rollup has none."""
    if not isinstance(items, list):
        return ()
    found: list[FailingCheck] = []
    for item in latest_runs(items):
        if not isinstance(item, dict):
            continue
        conclusion = str(item.get("conclusion") or item.get("state") or "").upper()
        if conclusion not in _FAILED and conclusion not in _CANCELLED:
            continue
        name = str(item.get("name") or item.get("context") or "")
        if not name:
            continue
        url = str(item.get("detailsUrl") or item.get("targetUrl") or item.get("url") or "")
        found.append(FailingCheck(name, url, conclusion, str(item.get("completedAt") or "")))
    return tuple(found)


def checks_from_rollup(items: object) -> str:
    """Reduce a check rollup to passing, failing, pending, or unknown."""
    if not isinstance(items, list) or not items:
        return "unknown"
    states: list[str] = []
    for item in latest_runs(items):
        if not isinstance(item, dict):
            continue
        conclusion = str(item.get("conclusion") or item.get("state") or "").upper()
        status = str(item.get("status") or "").upper()
        if status in {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING"} or conclusion in {
            "PENDING",
            "QUEUED",
        }:
            states.append("pending")
        elif conclusion in {
            "FAILURE",
            "TIMED_OUT",
            "ACTION_REQUIRED",
            "STARTUP_FAILURE",
            "ERROR",
        }:
            states.append("failing")
        elif conclusion == "CANCELLED":
            # No result: not a failure, and not a pass. A deciding cancelled
            # check stays pending until a later run reports.
            states.append("pending")
        elif conclusion in {"SUCCESS", "NEUTRAL", "SKIPPED"}:
            states.append("passing")
        else:
            states.append("unknown")
    if any(state == "failing" for state in states):
        return "failing"
    if any(state == "pending" for state in states):
        return "pending"
    if states and all(state == "passing" for state in states):
        return "passing"
    return "unknown"


def parse_pr(
    row: dict[str, Any],
    *,
    self_landers: tuple[str, ...] = (),
    required: tuple[str, ...] = (),
    evidence_for: tuple[str, ...] | None = None,
) -> OpenPull:
    """One ``gh`` JSON object, plus optional ``files`` and a rollup.

    ``required`` names the base branch's required checks. When given, only
    those decide ``checks``. RIVET's own checks never do. ``evidence_for`` is
    ``check_verdict``'s: which of them owe a run since the last ready event.
    """
    rollup = gate_rollup(row.get("statusCheckRollup"), required)
    checks = row.get("checks")
    if not isinstance(checks, str) or not checks:
        checks = checks_from_rollup(rollup)
    pull = OpenPull(
        number=int(row["number"]),
        title=str(row.get("title") or ""),
        head_sha=str(row.get("headRefOid") or row.get("head_sha") or ""),
        head_ref=str(row.get("headRefName") or row.get("head_ref") or ""),
        base_ref=str(row.get("baseRefName") or row.get("base_ref") or "main"),
        author=_author(row.get("author")),
        labels=_label_names(row.get("labels")),
        files=_files(row.get("files")),
        updated_at=parse_time(row.get("updatedAt") or row.get("updated_at")),
        created_at=parse_time(row.get("createdAt") or row.get("created_at")),
        draft=bool(row.get("isDraft") or row.get("draft") or False),
        mergeable=_mergeable(row.get("mergeable")),
        checks=checks,
        ci_attempts=int(row.get("ci_attempts") or 0),
        additions=int(row.get("additions") or 0),
        deletions=int(row.get("deletions") or 0),
        url=str(row.get("url") or ""),
        body=str(row.get("body") or ""),
        failure_log=str(row.get("failure_log") or ""),
        author_model=str(row.get("author_model") or ""),
        merge_state=str(row.get("mergeStateStatus") or row.get("merge_state") or "").upper(),
        is_fork=bool(row.get("isCrossRepository") or row.get("is_fork") or False),
        auto_merge=bool(row.get("autoMergeRequest") or row.get("auto_merge") or False),
        failing_checks=failing_checks_from_rollup(rollup)
        or tuple(
            FailingCheck(str(item.get("name") or ""), str(item.get("log_url") or ""))
            for item in row.get("failing_checks") or []
            if isinstance(item, dict) and item.get("name")
        ),
        commits=commits_from(row.get("commits")),
    )
    pull = _with_evidence(pull, row, required, evidence_for)
    if pull.checks == "pending" and isinstance(row.get("statusCheckRollup"), list):
        running = check_verdict(row.get("statusCheckRollup"), required)
        pull = replace(pull, pending_checks=tuple(running.pending) + tuple(running.missing))
    pending, changes = review_fields(row, self_landers=self_landers)
    if row.get("pending_human_reviewers"):
        pending = tuple(str(item) for item in row["pending_human_reviewers"])
    if row.get("changes_requested_by"):
        changes = tuple(str(item) for item in row["changes_requested_by"])
    return replace(pull, pending_human_reviewers=pending, changes_requested_by=changes)


def _with_evidence(
    pull: OpenPull, row: dict[str, Any], required: tuple[str, ...], evidence_for: tuple[str, ...] | None = None
) -> OpenPull:
    """Judge the head's checks by evidence (#2410, #2354): a required check counts only with a
    run that started after the pull request was last marked ready. ``readyForReviewAt`` is
    that time (absent or None: never a draft); ``readyRead`` false means it could not be read.
    A row that names its own ``checks`` is left alone, as is an empty rollup."""
    rollup = row.get("statusCheckRollup")
    if isinstance(row.get("checks"), str) and row.get("checks"):
        return pull
    if not isinstance(rollup, list) or not rollup or pull.checks == "failing":
        return pull
    raw_ready = row.get("readyForReviewAt")
    ready_at = parse_time(raw_ready) if raw_ready else None
    verdict = check_verdict(
        rollup,
        required,
        ready_at=ready_at,
        ready_known=row.get("readyRead", True) is not False,
        draft=pull.draft,
        labels=pull.labels,
        evidence_for=evidence_for,
    )
    if verdict.not_run:
        return replace(
            pull,
            checks=NOT_RUN,
            tests_not_run=verdict.not_run,
            tests_not_run_cause=verdict.not_run_cause,
            ready_at=ready_at,
        )
    if verdict.unreadable and pull.checks == "passing":
        return replace(pull, checks="unknown", ready_at=None)
    return replace(pull, ready_at=ready_at)


def minutes_between(started: object, updated: object) -> int | None:
    if not isinstance(started, str) or not isinstance(updated, str):
        return None
    try:
        start = parse_time(started)
        end = parse_time(updated)
    except ValueError:
        return None
    seconds = (end - start).total_seconds()
    if seconds <= 0:
        return None
    return max(1, int(round(seconds / 60)))


def suite_minutes_from_runs(rows: object) -> list[int]:
    """Successful pull-request runs, in minutes, from ``gh run list`` rows."""
    if not isinstance(rows, list):
        return []
    samples: list[int] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("event") or "") not in {"", "pull_request"}:
            continue
        if str(row.get("conclusion") or "").lower() not in {"success", ""}:
            continue
        if str(row.get("status") or "completed").lower() not in {"completed", ""}:
            continue
        minutes = minutes_between(row.get("startedAt"), row.get("updatedAt"))
        if minutes is not None:
            samples.append(minutes)
    return samples


def _redact(text: str) -> str:
    redacted = text
    for name in ("GH_TOKEN", "GITHUB_TOKEN", "GITLAB_TOKEN"):
        secret = os.environ.get(name) or ""
        if secret:
            redacted = redacted.replace(secret, "[redacted]")
    return redacted[:500]


def default_gh(args: list[str]) -> str:
    """Run ``gh``. The token is inherited from the environment, not argv.

    A failure names the command and the forge's own error. The type name
    alone is not enough to see which read was refused.
    """
    shown = " ".join(args)
    try:
        done = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ForgeUnavailable(f"gh {shown} failed: {exc}") from exc
    if done.returncode != 0:
        detail = _redact((done.stderr or done.stdout or "gh failed").strip())
        raise ForgeUnavailable(f"gh {shown} failed: {detail or 'gh failed'}")
    return done.stdout


_DETAIL_FIELDS = "files,statusCheckRollup,reviewRequests,reviews,latestReviews"


def _detail_fields(row: dict[str, Any]) -> str:
    """The detail read for one pull request. A Dependabot one also reads its commits: the
    patch-lockfile rule (``lander.dependabot``) needs their authors and their metadata."""
    branch = str(row.get("headRefName") or "")
    if branch.startswith("dependabot/") or _author(row.get("author")).lower() == "app/dependabot":
        return _DETAIL_FIELDS + ",commits"
    return _DETAIL_FIELDS


class GitHubForge:
    """Read open pull requests and observed Actions minutes. Writes nothing."""

    name = "github"

    def __init__(
        self,
        runner=None,
        *,
        limit: int = 100,
        self_landers: tuple[str, ...] = (),
        ci_grace_s: float = 1800,
        now=None,
        land_on: str = LAND_ON_REQUIRED,
    ) -> None:
        self._runner = runner or default_gh
        self.land_on = land_on
        self.limit = limit
        self.self_landers = tuple(self_landers)
        self.ci_grace_s = ci_grace_s
        self._now = now or (lambda: datetime.now(UTC))

    def list_open(self, repo: str) -> list[OpenPull]:
        raw = self._runner(
            [
                "pr",
                "list",
                "--repo",
                repo,
                "--state",
                "open",
                "--limit",
                str(self.limit),
                "--json",
                _LIST_FIELDS,
            ]
        )
        try:
            rows = json.loads(raw or "[]")
        except json.JSONDecodeError as exc:
            raise ForgeUnavailable("pull request list was not JSON") from exc
        if not isinstance(rows, list):
            raise ForgeUnavailable("pull request list was not a list")
        router = TicketRouter()
        known: dict[str, tuple[str, ...] | None] = {}
        pulls: list[OpenPull] = []
        for row in rows:
            if not isinstance(row, dict) or "number" not in row:
                continue
            detail_raw = self._runner(
                [
                    "pr",
                    "view",
                    str(row["number"]),
                    "--repo",
                    repo,
                    "--json",
                    _detail_fields(row),
                ]
            )
            try:
                detail = json.loads(detail_raw or "{}")
            except json.JSONDecodeError:
                detail = {}
            if isinstance(detail, dict):
                row = {**row, **detail}
            base = str(row.get("baseRefName") or "main")
            if base not in known:
                known[base] = self.required_known(repo, base)
            # The names that decide this head (#2290): the required set, or with it every
            # check the head reports, or (empty) every check when none is known.
            rollup = row.get("statusCheckRollup")
            required = {base: deciding_checks(known[base], self.land_on, reported=reported_names(rollup))}
            verdict = check_verdict(
                row.get("statusCheckRollup"), required[base], labels=_label_names(row.get("labels"))
            )
            if (
                verdict.state == SUCCESS
                and not row.get("isDraft")
                and not isinstance(row.get("checks"), str)
            ):
                # Only a head that would otherwise be green needs the ready event: any other
                # head is not landing, so the read would change nothing.
                row = {**row, **self._ready_fields(repo, int(row["number"]))}
            # None or empty: which checks are required is not known, so every check owes a run.
            pull = parse_pr(
                row, self_landers=self.self_landers, required=required[base], evidence_for=known[base] or None
            )
            split = split_failing(rollup, known[base], self.land_on)
            pull = replace(pull, failing_advisory=split.advisory, checks_basis=split.basis)
            if not isinstance(row.get("checks"), str):
                if verdict.seen == 0:
                    pull = self._never_ran(repo, pull, verdict)
                elif pull.checks == NOT_RUN and not pull.draft:
                    judged = check_verdict(
                        row.get("statusCheckRollup"),
                        required[base],
                        ready_at=pull.ready_at,
                        labels=pull.labels,
                        evidence_for=known[base] or None,
                    )
                    pull = self._never_ran(repo, pull, judged)
            pulls.append(replace(pull, ticket_ids=router.ids_for(pull)))
        return stacks.annotate(repo, pulls, self._runner)

    def _ready_fields(self, repo: str, number: int) -> dict[str, Any]:
        """``readyForReviewAt`` for one pull request, or ``readyRead: False`` when unreadable."""
        owner, _, name = repo.partition("/")
        try:
            raw = json.loads(
                self._runner(
                    [
                        "api",
                        "graphql",
                        "-f",
                        f"query={_READY}",
                        "-f",
                        f"owner={owner}",
                        "-f",
                        f"name={name}",
                        "-F",
                        f"number={int(number)}",
                    ]
                )
            )
            when = ready_time(raw)
        except Exception:  # noqa: BLE001 - an unreadable time is "unknown", never green
            return {"readyRead": False}
        return {"readyForReviewAt": when.isoformat() if when else None}

    def _never_ran(self, repo: str, pull: OpenPull, verdict) -> OpenPull:
        """Mark a head no workflow run will report on. Three reads, only when nothing reported.

        The head's age is counted from the later of its commit time and the pull
        request's creation: the forge keeps no push time, and the later of the two
        is the earliest the head could have reached the pull request. A fact that
        cannot be read leaves the pull request as it was.
        """
        if not pull.head_sha:
            return pull
        try:
            runs = json.loads(
                self._runner(["api", f"repos/{repo}/actions/runs?head_sha={pull.head_sha}&per_page=100"])
            )
            commit = json.loads(self._runner(["api", f"repos/{repo}/commits/{pull.head_sha}"]))
            head_at = max(parse_time(commit["commit"]["committer"]["date"]), pull.created_at)
        except Exception:  # noqa: BLE001 - unreadable facts are not evidence
            return pull
        rows = runs.get("workflow_runs") if isinstance(runs, dict) else None
        # The run that counts could not have started before the head, nor before it was marked ready.
        since = head_at if pull.ready_at is None else max(head_at, pull.ready_at)
        now = self._now()
        running = active_runs(rows)
        stuck = ci_never_ran(
            verdict, active_runs=running, head_age_s=(now - head_at).total_seconds(), grace_s=self.ci_grace_s
        ) or tests_never_started(
            verdict, active_runs=running, since_age_s=(now - since).total_seconds(), grace_s=self.ci_grace_s
        )
        if not stuck:
            if pull.checks == NOT_RUN and running:
                # A run for this head is queued or in progress (a job behind `needs:` has no row
                # yet): the check is waiting for its run, which is not the same as not run.
                return replace(
                    pull,
                    checks="pending",
                    waiting_for_run=pull.tests_not_run or verdict.not_run or verdict.missing,
                    tests_not_run=(),
                    tests_not_run_cause="",
                )
            return pull
        return replace(
            pull,
            ci_never_ran=True,
            missing_checks=verdict.missing or verdict.not_run,
            ci_start_spent=self._reopened_since(repo, pull.number, since),
            runs_awaiting_approval=awaiting_approval(rows),
        )

    def _reopened_since(self, repo: str, number: int, since: datetime) -> bool:
        """True when the pull request was reopened after ``since``: the one start is spent."""
        owner, _, name = repo.partition("/")
        try:
            raw = self._runner(
                [
                    "api",
                    "graphql",
                    "-f",
                    f"query={_REOPENED}",
                    "-f",
                    f"owner={owner}",
                    "-f",
                    f"name={name}",
                    "-F",
                    f"number={int(number)}",
                ]
            )
            nodes = json.loads(raw)["data"]["repository"]["pullRequest"]["timelineItems"]["nodes"]
            return any(parse_time(node["createdAt"]) > since for node in nodes if isinstance(node, dict))
        except Exception:  # noqa: BLE001 - unreadable: the local record still counts
            return False

    def required_known(self, repo: str, base: str) -> tuple[str, ...] | None:
        """The base branch's required checks; empty when it declares none, None when unreadable."""
        return read_required(lambda path: json.loads(self._runner(["api", path]) or "null"), repo, base)

    def suite_samples(self, repo: str) -> list[int]:
        raw = self._runner(
            [
                "run",
                "list",
                "--repo",
                repo,
                "--limit",
                "30",
                "--json",
                "status,conclusion,startedAt,updatedAt,event",
            ]
        )
        try:
            rows = json.loads(raw or "[]")
        except json.JSONDecodeError:
            return []
        return suite_minutes_from_runs(rows)

    def post_status(self, repo: str, sha: str, batch_key: str, members: list[int]) -> None:
        """Build the advisory payload, then refuse to post it."""
        del repo, sha
        refuse_status_post(advisory_status(batch_key, members))


class GitLabForge:
    """Stub. GitLab merge trains and pipeline status are not wired.

    The class exists so a config file can name ``gitlab`` and fail with
    a documented reason instead of a missing import. Secrets would come
    from ``GITLAB_TOKEN`` in the host environment, the same way GitHub
    reads ``GH_TOKEN``. Nothing here reads that variable.
    """

    name = "gitlab"

    def list_open(self, repo: str) -> list[OpenPull]:
        raise ForgeUnavailable(
            "GitLab forge adapter is a stub. Merge trains are not wired. "
            f"Use forge='github' to read {repo}, or pass pull requests in memory."
        )

    def suite_samples(self, repo: str) -> list[int]:
        raise ForgeUnavailable(
            "GitLab CI adapter is a stub. Pipeline minutes are not read."
        )

    def post_status(self, repo: str, sha: str, batch_key: str, members: list[int]) -> None:
        del repo, sha
        refuse_status_post(advisory_status(batch_key, members))


class StaticCI:
    """A suite cost the caller already learned or configured."""

    name = "static"

    def __init__(self, minutes: int) -> None:
        self._minutes = minutes

    def suite_minutes(self, repo: str) -> int:
        del repo
        return learn_suite_minutes([self._minutes])
