#!/usr/bin/env python3
"""RIVET's landing queue: what may land in this pass, in what order, and why not.

The lander (``axiom-os-lm``) decides whether one pull request is clear to land. This module
decides what the repository can take right now, and it is the last word before a merge:

* **Only into the default branch.** A stacked pull request waits for its parent, is
  retargeted to the parent's base once the parent merged (then brought up to date through
  the update-branch API, never a push), or is held when its parent closed unmerged.
* **Main green first.** Main's counted checks running or red means nothing lands; red names
  the failing checks and the first red commit. A cancelled or flaky check on main is rerun
  once first. A pull request labelled ``fixes-main`` may land alone while main is red.
* **Batches.** At most ``batch_size`` pull requests land in one pass, oldest first, back to
  back; the next batch waits for main's run on the new head.
* **The real checks.** The base's required checks and the caller's ``land_checks`` count;
  ``ignore_checks`` and RIVET's own never do. A cancelled or flaky counted check is rerun
  once (run attempt 1) before the pull request is called red.
* **Fresh holds.** Draft and hold labels are read again just before the merge.
* **Proof.** After each merge the merge commit is checked to be on the default branch.
* **A reason everywhere.** Every open pull request RIVET is not landing gets the reason as
  its RIVET check summary and a row in the job summary.

* **Tested together first.** With ``batch_test_checks`` set, a batch is tested with main on a
  ``rivet-queue/`` branch before any of it lands (``rivet_batch``).

Every write here is a rerun, a retarget or an update-branch call, or a ``rivet-queue/`` branch
of the batch test. The one push to a branch somebody works on is a merge of the default branch
into a draft whose conflict is mechanical (``rivet_drafts``). The merge of a pull request stays
the lander's, pinned to the head that passed.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import urllib.parse
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta

import rivet_batch
import rivet_budget
import rivet_dials
import rivet_drafts
import rivet_failures
import rivet_findings
import rivet_migrations
import rivet_own_machines

#: How a queue reason starts, so the wrapper can tell it from the lander's own reasons.
QUEUE_TAG = "queued: "

_SELF = re.compile(r"^\s*rivet\b", re.IGNORECASE)
_PASS = {"SUCCESS", "SKIPPED", "NEUTRAL"}
_INFRA = {"CANCELLED", "TIMED_OUT", "STARTUP_FAILURE", "STALE"}
_PENDING_CONTEXT = {"PENDING", "EXPECTED", ""}

#: A merge GitHub refused because something is still running is a wait, not a failure.
_NOT_YET = (
    re.compile(r"required status checks? .* (is|are) (queued|in progress|expected|pending)", re.I),
    re.compile(r"base branch policy prohibits the merge", re.I),
    re.compile(r"is not mergeable", re.I),
    re.compile(r"head branch was modified", re.I),
)

ROW_FIELDS = ",".join(
    (
        "number",
        "title",
        "url",
        "state",
        "isDraft",
        "baseRefName",
        "headRefName",
        "headRefOid",
        "labels",
        "mergeStateStatus",
        "mergeable",
        "isCrossRepository",
        "statusCheckRollup",
    )
)


#: What GitHub works out for each pull request when asked. Asked for all in one list it times out
#: from about fifty open on (HTTP 504, SoilMetrix 2026-12-30).
_SLOW_FIELDS = {"mergeStateStatus", "mergeable", "statusCheckRollup"}
LIST_FIELDS = ",".join(f for f in ROW_FIELDS.split(",") if f not in _SLOW_FIELDS)


class Unreadable(RuntimeError):
    """The open pull requests could not be read. Nothing may be decided from that."""


# --------------------------------------------------------------------------- config


@dataclass(frozen=True)
class QueueConfig:
    enabled: bool = True
    #: The real code checks, besides the base's required ones. Case-insensitive patterns.
    land_checks: tuple[re.Pattern[str], ...] = ()
    #: Checks that never count, even when required (a deploy smoke, a bot's job).
    ignore_checks: tuple[re.Pattern[str], ...] = ()
    #: Check names whose plain failure may clear on a rerun (``[reminders] rerun_check_names``).
    flaky_checks: tuple[str, ...] = ()
    batch_size: int = 4
    hold_labels: tuple[str, ...] = ("do-not-merge", "hold", "on-hold", "on hold", "hold: owner review")
    fix_main_label: str = "fixes-main"
    #: A green branch behind the default branch, with a base older than this, is updated.
    update_behind_hours: float = 24
    update_per_pass: int = 3
    #: A main head younger than this with no counted run yet is about to start one.
    settle_minutes: float = 5
    #: Look for one cause behind several red pull requests (``rivet_failures``).
    shared_failures: bool = True
    #: A review whose verdict is "fix before merge" holds the landing until the code answers it.
    review_findings: bool = True
    #: The checks that judge a batch before it lands. Empty: no batch test.
    batch_checks: tuple[re.Pattern[str], ...] = ()
    #: A batch whose checks have not appeared after this long is given up.
    batch_start_minutes: float = 15
    #: While others finish their checks, a new batch waits for this many, but never longer than
    #: this after the first was ready. 1, or 0 minutes: it starts as soon as any is ready.
    batch_fill: int = 1
    batch_fill_minutes: float = 0
    #: What ``[dials]`` chose, in words (``rivet_dials``).
    dials: str = ""
    #: Paths whose checks run only on a batch: one pull request alone that changes them is a batch.
    batch_alone_paths: tuple[re.Pattern[str], ...] = ()
    #: The check each of those lines asks for, and its paths. None: any batch check may be meant.
    batch_owed: tuple[tuple[re.Pattern[str] | None, re.Pattern[str]], ...] = ()
    #: A test result still counts after main moved in unrelated files (``rivet_unrelated``):
    #: "parts", "files" (only the files decide), or "" for off.
    land_unrelated: str = "parts"
    #: The most commits main may move by, and the longest a batch is kept that way.
    unrelated_max_commits: int = 50
    unrelated_max_minutes: float = 120
    #: Paths that matter to everything: ``[human_paths]`` and, by parts, ``batch_alone_paths``.
    shared_paths: tuple[re.Pattern[str], ...] = ()
    #: Slow down while the month's CI budget runs out (``rivet_budget``).
    save_budget: bool = True
    budget_warn_pct: float = 80
    budget_stop_pct: float = 97
    budget_batch_min: int = 3
    budget_max_wait_hours: float = 12
    urgent_labels: tuple[str, ...] = ("urgent", "hotfix", "release")
    #: These land when the budget is used up too, but wait their turn like any other.
    budget_exempt_labels: tuple[str, ...] = ()
    #: Of those, the ones tested without company: something is down and the fix is known.
    outage_labels: tuple[str, ...] = ("hotfix",)
    #: The label of the repository's own machines (``rivet_own_machines``). Empty: it has none.
    own_runner_label: str = ""
    #: They are down when a job waited this long and none started. Give them time to recover first.
    own_runner_down_minutes: float = 20
    #: Folders of migration scripts. Empty: ``migrations/versions`` and ``alembic/versions``.
    migration_dirs: tuple[str, ...] = ()
    #: Globs of generated files: a draft's conflict in one takes the default branch's copy.
    generated_paths: tuple[str, ...] = ()


def _compile(items: Iterable[str]) -> tuple[re.Pattern[str], ...]:
    found: list[re.Pattern[str]] = []
    for item in items:
        text = str(item).strip()
        if not text:
            continue
        try:
            found.append(re.compile(text, re.IGNORECASE))
        except re.error:
            found.append(re.compile(re.escape(text), re.IGNORECASE))
    return tuple(found)


def _split(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"[\n,]", text or "") if part.strip()]


def _int(value: object, default: int, *, low: int = 0) -> int:
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if number >= low else default


def _float(value: object, default: float) -> float:
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def _owed_lines(lines: Iterable[str], checks: Iterable[str]) -> list[tuple[str, str]]:
    """``batch_alone_paths`` as (check, paths). A line may start with one of the batch checks and
    ": ". One that starts with another name is most likely a slip: any check may be meant."""
    found: list[tuple[str, str]] = []
    for line in (str(item).strip() for item in lines):
        known = next((c for c in checks if line.lower().startswith(f"{c.lower()}: ")), "")
        name, colon, paths = (known, ": ", line[len(known) + 2:]) if known else line.partition(": ")
        if colon and not known:
            print(f"::warning::batch_alone_paths: {name!r} is not one of batch_test_checks; any of them may be meant")
        found.append((known, (paths if colon else line).strip()))
    return [(check, paths) for check, paths in found if paths]


def _paths_or_all(text: str) -> re.Pattern[str]:
    try:
        return re.compile(text, re.IGNORECASE)
    except re.error:
        return re.compile("")


def _mode(value: object) -> str:
    text = str(value).strip().lower()
    if text in {"parts", "true"}:
        return "parts"
    if text not in {"files", "false", "off"}:
        print(f"::warning::[queue] land_unrelated = {value!r} is not parts, files or false; it is off")
    return "files" if text == "files" else ""


def load_queue_config(
    data: Mapping[str, object], env: Mapping[str, str], *, flaky: tuple[str, ...]
) -> QueueConfig:
    """Defaults, then ``[queue]`` in the config, then the action's inputs (``RIVET_*``)."""
    table = data.get("queue") if isinstance(data, Mapping) else None
    table = table if isinstance(table, Mapping) else {}
    defaults = QueueConfig()
    dialled = rivet_dials.settings(data)
    if dialled is not None:
        defaults = replace(defaults, batch_fill=dialled.batch_fill, batch_fill_minutes=dialled.batch_fill_minutes,
                           budget_warn_pct=dialled.budget_warn_pct, land_unrelated=dialled.land_unrelated)

    def pick(key: str, env_key: str) -> object:
        raw = (env.get(env_key) or "").strip()
        if raw:
            return raw
        return table.get(key)

    def listed(key: str, env_key: str) -> list[str] | None:
        raw = (env.get(env_key) or "").strip()
        if raw:
            return _split(raw)
        value = table.get(key)
        if isinstance(value, list):
            return [str(item) for item in value]
        if isinstance(value, str):
            return _split(value)
        return None

    batch = _int(pick("batch_size", "RIVET_BATCH_SIZE"), defaults.batch_size)
    holds = listed("hold_labels", "RIVET_HOLD_LABELS")
    checks = listed("batch_test_checks", "RIVET_BATCH_TEST_CHECKS") or []
    owed = _owed_lines(listed("batch_alone_paths", "RIVET_BATCH_ALONE_PATHS") or (), checks)
    alone = _compile(paths for _, paths in owed)
    unrelated = _mode(table.get("land_unrelated", defaults.land_unrelated))
    human = data.get("human_paths") if isinstance(data, Mapping) else None
    human = human if isinstance(human, Mapping) else {}
    return QueueConfig(
        enabled=batch > 0 and bool(table.get("enabled", True)),
        land_checks=_compile(listed("land_checks", "RIVET_LAND_CHECKS") or ()),
        ignore_checks=_compile(listed("ignore_checks", "RIVET_IGNORE_CHECKS") or ()),
        flaky_checks=tuple(flaky),
        batch_size=batch if batch > 0 else defaults.batch_size,
        hold_labels=tuple(label.strip() for label in holds) if holds else defaults.hold_labels,
        fix_main_label=str(table.get("fix_main_label") or defaults.fix_main_label),
        update_behind_hours=_float(
            pick("update_behind_hours", "RIVET_UPDATE_BEHIND_HOURS"), defaults.update_behind_hours
        ),
        update_per_pass=_int(table.get("update_per_pass"), defaults.update_per_pass),
        settle_minutes=_float(table.get("settle_minutes"), defaults.settle_minutes),
        shared_failures=bool(table.get("shared_failures", True)),
        review_findings=bool(table.get("review_findings", True)),
        batch_checks=_compile(checks),
        batch_alone_paths=alone,
        batch_owed=tuple((_compile([check])[0] if check else None, _paths_or_all(paths)) for check, paths in owed),
        land_unrelated=unrelated,
        unrelated_max_commits=_int(table.get("unrelated_max_commits"), defaults.unrelated_max_commits, low=1),
        unrelated_max_minutes=_float(table.get("unrelated_max_minutes"), defaults.unrelated_max_minutes),
        shared_paths=(alone if unrelated != "files" else ()) + _compile(p for group in human.values() if isinstance(group, list) for p in group),
        batch_start_minutes=_float(table.get("batch_start_minutes"), defaults.batch_start_minutes),
        batch_fill=_int(table.get("batch_fill"), defaults.batch_fill, low=1),
        batch_fill_minutes=_int(table.get("batch_fill_minutes"), int(defaults.batch_fill_minutes)),
        dials=rivet_dials.line(data),
        save_budget=bool(table.get("save_budget", True)),
        budget_warn_pct=_float(table.get("budget_warn_pct"), defaults.budget_warn_pct),
        budget_stop_pct=_float(table.get("budget_stop_pct"), defaults.budget_stop_pct),
        budget_batch_min=_int(table.get("budget_batch_min"), defaults.budget_batch_min, low=1),
        budget_max_wait_hours=_float(table.get("budget_max_wait_hours"), defaults.budget_max_wait_hours),
        urgent_labels=tuple(listed("urgent_labels", "RIVET_URGENT_LABELS") or defaults.urgent_labels),
        budget_exempt_labels=tuple(listed("budget_exempt_labels", "RIVET_BUDGET_EXEMPT_LABELS") or ()),
        own_runner_label=str(table.get("own_runner_label") or "").strip(),
        own_runner_down_minutes=_float(table.get("own_runner_down_minutes"), defaults.own_runner_down_minutes),
        migration_dirs=tuple(listed("migration_dirs", "RIVET_MIGRATION_DIRS") or ()),
        generated_paths=tuple(listed("generated_paths", "RIVET_GENERATED_PATHS") or ()),
    )


# --------------------------------------------------------------------------- checks


@dataclass(frozen=True)
class CheckRow:
    name: str
    #: pass, pending, fail or infra (cancelled, timed out, failed to start).
    state: str
    conclusion: str
    run_id: str
    started: str
    job_id: str = ""
    workflow: str = ""
    #: Names of steps that failed inside this job. Empty when unread or none failed.
    failed_steps: tuple[str, ...] = ()


def _run_id(url: str) -> str:
    match = re.search(r"/actions/runs/(\d+)", url or "")
    return match.group(1) if match else ""


def _job_id(url: str) -> str:
    match = re.search(r"/actions/runs/\d+/job/(\d+)", url or "")
    return match.group(1) if match else ""


def _row(item: Mapping[str, object]) -> CheckRow | None:
    if not isinstance(item, Mapping):
        return None
    if item.get("__typename") == "StatusContext" or ("context" in item and "name" not in item):
        name = str(item.get("context") or "")
        state = str(item.get("state") or "").upper()
        kind = "pending" if state in _PENDING_CONTEXT else "pass" if state == "SUCCESS" else "fail"
        return CheckRow(name, kind, state, _run_id(str(item.get("targetUrl") or "")),
                        str(item.get("startedAt") or item.get("createdAt") or ""))
    name = str(item.get("name") or "")
    status = str(item.get("status") or "").upper()
    conclusion = str(item.get("conclusion") or "").upper()
    if status != "COMPLETED" or not conclusion:
        kind = "pending"
    elif conclusion in _PASS:
        kind = "pass"
    elif conclusion in _INFRA:
        kind = "infra"
    else:
        kind = "fail"
    url = str(item.get("detailsUrl") or item.get("details_url") or item.get("html_url") or "")
    started = str(item.get("startedAt") or item.get("started_at") or item.get("completedAt")
                  or item.get("completed_at") or "")
    steps = item.get("failed_steps") or item.get("failedSteps") or ()
    failed = tuple(str(step) for step in steps) if isinstance(steps, (list, tuple)) else ()
    return CheckRow(
        name, kind, conclusion, _run_id(url), started,
        job_id_from_check_url(url) or _job_id(url),
        str(item.get("workflowName") or ""),
        failed_steps=failed,
    )


def started_runs(rollup: object) -> list:
    """The rollup without a newest run that skipped every job, when another run had started.

    A push and "ready for review" seconds apart start two runs. The push's event still says
    draft, so its run cancels the real one and skips every job, and a skipped check passes:
    a pull request landed with nothing tested. Such a run tested nothing, so it does not
    answer for the run it replaced: a check it skipped is as the replaced run left it, which
    is cancelled (and is run again) or still running. A result that did finish stands.
    """
    items = [item for item in rollup if isinstance(item, Mapping)] if isinstance(rollup, list) else []
    flows: dict[str, dict[int, list[Mapping]]] = {}
    for item in items:
        flow, run = str(item.get("workflowName") or ""), _run_id(str(item.get("detailsUrl") or ""))
        if flow and run:
            flows.setdefault(flow, {}).setdefault(int(run), []).append(item)

    def is_(item: Mapping, conclusion: str) -> bool:
        return str(item.get("conclusion") or "").upper() == conclusion

    gone: set[int] = set()
    added: list[Mapping] = []
    for runs in flows.values():
        real = [run for run, rows in runs.items() if not all(is_(row, "SKIPPED") for row in rows)]
        idle = [run for run in runs if real and run > max(real)]
        if not idle:
            continue
        kept = [row for run in real for row in runs[run]]
        ended = {str(row.get("name")) for row in kept if row.get("conclusion") and not is_(row, "CANCELLED")}
        gone.update(id(row) for run in idle for row in runs[run])
        # Cancelled by the idle run, after the same check had already finished on this commit.
        gone.update(id(row) for row in kept if is_(row, "CANCELLED") and str(row.get("name")) in ended)
        last = runs[max(real)]
        # A job waiting for another is not listed yet when its run is cancelled.
        like = next((row for row in last if is_(row, "CANCELLED")), None) or next(
            (row for row in last if not row.get("conclusion")), None)
        names = {str(row.get("name")) for row in kept}
        for row in (row for run in idle for row in runs[run]):
            if str(row.get("name")) not in names:
                names.add(str(row.get("name")))
                added.append({**like, "name": row.get("name")} if like else row)
    return [item for item in items if id(item) not in gone] + added


def _only_skipped(rollup: object) -> list[Mapping]:
    """The rows of workflows that did nothing but skip on this commit."""
    items = [item for item in rollup if isinstance(item, Mapping)] if isinstance(rollup, list) else []
    did = {str(item.get("workflowName") or "") for item in items
           if str(item.get("conclusion") or "").upper() != "SKIPPED"}
    return [item for item in items if item.get("workflowName") and str(item["workflowName"]) not in did]


#: A draft's run can start this long after "ready for review": GitHub handles the push late.
_DRAFT_LAG = timedelta(minutes=5)
#: The longest check title a pull request page shows whole.
_TITLE = 120
#: A green pull request still open this long after its checks began is looked at more closely.
_LINGERS = timedelta(minutes=30)


def short_title(text: str) -> str:
    return text if len(text) <= _TITLE else text[: _TITLE - 1].rsplit(" ", 1)[0] + "\u2026"


def check_rows(rollup: object) -> list[CheckRow]:
    """The latest run of each check name, from a GraphQL rollup or the REST check-runs list.

    A cancelled check whose workflow has a newer run on this commit was superseded (#2929):
    the newer run decides. It waits while that run is going, and says nothing after it.
    """
    latest: dict[str, CheckRow] = {}
    rows = [row for row in map(_row, started_runs(rollup)) if row is not None and row.name]
    newest: dict[str, int] = {}
    for row in rows:
        if row.workflow and row.run_id:
            newest[row.workflow] = max(newest.get(row.workflow, 0), int(row.run_id))
    going = {row.workflow for row in rows
             if row.state == "pending" and row.run_id and int(row.run_id) == newest.get(row.workflow)}
    for row in rows:
        if row.conclusion == "CANCELLED" and row.run_id and int(row.run_id) < newest.get(row.workflow, 0):
            if row.workflow not in going:
                continue
            row = replace(row, state="pending", conclusion="")
        seen = latest.get(row.name)
        if seen is None or row.started >= seen.started:
            latest[row.name] = row
    return [latest[name] for name in sorted(latest)]


def counts(name: str, required: Iterable[str], cfg: QueueConfig) -> bool:
    """A check counts when it is required or a configured real check, and not ignored."""
    if _SELF.search(name) or any(p.search(name) for p in cfg.ignore_checks):
        return False
    return name in set(required) or any(p.search(name) for p in cfg.land_checks)


@dataclass(frozen=True)
class Verdict:
    state: str  # green, pending, retry, red
    failing: tuple[CheckRow, ...] = ()
    pending: tuple[CheckRow, ...] = ()
    retry: tuple[CheckRow, ...] = ()


#: Deterministic static, lint, format, type, secret and ratchet work. A rerun
#: cannot change the result, so these failures are red at once.
_STATIC_FAILURE = re.compile(
    r"static route guards?"
    r"|pre-?commit"
    r"|\bruff\b"
    r"|\bmypy\b"
    r"|\beslint\b"
    r"|\bprettier\b"
    r"|semgrep"
    r"|gitleaks"
    r"|ratchets?"
    r"|name guards?"
    r"|names no domain"
    r"|\blint(?:ing)?\b"
    r"|formatting"
    r"|\bformat(?:ter)?\b"
    r"|type[- ]?checks?"
    r"|static analysis"
    r"|code quality"
    r"|security (?:scan|ratchet)",
    re.IGNORECASE,
)


def deterministic_static(name: str, failed_steps: Iterable[str] = ()) -> bool:
    """True when the check or one of its failed steps is a deterministic static failure."""
    if _STATIC_FAILURE.search(name or ""):
        return True
    return any(_STATIC_FAILURE.search(step or "") for step in failed_steps)


def job_id_from_check_url(url: str) -> str:
    """The Actions job / check-run id from a details or html URL."""
    text = url or ""
    match = re.search(r"/job/(\d+)", text)
    if match:
        return match.group(1)
    match = re.search(r"github\.com/[^/]+/[^/]+/runs/(\d+)", text)
    return match.group(1) if match else ""


def failed_step_names(job: object) -> tuple[str, ...]:
    """Failed step names from a GitHub Actions job payload."""
    if not isinstance(job, Mapping):
        return ()
    steps = job.get("steps")
    if not isinstance(steps, list):
        return ()
    found: list[str] = []
    for step in steps:
        if not isinstance(step, Mapping):
            continue
        conclusion = str(step.get("conclusion") or "").upper()
        name = str(step.get("name") or "").strip()
        if conclusion == "FAILURE" and name:
            found.append(name)
    return tuple(found)


def _flaky(name: str, cfg: QueueConfig) -> bool:
    return any(item and item.lower() in name.lower() for item in cfg.flaky_checks)


def verdict(
    rows: list[CheckRow],
    required: Iterable[str],
    cfg: QueueConfig,
    attempt_of: Callable[[str], int],
    *,
    retry_required: bool = True,
    replaced: Iterable[str] = (),
) -> Verdict:
    """Green, pending, red, or retry (a cancelled or flaky counted check on its first attempt).

    ``retry_required`` False leaves required checks to tier 0, which reruns them itself.
    ``replaced`` names are the exception: GitHub shows them as skipped, so tier 0 may not
    see them. An attempt that cannot be read is not retried: no loop on an unknown.
    """
    required = tuple(required)
    failing: list[CheckRow] = []
    pending: list[CheckRow] = []
    retry: list[CheckRow] = []
    for row in rows:
        if not counts(row.name, required, cfg) or row.state == "pass":
            continue
        if row.state == "pending":
            pending.append(row)
            continue
        retryable = row.state == "infra" or (
            _flaky(row.name, cfg) and not deterministic_static(row.name, row.failed_steps)
        )
        if retry_required is False and row.name in required and row.name not in replaced:
            retryable = False
        if retryable and row.run_id and attempt_of(row.run_id) == 1:
            retry.append(row)
        else:
            failing.append(row)
    if failing:
        return Verdict("red", tuple(failing), tuple(pending), ())
    if retry:
        return Verdict("retry", (), tuple(pending), tuple(retry))
    if pending:
        return Verdict("pending", (), tuple(pending), ())
    return Verdict("green")


def really_ran(row: CheckRow, job: object) -> bool:
    """The check passed because its job did the work. A job that finds nothing to do still ends
    green: most of its steps are then skipped. An unread job is no proof."""
    steps = job.get("steps") if isinstance(job, Mapping) else None
    if row.conclusion != "SUCCESS" or not isinstance(steps, list) or not steps:
        return False
    skipped = [s for s in steps if isinstance(s, Mapping) and str(s.get("conclusion")).lower() == "skipped"]
    return len(skipped) * 2 < len(steps)


def _names(rows: Iterable[CheckRow]) -> str:
    return ", ".join(sorted({row.name for row in rows}))


# --------------------------------------------------------------------------- holds and stacks


def _labels(raw: object) -> list[str]:
    found: list[str] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str):
            found.append(item)
        elif isinstance(item, Mapping) and item.get("name"):
            found.append(str(item["name"]))
    return found


def is_urgent(labels: Iterable[str], cfg: QueueConfig) -> bool:
    """A label that puts it first: ``urgent_labels``, or the one that marks a fix for a red main."""
    return bool({x.lower() for x in (*cfg.urgent_labels, cfg.fix_main_label)} & {x.lower() for x in labels})


def held_reason(labels: Iterable[str], draft: bool, cfg: QueueConfig) -> str:
    """Why a person's hold keeps this pull request from landing. Empty when none."""
    if draft:
        return "draft: RIVET lands it once it is marked ready for review"
    wanted = {label.lower() for label in cfg.hold_labels}
    hits = [label for label in labels if label.lower() in wanted]
    if hits:
        return f"held by the label {hits[0]}: RIVET lands it once the label is removed"
    return ""


@dataclass(frozen=True)
class StackPlan:
    action: str  # land, wait, retarget, hold
    reason: str = ""
    new_base: str = ""
    parent: int = 0


def stack_plan(base: str, default: str, parents: list[Mapping[str, object]]) -> StackPlan:
    """What to do with a pull request whose base is ``base``, given the pull requests whose
    head is that branch (newest first is not assumed)."""
    if base == default:
        return StackPlan("land")
    rows = sorted(
        (p for p in parents if isinstance(p, Mapping)),
        key=lambda p: int(p.get("number") or 0),
        reverse=True,
    )
    for parent in rows:
        if str(parent.get("state") or "").upper() == "OPEN":
            number = int(parent.get("number") or 0)
            return StackPlan(
                "wait",
                f"stacked on #{number} ({base}): RIVET lands only into {default}; it retargets "
                f"this one to {default} once #{number} lands",
                parent=number,
            )
    for parent in rows:
        if str(parent.get("state") or "").upper() == "MERGED":
            number = int(parent.get("number") or 0)
            return StackPlan(
                "retarget",
                f"parent #{number} landed",
                new_base=str(parent.get("baseRefName") or default),
                parent=number,
            )
    if rows:
        number = int(rows[0].get("number") or 0)
        return StackPlan(
            "hold",
            f"targets {base}, whose pull request #{number} closed without merging: retarget it "
            f"to {default} by hand if its changes still belong (RIVET will not carry #{number}'s "
            "commits in unreviewed)",
            parent=number,
        )
    return StackPlan(
        "hold",
        f"targets {base}, not {default}, and no pull request lands {base}: RIVET lands only "
        f"into {default}; retarget it to {default}",
    )


# --------------------------------------------------------------------------- outcomes


def queue_outcome(status: str, reason: str) -> tuple[str, str]:
    """A queue reason, or a merge GitHub refused while a check was still running, is a wait
    for RIVET's next pass and not a decision for the owner."""
    text = str(reason or "")
    if text.startswith(QUEUE_TAG):
        return "waiting", text
    if status != "landed" and not_yet(text):
        first = text.strip().splitlines()[0][:200] if text.strip() else ""
        return (
            "waiting",
            f"{QUEUE_TAG}GitHub has not allowed the merge yet ({first}); RIVET tries again when "
            "the next check finishes",
        )
    return status, text


def not_yet(text: str) -> bool:
    """GitHub refused the merge for something that ends by itself."""
    return any(p.search(text) for p in _NOT_YET)


# --------------------------------------------------------------------------- the queue


@dataclass(frozen=True)
class Reason:
    kind: str  # held or queued
    text: str


@dataclass
class MainState:
    state: str = "unknown"  # green, running, red, none, unknown
    sha: str = ""
    reason: str = ""
    failing: tuple[str, ...] = ()
    first_red: str = ""
    first_red_pull: int = 0


def _parse_time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


class Queue:
    """One landing pass's queue. ``prepare`` first, then ``may_land`` and ``landed`` around
    each merge, then ``publish``."""

    def __init__(
        self,
        client: Callable[[list[str]], object],
        repo: str,
        cfg: QueueConfig,
        *,
        now: datetime,
        required_reader: Callable[[str], tuple[str, ...]],
        allowed: frozenset[str] = frozenset(),
        foreign_labels: tuple[str, ...] = (),
        writes: bool = True,
        owners: tuple[str, ...] = (),
        files: Mapping[int, tuple[str, ...]] | None = None,
        held_for_owner: frozenset[int] = frozenset(),
        check_name: str = "RIVET",
        waits_for_person: Callable[[int], bool] = lambda number: False,
    ) -> None:
        self.client = client
        self.repo = repo
        self.cfg = cfg
        self.now = now
        self.required_reader = required_reader
        self.allowed = frozenset(allowed)
        self.foreign_labels = tuple(foreign_labels)
        self.writes = writes
        self.owners = tuple(owners)
        self.default = "main"
        self.required = ()
        self.main = MainState()
        self.rows = {}
        self.reasons = {}
        self.excluded = set()
        #: Ready and unheld, and their own checks still run: they may join a batch soon.
        self.checking: set[int] = set()
        #: Kept out by an open review finding; the lander's fixer may be given these.
        self.findings = set()
        self.landed_numbers = []
        self.alarms = []
        self._attempts = {}
        self._reran = set()
        self._fix_landed = False
        self.budget = rivet_budget.Budget()
        self.saving: dict[int, str] = {}
        self.batch = rivet_batch.Batch(self)
        self.own = rivet_own_machines.OwnMachines(self)
        self.focused = False
        self.held_for_owner = frozenset(held_for_owner)
        self.check_name = check_name
        self.waits_for_person = waits_for_person
        #: Where a draft refresh clones from; empty means the repository on the forge.
        self.clone_url = ""
        self.drafted: dict[int, str] = {}
        self.draft_notes: dict[int, str] = {}
        self.migrations = rivet_migrations.Migrations(self, files)

    # ---- gh

    def _gh(self, args: list[str]) -> tuple[bool, str]:
        result = self.client(args)
        code = int(getattr(result, "returncode", 1))
        out = str(getattr(result, "stdout", "") or "")
        err = str(getattr(result, "stderr", "") or "")
        return code == 0, out if code == 0 else (err or out)

    def _json(self, args: list[str]) -> object:
        good, out = self._gh(args)
        if not good:
            return None
        try:
            return json.loads(out or "null")
        except json.JSONDecodeError:
            return None

    def _failed_steps(self, job_id: str) -> tuple[str, ...]:
        if not job_id:
            return ()
        job = self._json(["api", f"repos/{self.repo}/actions/jobs/{job_id}"])
        return failed_step_names(job)

    def _with_failed_steps(self, rows: list[CheckRow]) -> list[CheckRow]:
        """Read failed steps for a flaky-named failure so a static step is not retried."""
        filled: list[CheckRow] = []
        for row in rows:
            if (
                row.state == "fail"
                and _flaky(row.name, self.cfg)
                and not row.failed_steps
                and row.job_id
            ):
                filled.append(replace(row, failed_steps=self._failed_steps(row.job_id)))
            else:
                filled.append(row)
        return filled

    def _attempt(self, run_id: str) -> int:
        if run_id not in self._attempts:
            good, out = self._gh(
                ["api", f"repos/{self.repo}/actions/runs/{run_id}", "--jq", ".run_attempt"]
            )
            self._attempts[run_id] = _int(out, 0) if good else 0
        return self._attempts[run_id]

    def _rerun(self, run_id: str) -> bool:
        if not (self.writes and "rerun" in self.allowed) or run_id in self._reran:
            return False
        good, _ = self._gh(["run", "rerun", run_id, "--repo", self.repo, "--failed"])
        if not good:
            good, _ = self._gh(["run", "rerun", run_id, "--repo", self.repo])
        if good:
            self._reran.add(run_id)
            self._attempts[run_id] = 2
        return good

    def _update_branch(self, number: int, sha: str) -> bool:
        good, out = self._gh(
            ["api", "-X", "PUT", f"repos/{self.repo}/pulls/{number}/update-branch",
             "-f", f"expected_head_sha={sha}"]
        )
        if not good:
            print(f"#{number}: update-branch refused: {out.strip()[:200]}")
        return good

    # ---- main

    def _read_main(self) -> MainState:
        head = self._json(
            ["api", f"repos/{self.repo}/commits/{self.default}", "--jq",
             "{sha: .sha, date: .commit.committer.date}"]
        )
        if not isinstance(head, Mapping) or not head.get("sha"):
            return MainState("unknown", reason="")
        sha = str(head["sha"])
        short = sha[:7]
        runs = self._json(
            ["api", f"repos/{self.repo}/commits/{sha}/check-runs?per_page=100", "--jq", ".check_runs"]
        )
        if not isinstance(runs, list):
            return MainState("unknown", sha)
        rows = self._with_failed_steps(
            [row for row in check_rows(runs) if counts(row.name, self.required, self.cfg)]
        )
        found = verdict(rows, self.required, self.cfg, self._attempt)
        nxt = "the next batch lands when they pass"
        if found.state == "retry":
            names = []
            for row in found.retry:
                if self._rerun(row.run_id):
                    names.append(row.name)
            if names:
                return MainState(
                    "running", sha,
                    f"main's checks are running on {short}: reran {', '.join(sorted(set(names)))} "
                    f"on main once (cancelled or flaky); {nxt}",
                )
            found = Verdict("red", found.retry, found.pending, ())
        if found.state == "pending":
            return MainState(
                "running", sha, f"main's checks are running on {short} ({_names(found.pending)}); {nxt}"
            )
        if found.state == "red":
            failing = tuple(sorted({row.name for row in found.failing}))
            state = MainState("red", sha, failing=failing)
            state.first_red, state.first_red_pull = self._first_red(sha, failing)
            origin = ""
            if state.first_red:
                origin = f" (first red commit {state.first_red[:7]}"
                origin += f" from #{state.first_red_pull})" if state.first_red_pull else ")"
            state.reason = (
                f"main is red at {short}: {', '.join(failing)} failed{origin}; landing is paused "
                f"until main is green. A pull request labelled {self.cfg.fix_main_label} may land alone"
            )
            return state
        if not rows:
            date = _parse_time(head.get("date"))
            if date is not None and self.now - date < timedelta(minutes=self.cfg.settle_minutes):
                return MainState(
                    "running", sha, f"main's checks have not started on {short} yet; {nxt}"
                )
            return MainState("none", sha)
        return MainState("green", sha)

    def _first_red(self, head: str, failing: tuple[str, ...]) -> tuple[str, int]:
        """Walk back from the head while the same checks fail: the oldest such commit."""
        listed = self._json(
            ["api", f"repos/{self.repo}/commits?sha={self.default}&per_page=8", "--jq", "[.[].sha]"]
        )
        shas = [str(item) for item in listed] if isinstance(listed, list) else [head]
        first = head
        for sha in shas:
            if sha == head:
                continue
            runs = self._json(
                ["api", f"repos/{self.repo}/commits/{sha}/check-runs?per_page=100", "--jq", ".check_runs"]
            )
            rows = {row.name: row for row in check_rows(runs)}
            hit = [rows[name] for name in failing if name in rows]
            if any(row.state in {"fail", "infra"} for row in hit):
                first = sha
                continue
            break
        pulls = self._json(["api", f"repos/{self.repo}/commits/{first}/pulls", "--jq", "[.[].number]"])
        number = int(pulls[0]) if isinstance(pulls, list) and pulls else 0
        return first, number

    # ---- pull requests

    def _read_rows(self, focus: int | None) -> list[dict]:
        """The open pull requests, each read on its own: a short list first, then the details.

        Raises :class:`Unreadable` when one cannot be read. Taken for "none is open", a list that
        timed out dropped a batch that had passed and forgot what was urgent, pass after pass."""
        def view(number: int) -> list[str]:
            return ["pr", "view", str(number), "--repo", self.repo, "--json", ROW_FIELDS]

        if focus is not None:
            raw = self._json(view(focus))
            return [raw] if isinstance(raw, dict) else []
        listing = ["pr", "list", "--repo", self.repo, "--state", "open", "--limit", "200", "--json", LIST_FIELDS]
        raw = self._again(listing)
        if not isinstance(raw, list):
            raise Unreadable("GitHub did not give the list of open pull requests")
        numbers = [int(row["number"]) for row in raw if isinstance(row, dict) and row.get("number")]
        ahead = getattr(self.client, "ahead", None)
        if ahead is not None:
            ahead([view(n) for n in numbers])
        rows = []
        for number in numbers:
            row = self._again(view(number))
            if not isinstance(row, dict):
                raise Unreadable(f"GitHub did not give the details of #{number}")
            rows.append(row)
        return rows

    def _again(self, args: list[str]) -> object:
        """Read it, once more when GitHub does not answer."""
        found = self._json(args)
        return self._json(args) if found is None else found

    def _set(self, number: int, kind: str, text: str) -> None:
        self.reasons[number] = Reason(kind, text if kind == "held" else QUEUE_TAG + text.removeprefix(QUEUE_TAG))

    def _stack(self, row: dict) -> None:
        number = int(row["number"])
        base = str(row.get("baseRefName") or "")
        parents = self._json(
            ["pr", "list", "--repo", self.repo, "--head", base, "--state", "all", "--limit", "5",
             "--json", "number,state,baseRefName"]
        )
        plan = stack_plan(base, self.default, parents if isinstance(parents, list) else [])
        self.excluded.add(number)
        if plan.action == "wait":
            self._set(number, "queued", plan.reason)
            return
        if plan.action == "hold":
            self._set(number, "held", plan.reason)
            return
        if not (self.writes and "merge" in self.allowed):
            self._set(number, "queued", f"{plan.reason}; RIVET retargets it to {plan.new_base} when it may act")
            return
        good, out = self._gh(["pr", "edit", str(number), "--repo", self.repo, "--base", plan.new_base])
        if not good:
            self._set(number, "held", f"{plan.reason}; retargeting to {plan.new_base} failed: {out.strip()[:160]}")
            return
        print(f"#{number}: retargeted {base} -> {plan.new_base} ({plan.reason})")
        text = f"retargeted to {plan.new_base} after #{plan.parent} landed"
        if plan.new_base != self.default:
            self._set(number, "queued", f"{text}; it waits for {plan.new_base} to reach {self.default}")
            return
        if "update_branch" in self.allowed and self._update_branch(number, str(row.get("headRefOid") or "")):
            self._set(number, "queued", f"{text}; brought up to date with {self.default}; lands after its checks pass")
        else:
            self._set(number, "queued", f"{text}; lands after its checks pass against {self.default}")

    def _maybe_update(self, row: dict, updates: list[int]) -> bool:
        if len(updates) >= self.cfg.update_per_pass or self.budget.state != "ok":
            return False
        if not (self.writes and "update_branch" in self.allowed) or row.get("isCrossRepository"):
            return False
        if str(row.get("mergeStateStatus") or "").upper() in {"DIRTY", "BEHIND", "DRAFT"}:
            return False
        number = int(row["number"])
        sha = str(row.get("headRefOid") or "")
        found = self._json(
            ["api", f"repos/{self.repo}/compare/{self.default}...{sha}", "--jq",
             "{behind: .behind_by, base_date: .merge_base_commit.commit.committer.date}"]
        )
        if not isinstance(found, Mapping) or _int(found.get("behind"), 0) <= 0:
            return False
        base_date = _parse_time(found.get("base_date"))
        if base_date is None:
            return False
        age = self.now - base_date
        if age < timedelta(hours=self.cfg.update_behind_hours):
            return False
        if not self._update_branch(number, sha):
            return False
        updates.append(number)
        self.excluded.add(number)
        hours = int(age.total_seconds() // 3600)
        self._set(
            number, "queued",
            f"brought up to date with {self.default} (its base was {hours} h old); lands after its checks pass",
        )
        return True

    def _judge(self, row: dict) -> Verdict:
        """The pull request's checks, with every run a draft's skipped run replaced."""
        rollup = row.get("statusCheckRollup")
        skipped = [item for item in _only_skipped(rollup)
                   if counts(str(item.get("name") or ""), self.required, self.cfg)]
        if skipped and row.get("headRefOid"):
            # A run cancelled before its first job existed is in no check list, only in the run list.
            runs = self._json(["api", f"repos/{self.repo}/actions/runs?head_sha={row['headRefOid']}"
                               "&status=cancelled&per_page=100",
                               "--jq", "[.workflow_runs[] | {id, name, html_url, run_started_at}]"])
            hidden: dict[str, Mapping] = {}
            for run in runs if isinstance(runs, list) else []:
                if isinstance(run, Mapping) and _int(run.get("id"), 0) > _int(
                    hidden.get(str(run.get("name")), {}).get("id"), 0):
                    hidden[str(run.get("name"))] = run
            rollup = [*rollup, *(
                {"name": item.get("name"), "workflowName": item["workflowName"], "status": "COMPLETED",
                 "conclusion": "CANCELLED", "detailsUrl": hidden[str(item["workflowName"])].get("html_url"),
                 "startedAt": hidden[str(item["workflowName"])].get("run_started_at")}
                for item in skipped if str(item["workflowName"]) in hidden)]
        rows = self._with_failed_steps(check_rows(rollup))
        shown = {item.get("name") for item in rollup or [] if isinstance(item, Mapping)
                 and str(item.get("conclusion") or "").upper() == "SKIPPED"}
        replaced = {r.name for r in rows if r.conclusion == "CANCELLED" and r.name in shown}
        return verdict(rows, self.required, self.cfg, self._attempt, retry_required=False, replaced=replaced)

    def _untested(self, row: dict) -> bool:
        """No required check ran since it was marked ready: the draft's skipped runs are all there is.

        A repository may skip every required check for its own reasons. Those runs start long
        after "ready for review", or there was no such event, and they count as before.
        """
        rows = [r for r in check_rows(row.get("statusCheckRollup")) if r.name in self.required]
        if not rows or any(r.conclusion not in {"SKIPPED", "CANCELLED"} for r in rows):
            return False
        good, out = self._gh(
            ["api", f"repos/{self.repo}/issues/{row['number']}/timeline?per_page=100", "--paginate",
             "--jq", '.[] | select(.event == "ready_for_review") | .created_at'])
        ready = _parse_time(out.split()[-1]) if good and out.split() else None
        began = [when for when in (_parse_time(r.started) for r in rows) if when]
        # Compared with the first of them: a label's run skips later, and says nothing.
        return bool(ready and began and min(began) < ready + _DRAFT_LAG)

    def _drafts_green(self, row: dict) -> bool:
        """Every required check passed, but one last started before "ready for review", and nothing
        started since: the workflow does not listen for that event. The landing step never accepts
        a draft's green, so without a new run this one would wait for ever. False once it was
        reopened since: that is the one start it gets.
        """
        rows = [r for r in check_rows(row.get("statusCheckRollup")) if r.name in self.required]
        if not rows or any(r.conclusion != "SUCCESS" for r in rows):
            return False
        began = [when for when in (_parse_time(r.started) for r in rows) if when]
        # Most green ones land within minutes: only one that is still here costs the read.
        if not began or self.now - min(began) < _LINGERS:
            return False
        good, out = self._gh(
            ["api", f"repos/{self.repo}/issues/{row['number']}/timeline?per_page=100", "--paginate",
             "--jq", '.[] | select(.event == "ready_for_review" or .event == "reopened") | .event + " " + .created_at'])
        last = {event: _parse_time(when) for event, _, when in (line.partition(" ") for line in out.splitlines())
                } if good else {}
        ready, again = last.get("ready_for_review"), last.get("reopened")
        return bool(ready and min(began) < ready and ready + _DRAFT_LAG < self.now and not (again and again > ready))

    def _reopen(self, number: int) -> bool:
        """Close and reopen it, which starts its checks. Never left closed without a word."""
        if not (self.writes and "update_branch" in self.allowed):
            return False
        pull = ["api", "-X", "PATCH", f"repos/{self.repo}/pulls/{number}", "-f"]
        if not self._gh([*pull, "state=closed"])[0]:
            return False
        if self._gh([*pull, "state=open"])[0] or self._gh([*pull, "state=open"])[0]:
            return True
        print(f"::error::#{number} was closed to start its checks and could not be reopened: reopen it")
        return False

    def _moved_untested(self, row: dict) -> bool:
        """GitHub changed the base after the last commit, and a required check never reported.

        With ``delete_branch_on_merge`` GitHub retargets a stacked pull request itself, before
        RIVET can. A new base starts no workflow, so one that runs only for the default branch
        would be waited for without end.
        """
        there = {r.name for r in check_rows(row.get("statusCheckRollup"))}
        if not set(self.required) - there:
            return False
        good, out = self._gh(
            ["api", f"repos/{self.repo}/issues/{row['number']}/timeline?per_page=100", "--paginate",
             "--jq", '.[] | select(.event == "automatic_base_change_succeeded") | .created_at'])
        moved = _parse_time(out.split()[-1]) if good and out.split() else None
        if not moved:
            return False
        good, out = self._gh(
            ["api", f"repos/{self.repo}/commits/{row.get('headRefOid')}", "--jq", ".commit.committer.date"])
        made = _parse_time(out.strip()) if good else None
        return bool(made and made < moved)

    def prepare(self, focus: int | None) -> None:
        """Read main and the open set, rerun, retarget and update what needs it, and note why
        each pull request will not land in this pass."""
        good, out = self._gh(["api", f"repos/{self.repo}", "--jq", ".default_branch"])
        self.default = out.strip() if good and out.strip() else "main"
        try:
            self.required = tuple(self.required_reader(self.default) or ())
        except Exception as exc:  # noqa: BLE001 - an unreadable protection means "none known"
            print(f"required checks of {self.default} unreadable: {exc}")
            self.required = ()
        self.main = self._read_main()
        self.budget = self._read_budget()
        self.focused = focus is not None
        updates: list[int] = []
        reds: list[tuple[int, dict, tuple[CheckRow, ...]]] = []
        for row in sorted(self._read_rows(focus), key=lambda r: int(r.get("number") or 0)):
            if str(row.get("state") or "OPEN").upper() != "OPEN" or not row.get("number"):
                continue
            number = int(row["number"])
            self.rows[number] = row
            labels = _labels(row.get("labels"))
            hold = held_reason(labels, bool(row.get("isDraft")), self.cfg)
            if hold:
                self._set(number, "held", hold)
                foreign = {label.lower() for label in self.foreign_labels}
                if not row.get("isDraft") and not any(label.lower() in foreign for label in labels):
                    self.excluded.add(number)
                continue
            if str(row.get("baseRefName") or "") != self.default:
                self._stack(row)
                continue
            if self.cfg.batch_checks and rivet_batch.blamed(row.get("statusCheckRollup")):
                self.excluded.add(number)
                self._set(number, "held", f"failed the batch test with {self.default}: its \"{rivet_batch.CHECK}\" "
                          "check names the tests; push a fix and it is tested again")
                continue
            if self._untested(row):
                self.excluded.add(number)
                can = self.writes and "update_branch" in self.allowed and not row.get("isCrossRepository")
                if can and self._update_branch(number, str(row.get("headRefOid") or "")):
                    self._set(number, "queued", "its checks were skipped as a draft, so nothing tested it; "
                              f"brought it up to date with {self.default} so they run")
                else:
                    self._set(number, "held", "its checks were skipped as a draft, so nothing tested it; "
                              "push a commit, or close and reopen it, and they run")
                continue
            if self._drafts_green(row):
                self.excluded.add(number)
                if self._reopen(number):
                    self._set(number, "queued", "its checks passed while it was a draft and nothing ran since; "
                              "closed and reopened it so they run")
                else:
                    self._set(number, "held", "its checks passed while it was a draft and nothing ran since; "
                              "push a commit, or close and reopen it, and they run")
                continue
            if self._moved_untested(row):
                self.excluded.add(number)
                can = self.writes and "update_branch" in self.allowed and not row.get("isCrossRepository")
                why = f"GitHub moved it onto {self.default} when its parent's branch was deleted"
                if can and self._update_branch(number, str(row.get("headRefOid") or "")):
                    self._set(number, "queued", f"{why}; brought it up to date so its required checks run")
                else:
                    self._set(number, "held", f"{why}, and a required check never ran: "
                              "push a commit, or close and reopen it, and they run")
                continue
            found = self._judge(row)
            if found.state == "retry":
                names = [r.name for r in found.retry if self._rerun(r.run_id)]
                if names:
                    self._set(number, "queued", f"rerunning {', '.join(sorted(set(names)))} once "
                              "(cancelled or flaky) before calling it red")
                else:
                    self._set(number, "held", f"{_names(found.retry)} failed; RIVET lands it once they pass")
                continue
            if found.state == "red":
                self._set(number, "held", f"{_names(found.failing)} failed; RIVET lands it once they pass")
                reds.append((number, row, found.failing))
                continue
            if found.state == "pending":
                self.checking.add(number)
                self._set(number, "queued", f"waiting for {_names(found.pending)} to finish")
                continue
            if str(row.get("mergeStateStatus") or "").upper() == "DIRTY":
                self._set(number, "held", f"conflicts with {self.default}: merge {self.default} into the branch")
                continue
            if self.cfg.review_findings and self._findings(row):
                continue
            kind, why = self.migrations.why(number)
            if why:
                self.excluded.add(number)
                self._set(number, kind, why)
                continue
            if self._maybe_update(row, updates):
                continue
            gate = self._gate(labels)
            if gate:
                self._set(number, "queued", gate)
        if self.cfg.shared_failures:
            self._review_failures(reds, updates, focus)
        rivet_drafts.refresh(self, updates, _labels)
        self.batch.read(focus)
        self.own.relieve()
        self._save_budget()

    def _findings(self, row: dict) -> bool:
        """Hold a green pull request whose review found something nothing has answered yet."""
        number = int(row["number"])
        left, read = rivet_findings.outstanding(
            lambda path: self._json(["api", path]), self.repo, number, self.default, str(row.get("headRefOid") or ""))
        if left:
            self.findings.add(number)
            self._set(number, "held", rivet_findings.reason(left))
        elif not read:
            self._set(number, "queued", "its reviews could not be read; RIVET looks again in the next pass")
        else:
            return False
        self.excluded.add(number)
        return True

    def held_by_label(self, row: Mapping) -> str:
        """Why a draft or a hold label keeps it out. Empty for a ready, unheld one."""
        return held_reason(_labels(row.get("labels")), bool(row.get("isDraft")), self.cfg)

    def _read_budget(self) -> rivet_budget.Budget:
        if not self.cfg.save_budget:
            return rivet_budget.Budget()
        issues = self._json(
            ["api", f"repos/{self.repo}/issues?state=open&labels={rivet_budget.LABEL}&per_page=10", "--jq",
             "[.[] | {by: .user.login, updated: .updated_at, body: .body}]"])
        return rivet_budget.judge(
            issues, now=self.now, warn_pct=self.cfg.budget_warn_pct, stop_pct=self.cfg.budget_stop_pct)

    def outage(self, number: int) -> bool:
        """It repairs something that is down, or a red main, so nothing shares its run."""
        labels = {x.lower() for x in _labels((self.rows.get(number) or {}).get("labels"))}
        return bool(labels & {x.lower() for x in (*self.cfg.outage_labels, self.cfg.fix_main_label)})

    def urgent(self, number: int) -> bool:
        return is_urgent(_labels((self.rows.get(number) or {}).get("labels")), self.cfg)

    def budget_exempt(self, number: int) -> bool:
        labels = {x.lower() for x in _labels((self.rows.get(number) or {}).get("labels"))}
        return self.urgent(number) or bool(labels & {x.lower() for x in self.cfg.budget_exempt_labels})

    def _save_budget(self) -> None:
        """Hold back the start of a landing, never a batch whose test is already paid for."""
        if self.budget.state == "ok" or self.batch.unread:
            return
        paid = self.batch.under_way()
        ready = {
            n: row for n, row in self.rows.items()
            if n not in self.reasons and n not in self.excluded and n not in paid
        }
        exempt = [n for n in ready if self.budget_exempt(n)]
        self.saving = rivet_budget.waits(
            ready, exempt, self.budget, now=self.now, batch_min=min(self.cfg.budget_batch_min, self.cfg.batch_size),
            max_wait=timedelta(hours=self.cfg.budget_max_wait_hours))
        for number, why in self.saving.items():
            self._set(number, "queued", why)

    def _review_failures(self, reds: list, updates: list[int], focus: int | None) -> None:
        """One cause behind several red pull requests. It only explains: an error here must
        not stop the green ones from landing."""
        try:
            if focus is None:
                rivet_failures.Review(self, self.owners).run(reds, updates)
                return
            for number, _, failing in reds:
                why = rivet_failures.blocked_by(self, number, failing)
                if why:
                    self._set(number, "held", why)
                    self.excluded.add(number)
        except Exception as exc:  # noqa: BLE001 - see above
            print(f"::warning::RIVET could not look for shared failures: {exc}")

    def _gate(self, labels: Iterable[str]) -> str:
        if self.main.state == "running":
            return self.main.reason
        if self.main.state == "red":
            fixing = self.cfg.fix_main_label.lower() in {label.lower() for label in labels}
            if not fixing:
                return self.main.reason
            if self._fix_landed or self.landed_numbers:
                return f"main is red: a {self.cfg.fix_main_label} pull request lands alone, and one already landed in this pass"
        return ""

    def order(self, numbers: Iterable[int]) -> list[int]:
        """Oldest first: the order the lander should take them in."""
        return sorted(numbers)

    def may_land(self, number: int, sha: str) -> str:
        """Read the pull request again, just before the merge. Empty means it may land."""
        raw = self._json(["pr", "view", str(number), "--repo", self.repo, "--json", ROW_FIELDS])
        if not isinstance(raw, dict):
            return "could not read it again before the merge; it is tried on the next pass"
        if str(raw.get("state") or "").upper() != "OPEN":
            return f"it is {str(raw.get('state') or 'closed').lower()}"
        if sha and str(raw.get("headRefOid") or "") != sha:
            return "its head moved since it was judged; it is judged again on the next pass"
        base = str(raw.get("baseRefName") or "")
        if base != self.default:
            return f"targets {base}, not {self.default}: RIVET lands only into {self.default}"
        labels = _labels(raw.get("labels"))
        hold = held_reason(labels, bool(raw.get("isDraft")), self.cfg)
        if hold:
            return hold
        if number in self.findings:
            return "a review's findings are still open; it is judged again on the next pass"
        if self._untested({**raw, "number": number}):
            return "its checks were skipped as a draft, so nothing tested it"
        if self._moved_untested({**raw, "number": number}):
            return f"GitHub moved it onto {self.default} and a required check never ran on it"
        found = self._judge(raw)
        if found.state == "red":
            return f"{_names(found.failing)} failed"
        if found.state == "retry":
            return f"waiting for a rerun of {_names(found.retry)}"
        if found.state == "pending":
            return f"waiting for {_names(found.pending)} to finish"
        # Its own checks first, so the reason names what the author can act on.
        gate = self._gate(labels)
        if gate:
            if self.main.state == "running" and not self.migrations.why(number)[1] and number not in self.saving:
                self.batch.test_meanwhile(number, sha)
            return gate
        why = self.migrations.after_a_landing(number) or self.migrations.why(number)[1]
        if why:
            return why
        why = self.saving.get(number) or self.batch.may_land(number, sha)
        if why:
            return why
        if len(self.landed_numbers) >= self.cfg.batch_size:
            return (
                f"batch full: {self.cfg.batch_size} landed in this pass; the next batch lands after "
                f"main's checks pass on the new head"
            )
        return ""

    def wait_for(self, number: int, sha: str) -> bool:
        """True after a short wait, when this one may be tried again in this pass."""
        return self.batch.wait_for(number, sha)

    def landed(self, number: int, sha: str) -> None:
        """Count one landing and prove its merge commit is on the default branch."""
        del sha
        self.landed_numbers.append(number)
        if self.main.state == "red":
            self._fix_landed = True
        self.reasons.pop(number, None)
        info = self._json(["pr", "view", str(number), "--repo", self.repo, "--json", "state,mergeCommit,baseRefName"])
        oid = ""
        if isinstance(info, Mapping):
            oid = str((info.get("mergeCommit") or {}).get("oid") or "") if isinstance(info.get("mergeCommit"), Mapping) else ""
            base = str(info.get("baseRefName") or "")
            if str(info.get("state") or "").upper() != "MERGED" or base != self.default:
                self._alarm(f"#{number}: RIVET merged it but it is {info.get('state')} into {base}, not on {self.default}")
                return
        if not oid:
            self._alarm(f"#{number}: RIVET merged it but could not read its merge commit to prove it is on {self.default}")
            return
        good, out = self._gh(["api", f"repos/{self.repo}/compare/{self.default}...{oid}", "--jq", ".status"])
        status = out.strip().strip('"')
        if not good or status not in {"behind", "identical"}:
            self._alarm(f"#{number}: merge commit {oid[:7]} is not on {self.default} (compare says {status or 'nothing'})")
            return
        self.batch.landed(oid)
        print(f"#{number}: landed; merge commit {oid[:7]} is on {self.default}")

    def _alarm(self, text: str) -> None:
        self.alarms.append(text)
        print(f"::error::{text}")

    def note(self, number: int, reason: str) -> None:
        """Record the lander's reason for a pull request it did not land, if the queue has none."""
        if number in self.landed_numbers or number in self.reasons or not reason:
            return
        kind = "queued" if reason.startswith(QUEUE_TAG) else "held"
        self.reasons[number] = Reason(kind, reason)

    def notice(self) -> str:
        """What the owner must know about the queue as a whole: red main, a merge not on main."""
        lines: list[str] = []
        if self.main.state == "red":
            lines.append(f"**Landing is paused:** {self.main.reason}.")
        lines.extend(text for text in (self.batch.notice(), self.own.notice()) if text)
        if self.budget.state == "stop":
            also = "".join(f" or {label}" for label in self.cfg.budget_exempt_labels)
            lines.append(f"**Only urgent{also} pull requests land:** {self.budget.text}. Raise the budget, or label one urgent.")
        lines.extend(f"**Not on {self.default}:** {alarm}" for alarm in self.alarms)
        return "\n".join(lines)

    # ---- report

    def _post(self, number: int, sha: str, title: str, summary: str, check_name: str) -> None:
        name = urllib.parse.quote(check_name)
        seen = self._json(
            ["api", f"repos/{self.repo}/commits/{sha}/check-runs?check_name={name}&filter=latest",
             "--jq", "[.check_runs[] | .output.summary]"]
        )
        if isinstance(seen, list) and summary in seen:
            return
        payload = {
            "name": check_name,
            "head_sha": sha,
            "status": "completed",
            "conclusion": "neutral",
            "output": {"title": title, "summary": summary},
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as handle:
            json.dump(payload, handle)
            path = handle.name
        good, out = self._gh(["api", "-X", "POST", f"repos/{self.repo}/check-runs", "--input", path])
        if not good:
            print(f"#{number}: could not post the RIVET check: {out.strip()[:160]}")

    def publish(self, *, check_name: str, decided: set[int]) -> str:
        """Post each open pull request's reason as its RIVET check (only when it changed) and
        return the job summary. ``decided`` already got a check from the lander's own report."""
        main = {
            "green": f"green at {self.main.sha[:7]}",
            "none": f"no counted check on {self.main.sha[:7]}",
            "unknown": "unreadable; landing as before",
        }.get(self.main.state, self.main.reason)
        lines = [
            "### RIVET queue",
            "",
            f"Main ({self.default}): {main}",
            f"Batch size: {self.cfg.batch_size}. Landed this pass: "
            + (", ".join(f"#{n}" for n in self.landed_numbers) or "none"),
            *([self.batch.line()] if self.batch.line() else []),
            *([self.cfg.dials] if self.cfg.dials else []),
            *([f"Saving budget ({self.budget.state}): {self.budget.text}."] if self.budget.text else []),
            "",
        ]
        lines.extend(f"- :warning: {alarm}" for alarm in self.alarms)
        lines.extend(f"- #{number} (draft): {text}" for number, text in sorted(self.draft_notes.items()))
        table: list[str] = []
        for number in sorted(self.rows):
            row = self.rows[number]
            if number in self.landed_numbers or row.get("isDraft"):
                continue
            reason = self.reasons.get(number)
            if reason is None:
                continue
            title = "Held" if reason.kind == "held" else "Queued"
            text = " ".join(reason.text.removeprefix(QUEUE_TAG).split())
            table.append(f"| #{number} | {title} | {text.replace('|', '/')} |")
            sha = str(row.get("headRefOid") or "")
            if sha and number not in decided:
                said = f"{title}: {text}"
                self._post(number, sha, short_title(said), said, check_name)
        if table:
            lines.extend(["| PR | Status | Why |", "| --- | --- | --- |", *table, ""])
        summary = "\n".join(lines)
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if path:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(summary + "\n")
        return summary
