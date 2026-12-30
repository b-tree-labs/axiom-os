# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Main heals itself: a commit that breaks main is reverted (LOOP-S4, ADR-257 D6).

A main commit whose required workflow fails (``ci_health.auto_revert_workflows``:
CI and the server-side guards here) is judged by ``decide`` and handled by
``carry_out``. Nothing is reverted until the failure is shown to be real and to be
this commit's:

1. **Head-run truth** (``ci_health.head``): the commit's own run failed. A cancelled,
   superseded or still-running run is not a failure; a failed run that names no
   failing check is asked about, never reverted.
2. **One re-run of a known flake** (``ci_health.flake``): a test's first failure on
   main, in a file the commit did not touch, is re-run once. When the re-run finishes
   red, the workflow completes again and this judges it again as real.
3. **Bisect over the commits since the last green head**, by the first-parent chain:
   when an earlier commit in that range has its own red run, main's failure predates
   this commit and nothing is done; when a commit in between has no verdict of its
   own, the range is ambiguous and a person is asked.

4. **A named failing test that touches the merge** (``blame``). A red run with no named failing
   test (a setup or install step, docker, network or apt, a killed runner, a missing log) is no
   test result: the failed jobs are re-run once, and if it is still red one incident says main is
   red without a named failing test and why nothing was reverted. Never a revert without a test.
   A log that could not be read says why in that incident (``attempts``), so a reader that is
   broken is told apart from a run that named nothing.
   The failing tests are read from every failed job: a sharded unit run names them in each
   ``Unit Shard`` job's pytest summary (the aggregator that says "a shard failed" names none), and the
   incident says which shard named each. A guard that scans many files is blamed only for the files
   its own failure names (``blame``), never for merely scanning a file the merge added.

The limits: a commit that is itself a revert is never reverted (a revert of a revert
needs a person); at most one commit is reverted per failure, and a commit already
reverted on main is left alone; nothing is reverted while the release lock is held.

The revert is an ordinary commit on main that names the reverted commit, the failing
check and run, and the author, with a ``Bypass-Reason`` trailer (it is the push that
fixes red main). Then an ask goes to the author (for a merge commit an automation made, the
author of the merged branch's head, not the automation), naming the pull request: one issue assigned to them, found
again by its marker rather than duplicated, and a notification to them through HERALD,
which puts it in their Needs you (ADR-253). A revert that does not apply or push
becomes an ask instead.

``carry_out`` writes nothing without ``act``. The skill also requires the repository
variable ``AXIOM_AUTO_REVERT=1`` before it passes ``act``, so the owner turns it on
deliberately. The git side never force-pushes.
"""

from __future__ import annotations

import re
import subprocess
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from axiom.extensions.builtins.release import attempts as run_attempts
from axiom.extensions.builtins.release import main_restore as MR
from axiom.extensions.builtins.release.blame import blame_tests
from axiom.extensions.builtins.release.ci_health import detect, escape, flake, incidents
from axiom.extensions.builtins.release.ci_health.alerts import Alert, send_alerts
from axiom.extensions.builtins.release.ci_health.client import CIClient, CIClientError
from axiom.extensions.builtins.release.ci_health.config import CIHealthConfig
from axiom.extensions.builtins.release.ci_health.head import FAILURE, PENDING, SUCCESS, head_verdict
from axiom.extensions.builtins.release.ci_health.runs import parse_runs
from axiom.extensions.builtins.release.lander.decisions import pull_number_from_subject
from axiom.extensions.builtins.release.lander.stacks import FIXES_MAIN

NONE = "none"
WAIT = "wait"
RERUN = "rerun"
REVERT = "revert"
ASK = "ask"
HELD = "held"
#: The failing tests are run on the candidate landings before anything is decided.
PROBE = "probe"
#: Not the doing of anything that landed: recorded on main's one incident, nothing is reverted.
NOT_OURS = "not_ours"

_REVERT_SUBJECT = re.compile(r'^(revert\b[:( ]|revert "|reapply ")', re.IGNORECASE)


class RevertFailed(RuntimeError):
    """The revert did not apply or did not push. A person decides."""


class MainMoved(RevertFailed):
    """Main is no longer where the decision was made. Its new head gets its own judgement."""


class RevertGit(Protocol):
    def revert_and_push(
        self,
        sha: str,
        *,
        mainline: int | None,
        message: str,
        branch: str,
        commits: Sequence[tuple[str, int | None]] = (),
        expect_head: str = "",
        expect_tree_of: str = "",
    ) -> str: ...


class GitTags:
    """Version tags, read from the checkout the job runs in (``main_restore.Tags``)."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root

    def _names(self, *args: str) -> list[str] | None:
        try:
            done = subprocess.run(
                ["git", "tag", *args, "--list", "v[0-9]*"], cwd=self.root or Path.cwd(),
                capture_output=True, text=True, check=False, stdin=subprocess.DEVNULL,
            )
        except OSError:
            return None
        return done.stdout.split() if done.returncode == 0 else None

    def at(self, sha: str) -> str:
        return next(iter(self._names("--points-at", sha) or []), "")

    def carried(self, sha: str) -> bool | None:
        # A checkout with no version tag at all was fetched without them: that is "cannot tell".
        if not self._names():
            return None
        names = self._names("--contains", sha)
        return None if names is None else bool(names)


def is_revert(message: str) -> bool:
    """True for a commit that reverts another: its subject or its git revert line says so."""
    subject = (message or "").strip().splitlines()[0] if (message or "").strip() else ""
    return bool(_REVERT_SUBJECT.match(subject)) or "This reverts commit " in (message or "")


@dataclass
class RevertDecision:
    repo: str
    sha: str
    action: str = NONE
    reasons: list[str] = field(default_factory=list)
    verdicts: list[str] = field(default_factory=list)
    workflow: str = ""
    run_id: int = 0
    run_url: str = ""
    failing_checks: list[str] = field(default_factory=list)
    author: str = ""
    subject: str = ""
    #: The pull request the commit landed, read from its subject; 0 for a direct push.
    pull: int = 0
    parents: list[str] = field(default_factory=list)
    last_green: str = ""
    untested: list[str] = field(default_factory=list)
    flake: dict = field(default_factory=dict)
    #: Failing tests the merge touches, and those it does not, each with why (``blame``).
    blamed: list[dict] = field(default_factory=list)
    cleared: list[dict] = field(default_factory=list)
    #: What each attempt of the run produced, in plain words (``attempts.describe``).
    attempts: list[str] = field(default_factory=list)
    lock: str = ""
    acted: bool = False
    dry_run: str = ""
    revert_sha: str = ""
    ask_url: str = ""
    #: Main's head when this was decided. A revert is pushed only onto it.
    head: str = ""
    #: The landings to take off main, newest first: sha, commits, pull, subject, author.
    reverting: list[dict] = field(default_factory=list)
    #: True when every landing since the last green head goes, because the culprit was not settled.
    restore: bool = False
    #: When main went red, and when RIVET restores it without knowing the culprit (ISO times).
    red_since: str = ""
    restore_at: str = ""
    #: What ``main_restore.investigate`` needs, when the action is ``probe``; and what it found.
    plan: dict = field(default_factory=dict)
    findings: dict = field(default_factory=dict)
    #: The one thing a person is asked to do.
    recommend: str = ""
    reland_url: str = ""
    writes: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    _reading: Any = field(default=None, repr=False, compare=False)
    _blame_inputs: Any = field(default=None, repr=False, compare=False)
    #: The tests judged for blame when fewer than the run's failures count (the repeated ones).
    _blame_tests: Any = field(default=None, repr=False, compare=False)
    #: The file paths each failing test's own failure names (a scan guard's offenders), for blame.
    _blame_named: Any = field(default=None, repr=False, compare=False)
    #: Why CI's word alone does not settle this red; the failing tests are run then.
    _unsure: str = field(default="", repr=False, compare=False)
    #: The same test failed in the first run and in its re-run.
    _repeated: bool = field(default=False, repr=False, compare=False)

    def render(self) -> str:
        about = f" pull request #{self.pull}" if self.pull and self.action in (REVERT, ASK, HELD, PROBE, NOT_OURS) else ""
        lines = [f"auto-revert: {self.sha[:10]} on {self.repo}: {self.action}{about}"]
        lines += [f"  - {reason}" for reason in self.reasons]
        if self.run_url:
            checks = ", ".join(self.failing_checks) or "no check named"
            lines.append(f"  run: {self.run_url} ({self.workflow}; failing: {checks})")
        if self.author:
            lines.append(f"  author: @{self.author}")
        if self.revert_sha:
            lines.append(f"  reverted by {self.revert_sha[:10]}")
        if self.ask_url:
            lines.append(f"  ask: {self.ask_url}")
        lines += [f"  error: {error}" for error in self.errors]
        if not self.acted:
            lines.append(f"  ({self.dry_run or 'dry run'}: nothing was written)")
        return "\n".join(lines) + "\n"

    def to_dict(self) -> dict:
        data = {k: v for k, v in self.__dict__.items() if not k.startswith("_")}
        data["line"] = self.render().splitlines()[0]
        return data


def _first_line(message: str) -> str:
    text = (message or "").strip()
    return text.splitlines()[0] if text else ""


def _change_author(client: CIClient, repo: str, info: dict) -> str:
    """Who to ask about a commit: its author, or for a merge commit an automation made, the change's.

    A merge commit the lander makes is authored by the lander's own identity. The person to ask is
    whoever wrote the head of the merged branch (the second parent). When that cannot be read, the
    merge commit's own author stands.
    """
    login = str(info.get("author_login") or "")
    parents = list(info.get("parents") or [])
    if len(parents) < 2 or not login.endswith("[bot]"):
        return login
    try:
        return str(client.commit(repo, parents[1]).get("author_login") or "") or login
    except (CIClientError, KeyError):
        return login


def _first_parent_chain(client: CIClient, repo: str, green: str, sha: str, limit: int) -> list[dict] | None:
    """Commits after ``green`` up to ``sha`` on the first-parent line, oldest first. None when not reached."""
    chain: list[dict] = []
    current = sha
    for _ in range(limit):
        row = client.commit(repo, current)
        chain.insert(0, row)
        parents = row.get("parents") or []
        if not parents:
            return None
        if parents[0] == green:
            return chain
        current = parents[0]
    return None


def _checkout_source(path: str) -> str | None:
    """A test file's text from the checkout the job runs in; None when it is not there."""
    try:
        return (Path.cwd() / path).read_text(encoding="utf-8")
    except OSError:
        return None


def decide(
    client: CIClient,
    config: CIHealthConfig,
    repo: str,
    sha: str,
    *,
    lock: Any = None,
    now: datetime | None = None,
    read_source: Callable[[str], str | None] | None = None,
    selector: Any = None,
    findings: MR.Findings | None = None,
    tags: MR.Tags | None = None,
) -> RevertDecision:
    """What to do about ``sha`` on the default branch. Reads only.

    ``read_source`` gives a test file's text (default: the checkout) and ``selector`` is the
    repository's test selector; both feed ``blame``. ``findings`` is what running the failing tests
    showed (``main_restore.investigate``), handed back after a decision whose action was ``probe``.
    """
    now = now or datetime.now(UTC)
    branch = config.default_branch
    decision = RevertDecision(repo=repo, sha=sha)
    decision._blame_inputs = (read_source or _checkout_source, selector)  # type: ignore[attr-defined]
    try:
        return _decide(
            client, config, decision, branch=branch, lock=lock, now=now, findings=findings, tags=tags or GitTags()
        )
    except CIClientError as exc:
        decision.action = NONE
        decision.errors.append(f"the forge could not be read: {exc}")
        decision.reasons.append("nothing is concluded from a forge that cannot be read")
        return decision


def _decide(
    client,
    config,
    decision: RevertDecision,
    *,
    branch: str,
    lock: Any,
    now: datetime,
    findings: MR.Findings | None,
    tags: MR.Tags,
) -> RevertDecision:
    repo, sha = decision.repo, decision.sha
    if len(sha) < 40:
        # Runs carry full shas; a short one would read as "no run of its own".
        sha = str(client.commit(repo, sha).get("sha") or sha)
        decision.sha = sha
    red = None
    pending = False
    for workflow in config.auto_revert_workflows:
        wcfg = replace(config, main_workflow=workflow)
        verdict = head_verdict(client, wcfg, repo, sha=sha, branch=branch, now=now)
        decision.verdicts.append(f"{workflow}: {verdict.line()}")
        if not verdict.readable and any("HTTP 404" in reason for reason in verdict.reasons):
            # A required workflow this repository does not have (yet) has no verdict to
            # give; the others still decide. Any other read failure concludes nothing.
            decision.reasons.append(f"{workflow} is not on this repository; it was skipped")
            continue
        if not verdict.readable:
            decision.errors.extend(verdict.reasons)
            decision.reasons.append("nothing is concluded from a forge that cannot be read")
            return decision
        if verdict.verdict == FAILURE and red is None:
            red = (workflow, wcfg, verdict)
        elif verdict.verdict == PENDING:
            pending = True
    if red is None:
        if pending:
            decision.action = WAIT
            decision.reasons.append("a required run on this commit has not finished")
        else:
            decision.reasons.append(
                "not a failure of this commit's own run (green, cancelled or replaced by a newer push): "
                + "; ".join(decision.verdicts)
            )
        return decision

    workflow, wcfg, verdict = red
    decision.workflow, decision.run_id, decision.run_url = workflow, verdict.run_id, verdict.run_url
    decision.failing_checks = list(verdict.failing_checks)
    info = client.commit(repo, sha)
    decision.subject = _first_line(str(info.get("message") or ""))
    decision.parents = list(info.get("parents") or [])
    decision.pull = pull_number_from_subject(decision.subject)
    decision.author = _change_author(client, repo, info)

    # At most one revert per failure: a commit already reverted on main is left alone.
    head = client.branch_head(repo, branch)
    decision.head = head or sha
    if head and head != sha:
        for later in client.commits_between(repo, sha, head):
            if f"This reverts commit {sha}" in str(later.get("message") or ""):
                decision.reasons.append(f"already reverted on {branch} by {str(later.get('sha'))[:10]}")
                return decision

    # A known flake is re-run once before it counts.
    rows = client.workflow_runs(repo, workflow, branch, per_page=config.main_runs_read)
    runs = parse_runs(rows, repo, now=now)
    run = next((r for r in runs if r.id == verdict.run_id), None)
    healed = next(
        (
            r for r in runs
            if run is not None and r.conclusion == SUCCESS and r.status == "completed" and r.head_sha != sha
            and r.created_at > run.created_at and client.is_ancestor(repo, sha, r.head_sha)
        ),
        None,
    )
    if healed is not None:
        decision.reasons.append(f"{branch} is green again at {healed.head_sha[:10]} ({healed.url})")
        return decision
    if not decision.failing_checks:
        # Usually a newer attempt has begun, or has passed, since the run was reported red.
        young = run is not None and now < run.created_at + _patience(config)
        decision.action = WAIT if young else ASK
        decision.recommend = f"Open {decision.run_url} and re-run it."
        decision.reasons.append(
            "the run failed but named no failing check; an empty or broken run is not proof the commit broke main"
        )
        return decision
    if run is not None and _judge_attempts(client, config, decision, run, now):
        return decision
    if run is not None and run.run_attempt <= 1 and decision.attempts:
        decision.reasons.append(decision.attempts[0])
    if run is not None:
        store: dict = {}
        tests = escape.main_failure_tests(client, run, wcfg, store)
        record = {"attempt_before": run.run_attempt - 1, "tests": tests, "issues": {}} if run.run_attempt > 1 else None
        reading = flake.classify(
            client, wcfg, run=run, tests=tests, mains=flake.main_runs(runs, wcfg), failures=store, record=record
        )
        decision._reading = reading
        decision.flake = {"verdict": reading.verdict, "tests": list(reading.tests), "reasons": list(reading.reasons)}
        if reading.verdict == flake.CANDIDATE:
            if config.flake_rerun:
                decision.action = RERUN
                decision.reasons.append("looks like a known flake; its failed jobs are re-run once before it counts")
            else:
                decision.action = ASK
                decision.reasons.append("looks like a flake and ci_health.flake_rerun is off; a person decides")
            return decision
        if reading.verdict == flake.RERUN_REQUESTED:
            decision.action = WAIT
            decision.reasons.append("the flake re-run has not finished")
            return decision
        if reading.verdict == flake.FLAKE:
            decision.reasons.append("passed when its failed jobs were re-run: a flake, not a breaking commit")
            return decision
        if reading.verdict == flake.UNCLASSIFIED and reading.tests:
            decision._unsure = "whether this is a flake could not be told: " + "; ".join(reading.reasons)

    # Bisect over the commits since the last green head of this workflow.
    greens = sorted(
        (r for r in runs if r.status == "completed" and r.conclusion == SUCCESS and r.head_sha != sha),
        key=lambda r: r.created_at,
        reverse=True,
    )
    green = next((r.head_sha for r in greens if client.is_ancestor(repo, r.head_sha, sha)), "")
    if not green:
        decision.action = ASK
        decision.reasons.append(
            f"no green {workflow} head before this commit in the last {len(runs)} runs; where main broke is not known"
        )
        return decision
    decision.last_green = green
    commits = _first_parent_chain(client, repo, green, decision.head, config.auto_revert_max_chain)
    if commits is None:
        decision.action = ASK
        decision.reasons.append(
            f"the last green head {green[:10]} is not within {config.auto_revert_max_chain} first-parent commits; "
            "where main broke is ambiguous"
        )
        return decision
    landings = MR.landings_between(commits, lambda one: _own_verdict(runs, one))
    return _settle(
        client, config, decision, landings, runs=runs, lock=lock, now=now, findings=findings, tags=tags,
    )


def _own_verdict(runs, sha: str) -> str | None:
    """What this commit's own runs said: ``None`` when it never had one, empty when none finished."""
    own = sorted((r for r in runs if r.head_sha == sha), key=lambda r: (r.created_at, r.run_attempt), reverse=True)
    if not own:
        return None
    for run in own:
        if run.status == "completed" and run.conclusion == SUCCESS:
            return SUCCESS
        if run.status == "completed" and run.conclusion in detect.RED:
            return FAILURE
    return ""


def _settle(client, config, decision, landings, *, runs, lock, now, findings, tags) -> RevertDecision:
    """Decide between the landings since the last green head, from CI's word or from ``findings``."""
    sha, rules = decision.sha, config.restore
    at = next((i for i, landing in enumerate(landings) if any(c.get("sha") == sha for c in landing.commits)), None)
    if at is None:
        decision.action = ASK
        decision.reasons.append(f"{sha[:10]} is not on the first-parent line of {config.default_branch}; where main broke is ambiguous")
        return decision
    reds = [r for r in runs if r.status == "completed" and r.conclusion in detect.RED]
    heads = {str(c.get("sha")) for landing in landings for c in landing.commits}
    since = min((r.created_at for r in reds if r.head_sha in heads), default=now)
    due = since + timedelta(minutes=rules.after_minutes)
    decision.red_since, decision.restore_at = since.isoformat(), due.isoformat()

    earlier = next((landing for landing in landings[:at] if landing.verdict == FAILURE), None)
    # A red revert has no earlier run to wait for: the commit it mended is the earlier red.
    if earlier is not None and now < due and not is_revert(landings[at].message):
        url = next((r.url for r in reds if r.head_sha == earlier.head), "")
        decision.reasons.append(
            f"main's failure predates this commit: {earlier.head[:10]} was already red ({url}); "
            "that commit's own run decides"
        )
        return decision
    decision.untested = [landing.head for landing in landings[:-1] if not landing.verdict]

    tests = list(decision._blame_tests or decision.flake.get("tests") or [])
    if not tests:
        decision.action = ASK
        decision.reasons.append("no failing test is named, so nothing can be shown to have broken main")
        return decision
    suspects: list[int] = []
    for index, landing in enumerate(landings):
        try:
            for commit in landing.commits:
                landing.files += [f for f in client.commit_files(decision.repo, str(commit["sha"])) if f not in landing.files]
        except CIClientError as exc:
            decision._unsure = f"the files of {landing.name()} could not be read ({exc})"
            continue
        result = _blame(decision, tests, landing)
        if result.blamed:
            suspects.append(index)
        if index == at:
            # Evidence about a failure that is not known to repeat is no blame.
            decision.blamed = [] if decision._unsure else [item.to_dict() for item in result.blamed]
            decision.cleared = [item.to_dict() for item in result.cleared]

    def barred(landing: MR.Landing) -> str:
        return MR.protected(landing, rules, release_prefixes=config.release_branch_prefixes, tags=tags)

    context = _Context(client, config, decision, landings, barred, lock, now, due)
    only = landings[0] if len(landings) == 1 else None
    # Nothing else landed since green, so taking it off gives back the tree CI already passed. Without a
    # job to run tests in, a blamed landing is still taken off from under later ones, as it always was.
    alone = only is not None or (at == 0 and not rules.probe)
    if findings is None and alone and decision.blamed and not decision._unsure and not is_revert(landings[0].message):
        decision.reasons.append("blamed: " + "; ".join(f"{b['test']} ({b['why']})" for b in decision.blamed))
        return context.revert(
            [0], f"{sha[:10]} is the first red commit after the last green head {decision.last_green[:10]}, and the failure is real"
        )
    if only is None:
        why = "ambiguous: more than one landing since the last green head " + decision.last_green[:10] + ": " + ", ".join(
            landing.name() for landing in landings
        )
    elif decision._unsure:
        why = decision._unsure
    elif is_revert(only.message):
        why = "this commit is itself a revert"
    else:
        why = f"{len(tests)} test(s) still fail and none touches what this merge changed"
    decision.reasons.append(why)
    if findings is not None:
        return _conclude(context, findings)
    if not rules.probe:
        return context.ask(f"Revert the landing that broke {config.default_branch}, or land a fix labelled {FIXES_MAIN}.")
    decision.action = PROBE
    decision.reasons.append(f"the failing test(s) are run on the candidates to find out ({len(tests)} test(s), {len(landings)} landing(s))")
    decision.plan = MR.Plan(
        repo=decision.repo,
        green=decision.last_green,
        head=decision.head,
        landings=[
            {"head": landing.head, "commits": [[str(c["sha"]), _mainline(c)] for c in landing.commits]} for landing in landings
        ],
        tests=tests[: rules.probe_max_tests],
        suspects=suspects,
        max_runs=rules.probe_max_runs,
        max_minutes=rules.probe_max_minutes,
        prepare=rules.probe_prepare,
    ).to_dict()
    return decision


def _mainline(commit: dict) -> int | None:
    return 1 if len(commit.get("parents") or []) > 1 else None


@dataclass
class _Context:
    """What every ending needs. Each ending checks its own limits, so none can be skipped."""

    client: Any
    config: CIHealthConfig
    decision: RevertDecision
    landings: list[MR.Landing]
    barred: Callable[[MR.Landing], str]
    lock: Any
    now: datetime
    due: datetime

    def ask(self, recommend: str) -> RevertDecision:
        self.decision.action, self.decision.recommend = ASK, recommend
        return self.decision

    def wait(self, reason: str) -> RevertDecision:
        self.decision.action = WAIT
        self.decision.reasons.append(reason)
        return self.decision

    def _repair(self) -> dict | None:
        read = getattr(self.client, "repairs", None)
        if read is None:
            return None
        try:
            rows = read(self.decision.repo, FIXES_MAIN)
        except CIClientError:
            return {"number": 0, "checks": "unreadable"}
        return next((row for row in rows if row.get("checks") in ("passing", "running")), None)

    def revert(self, chosen: Sequence[int], why: str, *, restore: bool = False) -> RevertDecision:
        """Take the landings at ``chosen`` off main, unless a limit says otherwise."""
        decision, rules, branch = self.decision, self.config.restore, self.config.default_branch
        picked = [self.landings[i] for i in sorted(chosen, reverse=True)]
        names = ", ".join(landing.name() for landing in picked)
        bars = [why_not for why_not in (self.barred(landing) for landing in picked) if why_not]
        if bars:
            decision.reasons.append(f"{why}; it is not reverted: " + "; ".join(bars))
            return self.ask(f"Land a fix for {names} labelled {FIXES_MAIN}; it lands alone while {branch} is red.")
        made = MR.reverts_made(self.landings)
        if made >= rules.max_reverts:
            decision.reasons.append(
                f"{why}; RIVET already made {made} revert(s) since the last green head and stops at {rules.max_reverts}"
            )
            return self.ask(f"Land a fix labelled {FIXES_MAIN}, or revert {names} by hand.")
        repair = self._repair()
        latest = self.due + timedelta(minutes=rules.repair_grace_minutes)
        if repair is not None and self.now < latest:
            said = (
                f"#{repair['number']} says it fixes {branch} and its checks are {repair['checks']}"
                if repair["number"]
                else f"whether a pull request labelled {FIXES_MAIN} is on its way could not be read"
            )
            return self.wait(f"{why}; not reverted yet: {said}. It has until {latest:%H:%MZ}")
        if self.lock is not None:
            describe = getattr(self.lock, "describe", None)
            decision.lock = describe() if callable(describe) else str(self.lock)
            decision.action = HELD
            decision.reasons.append(f"would revert, but nothing is reverted while the release lock is held: {decision.lock}")
            return decision
        for landing in picked:
            last = landing.commits[-1]
            decision.reverting.append(
                {
                    "sha": landing.head,
                    "commits": [[str(c["sha"]), _mainline(c)] for c in reversed(landing.commits)],
                    "pull": landing.pull,
                    "subject": landing.subject,
                    "author": decision.author if landing.head == decision.sha else _change_author(self.client, decision.repo, last),
                }
            )
        decision.action, decision.restore = REVERT, restore
        decision.reasons.append(why)
        return decision


def _conclude(context: _Context, found: MR.Findings) -> RevertDecision:
    """Turn what the runs of the failing tests showed into one ending."""
    decision, config, landings = context.decision, context.config, context.landings
    branch, rules = config.default_branch, config.restore
    if found.head and (found.head, found.green) != (decision.head, decision.last_green):
        return context.wait(f"{branch} moved while the tests ran; its new head {decision.head[:10]} is judged on its own run")
    decision.findings = found.to_dict()
    if found.not_ours:
        decision.reasons.append(
            f"also fails on the last green head {found.green[:10]}, so nothing that landed since broke it "
            "(an outage, a dependency release, the date, or a flaky test): " + ", ".join(found.not_ours)
        )
        if not found.ours:
            decision.action = NOT_OURS
            decision.recommend = (
                f"Fix or quarantine {', '.join(found.not_ours[:3])}"
                + (f" and {len(found.not_ours) - 3} more" if len(found.not_ours) > 3 else "")
                + f" in a pull request labelled {FIXES_MAIN}."
            )
            return decision
    unsettled = found.unsettled
    if found.head_passes:
        if decision.head != decision.sha:
            return context.wait(
                f"the failing test(s) pass on {branch}'s head {decision.head[:10]}, which landed later: "
                "a repair is already in, and that head's own run decides"
            )
        if not decision._repeated and len(decision.attempts) == 1 and decision._reading is not None and config.flake_rerun:
            decision.action = RERUN
            decision._reading.verdict = flake.CANDIDATE
            decision.reasons.append("it failed once in CI and passes when run alone: the failed jobs are re-run once")
            return decision
        if not decision._repeated:
            decision.action = NOT_OURS
            decision.reasons.append("the failing test(s) pass when run again on the same commit: a flaky test")
            decision.recommend = f"Fix or quarantine {found.ours[0]}."
            return decision
        unsettled = "the failing test(s) failed twice in CI and pass when run alone, so no single landing could be shown to break them"
    if found.culprits and found.proven:
        chosen = sorted(set(found.culprits.values()))
        shown = "; ".join(
            f"{landings[i].name()} broke " + ", ".join(t for t, where in found.culprits.items() if where == i) for i in chosen
        )
        return context.revert(
            chosen,
            f"shown by running the failing test(s): {shown}. They pass before it, fail after it, and pass on "
            f"{branch}'s head without it",
        )
    decision.reasons.append("the culprit is not settled: " + (unsettled or "the tests could not be run"))
    if not found.green_passes or not (decision._repeated or found.culprits):
        # Whether the last green head still passes, or whether this failure is one, is not known: a guess.
        if context.now < context.due + timedelta(minutes=rules.repair_grace_minutes):
            return context.wait("the failing test(s) are run again on the next judgement")
        return context.ask(f"Land a fix labelled {FIXES_MAIN}, or revert the landing that broke {branch}.")
    if context.now < context.due:
        return context.wait(
            f"{branch} is restored to {decision.last_green[:10]} at the first check after {context.due:%Y-%m-%d %H:%MZ} "
            f"unless it is green, or a pull request labelled {FIXES_MAIN} is green or running"
        )
    return context.revert(
        range(len(landings)),
        f"{branch} has been red since {decision.red_since[:16]}Z: every landing since the last green head "
        f"{decision.last_green[:10]} is taken off, which gives back the tree CI passed",
        restore=True,
    )


def _patience(config: CIHealthConfig) -> timedelta:
    """How long an answer that may still change is waited for before a person is asked."""
    return timedelta(minutes=config.restore.after_minutes + config.restore.repair_grace_minutes)


def _judge_attempts(client: CIClient, config: CIHealthConfig, decision: RevertDecision, run, now: datetime) -> bool:
    """Judge what each attempt produced (#2037). True when that settles the decision.

    A run with no test result (runner killed, job cancelled or timed out by the platform) is
    never a failure of the commit: it is re-run once and only the re-run is judged. A revert
    needs the same failing test in the first run and in the re-run; two different failures are
    not a repeat.
    """
    last = run_attempts.read_current(client, decision.repo, run.id)
    named = last.kind == run_attempts.TESTS
    decision._blame_named = dict(last.paths)
    if run.run_attempt <= 1:
        if named:
            # Every failed job was read, the unit shards each on their own; say which shard named what.
            decision.attempts = [run_attempts.describe(last, "the run")]
            return False
        decision.attempts = [run_attempts.describe(last, "the run")]
        reading = flake.FlakeReading(
            repo=run.repo, run_id=run.id, sha=run.head_sha, run_url=run.url, tests=[],
            verdict=flake.CANDIDATE, run_attempt=run.run_attempt,
        )
        reading.reasons = ["red without a named failing test: not counted as a failure of this commit"]
        decision._reading = reading
        note = (
            f"{decision.attempts[0]}. A red run without a named failing test is no test result and says nothing about "
            "this commit, so it is not counted as a failure: the failed jobs are re-run once and only the re-run is judged"
        )
        if config.flake_rerun:
            decision.action = RERUN
            decision.reasons.append(note)
        else:
            decision.action = ASK
            decision.reasons.append(note + "; ci_health.flake_rerun is off, so a person decides")
        return True
    first = run_attempts.read_attempt(client, decision.repo, run.id, 1)
    if first.kind == run_attempts.UNREADABLE and named:
        decision.reasons.append(f"the first run could not be compared with the re-run ({first.detail})")
        return False
    decision.attempts = [
        run_attempts.describe(first, "the first run"),
        run_attempts.describe(last, "the re-run"),
    ]
    unlisted = last.kind == run_attempts.UNREADABLE and last.detail == run_attempts.NO_FAILED_JOB
    if unlisted and now < run.created_at + _patience(config):
        decision.action = WAIT
        decision.reasons.append(
            "the run says it failed and its latest attempt lists no failed job: another attempt has started or passed, "
            "and that attempt decides"
        )
        return True
    if not named and last.kind == run_attempts.NO_RESULT:
        decision.action = NOT_OURS
        decision.recommend = "Look at the runners: re-run the failed jobs once they are healthy."
        decision.reasons.append(
            "main is red without a named failing test, so nothing is reverted: the platform ended the run twice. "
            + "; ".join(decision.attempts) + "."
        )
        return True
    if not named:
        decision.action = ASK
        decision.recommend = f"Open {decision.run_url}, fix the failing step, and land the fix labelled {FIXES_MAIN}."
        decision.reasons.append(
            "main is red without a named failing test, so nothing is reverted: a revert needs a failing test that "
            "touches this merge, and none is named. " + "; ".join(decision.attempts) + "."
        )
        return True
    if first.kind != run_attempts.TESTS:
        # One result is not a repeat: the tests are run before anything is decided.
        decision._blame_tests = list(last.tests)
        decision._unsure = "; ".join(decision.attempts) + ". The first run is not counted, and one failure is not a repeat"
        return False
    repeated = [test for test in last.tests if test in first.tests]
    decision._blame_named = {**dict(first.paths), **dict(last.paths)}
    if not repeated:
        decision._blame_tests = list(last.tests)
        decision._unsure = "two different failures are not a repeat: " + "; ".join(decision.attempts)
        return False
    decision._repeated = True
    decision._blame_tests = repeated
    decision.attempts.append("the same test failed in the first run and in the re-run: " + ", ".join(repeated))
    return False


def _blame(decision: RevertDecision, tests: Sequence[str], landing: MR.Landing):
    """Which of ``tests`` static evidence ties to ``landing``. It orders the search; it settles nothing alone
    unless ``landing`` is the only one since the last green head."""
    read_source, selector = decision._blame_inputs or (None, None)
    parents = landing.commits[0].get("parents") or []
    return blame_tests(
        tests, landing.files, read_source=read_source, selector=selector,
        base_sha=str(parents[0]) if parents else "", head_sha=landing.head, named=decision._blame_named,
    )


def _evidence_lines(decision: RevertDecision) -> list[str]:
    """Blamed and not-blamed tests with the reason for each: what the revert or ask rests on."""
    lines: list[str] = [f"Runs: {text}" for text in decision.attempts]
    for reason in decision.flake.get("reasons") or []:
        lines.append(f"Evidence: {reason}")
    if decision.blamed:
        lines.append("Blamed tests:")
        lines += [f"- {item['test']}: {item['why']}" for item in decision.blamed]
    if decision.cleared:
        lines.append("Not blamed:")
        lines += [f"- {item['test']}: {item['why']}" for item in decision.cleared]
    return lines


def _several_message(decision: RevertDecision, config: CIHealthConfig) -> str:
    branch, rows = config.default_branch, decision.reverting
    head = (
        f"Revert {len(rows)} landing(s): restore {branch} to {decision.last_green[:10]}"
        if decision.restore
        else f"Revert {len(rows)} landings that broke {branch}"
    )
    checks = ", ".join(decision.failing_checks) or "a required check"
    lines = [head, ""]
    lines += [f"This reverts commit {sha}." for row in rows for sha, _ in row["commits"]]
    lines += ["", f"{checks} failed in {decision.workflow} ({decision.run_url}).", "", *decision.reasons, ""]
    lines += [f"- {row['subject']}" + (f" (@{row['author']})" if row["author"] else "") for row in rows]
    lines += ["", *_evidence_lines(decision), ""]
    lines += [f"{MR.TRAILER} {row['sha']}" for row in rows]
    lines.append(f"Bypass-Reason: automatic revert to mend a red {branch} ({decision.run_url})")
    return "\n".join(lines) + "\n"


def revert_message(decision: RevertDecision, config: CIHealthConfig) -> str:
    """The commit message. One landing that is the red commit itself keeps the plain git form."""
    if decision.reverting and (len(decision.reverting) > 1 or decision.reverting[0]["sha"] != decision.sha
                               or len(decision.reverting[0]["commits"]) > 1):
        return _several_message(decision, config)
    checks = ", ".join(decision.failing_checks) or "a required check"
    flake_note = (
        "its failure repeated when the failed jobs were re-run"
        if decision.flake.get("verdict") == flake.REAL and decision.flake.get("tests")
        else "the failure was confirmed as real"
    )
    author = f"@{decision.author}" if decision.author else "unknown (no forge login on the commit)"
    return (
        f'Revert "{decision.subject or decision.sha}"\n\n'
        f"This reverts commit {decision.sha}.\n\n"
        f"Main went red on this commit: {checks} failed in {decision.workflow} ({decision.run_url}).\n"
        f"Author: {author}\n\n"
        f"Reverted automatically (ADR-257 D6): {flake_note}, and it is the first red commit after "
        f"the last green head {decision.last_green[:10]}.\n\n"
        + "\n".join(_evidence_lines(decision))
        + ("\n\n" if _evidence_lines(decision) else "")
        + f"Auto-Revert-Of: {decision.sha}\n"
        f"Bypass-Reason: automatic revert of {decision.sha[:10]}, which turned {config.default_branch} red "
        f"({decision.run_url})\n"
    )


def _taken_off(decision: RevertDecision) -> str:
    rows = decision.reverting
    return ", ".join(f"#{row['pull']}" if row["pull"] else str(row["sha"])[:10] for row in rows) or decision.sha[:10]


def _ask_body(decision: RevertDecision) -> str:
    checks = ", ".join(decision.failing_checks) or "no check named"
    by = f"`{decision.revert_sha[:10]}` (`{decision.revert_sha}`)"
    alone = len(decision.reverting) == 1 and decision.reverting[0]["sha"] == decision.sha
    if not decision.revert_sha:
        what = "It was **not** reverted; a person decides."
        need = decision.recommend or "Revert it, fix it forward, or say why main's red is not this commit's."
    elif alone:
        what = f"It was reverted automatically by {by}."
        need = "Nothing to mend main. Fix the failure and land the change again."
    else:
        what = f"Main was mended automatically by {by}, which reverts {_taken_off(decision)}."
        need = "Nothing to mend main. The reverted work is kept on its own issue."
    lines = [
        incidents.sha_marker(decision.sha),
        *([incidents.spell_marker(decision.last_green)] if decision.last_green else []),
        incidents.judged_marker(decision.head or decision.sha),
        f"Main went red on `{decision.sha}`"
        + (f", pull request #{decision.pull}" if decision.pull else "")
        + (f" ({decision.subject})" if decision.subject else "")
        + (f", by @{decision.author}" if decision.author else "")
        + ".",
        "",
        f"- Failing: {checks} in `{decision.workflow}` ({decision.run_url or 'no run'})",
        f"- {what}",
        "",
        f"**Needed from you:** {need}",
        "",
        "What was found:",
        *[f"- {reason}" for reason in decision.reasons],
        *(["", *_evidence_lines(decision)] if decision.blamed or decision.cleared or decision.attempts else []),
    ]
    return "\n".join(lines)


def _ask(client: CIClient, config: CIHealthConfig, decision: RevertDecision, *, sender: Callable | None) -> None:
    """Keep the one issue for this red spell. It asks once: a later answer to the same question edits it silently."""
    repo = decision.repo
    body = _ask_body(decision)
    known = False
    try:
        existing = incidents.find(client, config, repo, sha=decision.sha, green=decision.last_green, asking=not decision.revert_sha)
        if existing is not None:
            number = int(existing.get("number") or 0)
            decision.ask_url = str(existing.get("html_url") or "")
            known = not decision.revert_sha
            if known:
                client.edit_issue(repo, number, body=body)
            else:
                client.comment_issue(repo, number, body)
            decision.writes.append({"action": "ask_known" if known else "ask_comment", "number": number})
        else:
            where = decision.sha[:10] + (f" (#{decision.pull})" if decision.pull else "")
            title = (
                f"Main went red on {where}; it was reverted automatically"
                if decision.revert_sha
                else f"Main went red on {where}; {incidents.ASKS}"
            )
            assignees = [decision.author] if decision.author else list(config.incident_assignees)
            made = _create(client, config, repo, title, body, labels=config.auto_revert_labels, assignees=assignees)
            decision.ask_url = str(made.get("html_url") or "")
            decision.writes.append({"action": "ask_open", "number": int(made.get("number") or 0)})
    except CIClientError as exc:
        decision.errors.append(f"the ask was not opened: {exc}")
    if known:
        return
    recipients = ((f"@{decision.author}:github",) if decision.author else ()) + tuple(config.notify_recipients)
    alert = Alert(
        "auto_revert",
        "high",
        f"Main went red on {decision.sha[:10]}" + (f" ({decision.subject})" if decision.subject else ""),
        f"reverted {_taken_off(decision)} with {decision.revert_sha[:10]}" if decision.revert_sha else "did not revert it",
        "Fix and land it again." if decision.revert_sha else (decision.recommend or "Revert it, fix forward, or say why it is not this commit."),
        f"auto-revert:{decision.sha}:{decision.action}",
        detail=decision.ask_url,
    )
    # The issue above is the delivery that always works: the forge tells its assignee. HERALD's inbox
    # row is written too when this process has a real inbox; a runner has none, and then this says
    # "not sent" and the hourly sweep on a node writes the row (ci_health.report). It never stops a revert.
    for sent in send_alerts([alert], recipients, already_sent=set(), sender=sender):
        decision.writes.append({"action": "notify", "sent": bool(sent.get("sent")), "recipients": list(recipients)})


def _create(client: CIClient, config: CIHealthConfig, repo: str, title: str, body: str, *, labels, assignees) -> dict:
    """Open an issue; when the forge refuses an assignee, fall back to the configured ones."""
    try:
        return client.create_issue(repo, title, body, labels=labels, assignees=assignees)
    except CIClientError:
        return client.create_issue(repo, title, body, labels=labels, assignees=list(config.incident_assignees))


def _keep_work(client: CIClient, config: CIHealthConfig, decision: RevertDecision) -> None:
    """Nothing taken off main is lost: one issue lists every landing, and each pull request is told."""
    rows, short = decision.reverting, decision.revert_sha[:10]
    lines = [
        f"<!-- loop-auto-revert:reland={decision.revert_sha} -->",
        f"`{decision.revert_sha}` took this work off `{config.default_branch}` to mend it ({decision.run_url}).",
        "",
        "A merged branch cannot simply be merged again. For each one, on a new branch from "
        f"`{config.default_branch}`: run the command, add the fix, and open a pull request. Tick it when it has landed.",
        "",
    ]
    for row in rows:
        picks = " && ".join(
            f"git cherry-pick {f'-m {mainline} ' if mainline else ''}{sha}" for sha, mainline in reversed(row["commits"])
        )
        lines.append(f"- [ ] {row['subject']}" + (f" (@{row['author']})" if row["author"] else "") + f": `{picks}`")
    if decision.restore:
        lines += ["", "Which of these broke it was not settled, so any of them may be fine as it was."]
    authors = list(dict.fromkeys(row["author"] for row in rows if row["author"] and not row["author"].endswith("[bot]")))
    try:
        made = _create(
            client, config, decision.repo, f"Land again: {_taken_off(decision)}, reverted from {config.default_branch}",
            "\n".join(lines), labels=config.restore.reland_labels, assignees=authors or list(config.incident_assignees),
        )
        decision.reland_url = str(made.get("html_url") or "")
        decision.writes.append({"action": "reland_open", "number": int(made.get("number") or 0)})
    except CIClientError as exc:
        decision.errors.append(f"the issue that keeps the reverted work was not opened: {exc}")
    for row in rows:
        if not row["pull"]:
            continue
        try:
            client.comment_issue(
                decision.repo,
                int(row["pull"]),
                f"RIVET took this off `{config.default_branch}` with {decision.revert_sha} to mend a red "
                f"`{config.default_branch}`. It is kept on {decision.reland_url or decision.ask_url or 'its incident'}, "
                "with the command to land it again.",
            )
            decision.writes.append({"action": "reland_notice", "number": int(row["pull"])})
        except CIClientError as exc:
            decision.errors.append(f"#{row['pull']} was not told that {short} reverted it: {exc}")


def _record_not_ours(client: CIClient, config: CIHealthConfig, decision: RevertDecision) -> None:
    lines = [
        f"- Failing: {', '.join(decision.failing_checks) or 'no check named'} ({decision.run_url or 'no run'})",
        *[f"- {reason}" for reason in decision.reasons],
        f"- **Recommended:** {decision.recommend}",
    ]
    try:
        done = incidents.record_not_ours(client, config, decision.repo, head=decision.head or decision.sha, lines=lines)
        decision.ask_url = str(done.pop("url", ""))
        decision.writes.append(done)
    except CIClientError as exc:
        decision.errors.append(f"the incident was not updated: {exc}")


def carry_out(
    client: CIClient,
    config: CIHealthConfig,
    decision: RevertDecision,
    *,
    git: RevertGit | None,
    act: bool,
    sender: Callable | None = None,
    dry_reason: str = "",
    ledger: Any = None,
) -> RevertDecision:
    """Do what ``decision`` says. Without ``act`` nothing is written.

    ``ledger`` is the decision ledger (``lander.decisions``): a revert that was pushed is recorded there.
    """
    if not act:
        decision.dry_run = dry_reason or "dry run"
        return decision
    decision.acted = True
    if decision.action == RERUN and decision._reading is not None:
        wcfg = replace(config, main_workflow=decision.workflow)
        decision.writes.extend(
            flake.act(client, wcfg, [decision._reading], repo=decision.repo, records={}, act=True, allow_rerun=True)
        )
        return decision
    if decision.action == REVERT:
        rows = decision.reverting
        commits = [(str(sha), mainline) for row in rows for sha, mainline in row["commits"]]
        if git is None:
            decision.action = ASK
            decision.reasons.append("no git checkout to revert in")
        else:
            try:
                decision.revert_sha = git.revert_and_push(
                    commits[0][0],
                    mainline=commits[0][1],
                    message=revert_message(decision, config),
                    branch=config.default_branch,
                    commits=commits,
                    expect_head=decision.head,
                    expect_tree_of=decision.last_green if decision.restore else "",
                )
                decision.writes.append({"action": "revert", "sha": decision.revert_sha})
                from axiom.extensions.builtins.release.lander.decisions import record_revert

                for row in rows:
                    record_revert(ledger, replace(decision, sha=row["sha"], subject=row["subject"], author=row["author"]))
            except MainMoved as exc:
                decision.action = WAIT
                decision.reasons.append(f"nothing was pushed: {exc}")
                return decision
            except RevertFailed as exc:
                decision.action = ASK
                decision.recommend = f"Land a fix labelled {FIXES_MAIN}, or revert {_taken_off(decision)} by hand."
                decision.reasons.append(f"the revert did not apply or push: {exc}")
        _ask(client, config, decision, sender=sender)
        if decision.revert_sha:
            _keep_work(client, config, decision)
        return decision
    if decision.action == NOT_OURS:
        _record_not_ours(client, config, decision)
    if decision.action == ASK:
        _ask(client, config, decision, sender=sender)
    return decision


class GitRevert:
    """Revert one commit on a fresh copy of the branch and push it. Never force-pushes."""

    def __init__(self, root: Path, *, remote: str = "origin", env: dict | None = None) -> None:
        self.root = Path(root)
        self.remote = remote
        self.env = env

    def _git(self, *args: str) -> str:
        if any(a.startswith(("--force", "+")) or a == "-f" for a in args):
            raise RevertFailed("force flags are not allowed here")
        done = subprocess.run(
            ["git", *args],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
            stdin=subprocess.DEVNULL,
        )
        if done.returncode != 0:
            detail = (done.stderr or done.stdout or "").strip().splitlines()
            raise RevertFailed(f"git {args[0]}: {detail[-1] if detail else done.returncode}")
        return done.stdout.strip()

    def revert_and_push(
        self,
        sha: str,
        *,
        mainline: int | None,
        message: str,
        branch: str,
        commits: Sequence[tuple[str, int | None]] = (),
        expect_head: str = "",
        expect_tree_of: str = "",
    ) -> str:
        """One commit that reverts ``commits`` (newest first; default: ``sha`` alone), pushed onto ``branch``.

        ``expect_head``: the head this was decided on; a branch that moved since raises ``MainMoved``.
        ``expect_tree_of``: the commit whose files the result must equal exactly, or nothing is pushed.
        """
        if self._git("status", "--porcelain", "--untracked-files=no"):
            raise RevertFailed("this checkout has uncommitted changes")
        self._git("fetch", "-q", self.remote, branch)
        self._git("checkout", "-q", "--detach", f"{self.remote}/{branch}")
        start = self._git("rev-parse", "HEAD")
        if expect_head and start != expect_head:
            raise MainMoved(f"{branch} moved from {expect_head[:10]} to {start[:10]}")
        try:
            for one, line in commits or ((sha, mainline),):
                self._git("revert", "--no-edit", "--no-commit", *(["-m", str(line)] if line else []), one)
            if expect_tree_of:
                made, wanted = self._git("write-tree"), self._git("rev-parse", f"{expect_tree_of}^{{tree}}")
                if made != wanted:
                    raise RevertFailed(f"the result is not the tree of {expect_tree_of[:10]}")
        except RevertFailed:
            # Only this job's own checkout: back to the head it started from.
            self._git("reset", "-q", "--hard", start)
            raise
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as handle:
            handle.write(message)
            path = handle.name
        try:
            self._git("commit", "-q", "-F", path)
        finally:
            Path(path).unlink(missing_ok=True)
        new = self._git("rev-parse", "HEAD")
        try:
            self._git("push", "-q", self.remote, f"HEAD:refs/heads/{branch}")
        except RevertFailed as exc:
            self._git("fetch", "-q", self.remote, branch)
            now = self._git("rev-parse", f"{self.remote}/{branch}")
            if now != start:
                raise MainMoved(f"{branch} moved to {now[:10]} while the revert was made") from exc
            raise
        return new


__all__ = [
    "ASK",
    "HELD",
    "NONE",
    "NOT_OURS",
    "PROBE",
    "RERUN",
    "REVERT",
    "WAIT",
    "GitRevert",
    "GitTags",
    "MainMoved",
    "RevertDecision",
    "RevertFailed",
    "carry_out",
    "decide",
    "is_revert",
    "revert_message",
]
