#!/usr/bin/env python3
"""Tell the owners when RIVET holds or escalates a pull request.

The lander records an escalation on the runner. That file is gone when the
job ends. This wrapper keeps the queue in GitHub: one sticky comment on the
pull request, the ``rivet:waiting`` label, and one issue named
``RIVET: needs <owner>``. A later run finds the comment by its marker.

``RELEASE_FIX_WEBHOOK_URL`` and ``RELEASE_FIX_WEBHOOK_KEY`` are read by the
lander and are unset. This script does not create them.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rivet_approval  # noqa: E402
import rivet_charts  # noqa: E402
import rivet_queue  # noqa: E402
import rivet_relay  # noqa: E402

# Set by configure(). The owners are the GitHub logins (a comma-separated list) who get the
# "needs" issue and whose /rivet commands are honoured. Empty means nobody is. The issue title
# names the first one, so a list that starts with the old single owner finds its old issue.
ASSIGNEE = ""
OWNERS: tuple[str, ...] = ()
ISSUE_TITLE = "RIVET: needs owner"
MARKER = "<!-- rivet-needs-owner -->"
_STATE = re.compile(r"<!-- rivet-needs-owner-state (.*?) -->", re.S)


def _state_prefix(marker: str) -> str:
    return marker.removesuffix("-->").rstrip() + "-state"


def owners_of(text: str) -> tuple[str, ...]:
    """The logins in a comma-separated list: trimmed, empty entries dropped, and a login
    repeated in another case kept once, in its first spelling."""
    seen: dict[str, str] = {}
    for item in (text or "").split(","):
        login = item.strip()
        if login and login.lower() not in seen:
            seen[login.lower()] = login
    return tuple(seen.values())


def _needs_title(owners: tuple[str, ...]) -> str:
    """Keyed to the first owner, so adding owners after the first keeps the same issue."""
    return f"RIVET: needs {owners[0] if owners else 'owner'}"


def _as_owner(login: str) -> str:
    """The configured spelling of the owner ``login`` is, else ``login`` itself."""
    for owner in OWNERS:
        if owner.lower() == login.strip().lower():
            return owner
    return login.strip()


def configure(*, owner: str, issue_title: str = "", marker: str = "") -> None:
    """Set the owners, issue title and sticky marker for this run."""
    global ASSIGNEE, OWNERS, ISSUE_TITLE, MARKER, _STATE
    OWNERS = owners_of(owner)
    ASSIGNEE = ",".join(OWNERS)
    ISSUE_TITLE = issue_title.strip() or _needs_title(OWNERS)
    MARKER = marker.strip() or "<!-- rivet-needs-owner -->"
    _STATE = re.compile(re.escape(_state_prefix(MARKER)) + r" (.*?) -->", re.S)


_VERBS = {"merge", "option", "hold", "rerun", "close", "exempt", "approve"}
_VIEW_FIELDS = ",".join(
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
        "url",
        "body",
        "additions",
        "deletions",
        "files",
        "statusCheckRollup",
        "reviewRequests",
        "reviews",
        "latestReviews",
        "comments",
        "commits",
        "state",
    )
)


@dataclass(frozen=True)
class Cmd:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class CheckView:
    name: str
    conclusion: str
    url: str
    run_id: str
    #: Names of steps that failed inside this job. Empty when unread or none failed.
    failed_steps: tuple[str, ...] = ()


@dataclass(frozen=True)
class CommentView:
    body: str
    author: str
    created_at: datetime
    comment_id: int | None = None


@dataclass(frozen=True)
class PullSnapshot:
    number: int
    title: str
    body: str
    url: str
    labels: tuple[str, ...]
    files: tuple[str, ...]
    created_at: datetime
    head_sha: str
    author: str
    checks: tuple[CheckView, ...]
    comments: tuple[CommentView, ...]
    #: The last commit or the last comment from a person. RIVET's own comments, labels and
    #: other bots' are not activity. None when it could not be read.
    last_activity_at: datetime | None = None


@dataclass(frozen=True)
class Outcome:
    status: str
    reason: str


@dataclass(frozen=True)
class WaitingRow:
    number: int
    title: str
    url: str
    waited_seconds: int
    urgent: bool
    blocking: str


@dataclass(frozen=True)
class Option:
    key: str
    title: str
    tradeoff: str
    action: str


@dataclass(frozen=True)
class Blocker:
    """An older pull request a batching gate counted against this one."""

    number: int
    title: str
    url: str
    state: str  # landing, failing, draft, conflicted, held, closed, unknown


@dataclass(frozen=True)
class BatchingHold:
    """The only failing checks are the batching gate. ``blockers`` may be empty."""

    checks: tuple[CheckView, ...]
    blockers: tuple[Blocker, ...]


@dataclass(frozen=True)
class Decision:
    sticky: str | None
    fresh: str | None
    rerun_run_ids: tuple[str, ...]
    escalate: bool
    check: dict | None
    add_labels: tuple[str, ...]
    remove_labels: tuple[str, ...]


@dataclass(frozen=True)
class ReminderConfig:
    assignee: str
    issue_title: str
    sticky_marker: str
    waiting_label: str
    remind_after_hours: int
    urgent_remind_after_hours: int
    urgent_labels: tuple[str, ...]
    urgent_words: tuple[re.Pattern[str], ...]
    urgent_paths: tuple[re.Pattern[str], ...]
    rerun_check_names: tuple[str, ...]
    check_name: str
    claim_label: str
    claim_ttl_s: int
    foreign_claim_labels: tuple[str, ...] = ()
    rerun_cancelled: bool = True
    batching_check_names: tuple[str, ...] = ("batching",)
    batch_exempt_label: str = "batch-exempt"
    #: Sweep for abandoned pull requests (``[stale]``). 0 is off. Warn after ``stale_warn_days``
    #: without activity, close after ``stale_close_days`` and a grace period since the warning.
    stale_warn_days: int = 0
    stale_close_days: int = 0
    stale_keep_labels: tuple[str, ...] = ("keep-open", "hold: owner review", "do-not-merge")
    #: Fresh comments that mention the owner for one hold. After them the hold stays on the
    #: "needs" issue and in the sticky comment, and nobody is mentioned again until it changes.
    max_reminders: int = 1
    #: ``[chat_approval] mode`` is live: a yes in the owner's own chat session also settles it.
    chat_approvals: bool = False

    @property
    def owners(self) -> tuple[str, ...]:
        """``assignee`` as a list of logins; the first names the issue."""
        return owners_of(self.assignee)


def owner_approvers(config: ReminderConfig, lander: object) -> tuple[str, ...]:
    """Every owner, then the lander's ``[raci] approvers``, each login once."""
    seen: dict[str, str] = {}
    for login in (*config.owners, *getattr(lander, "approvers", ())):
        if login and login.lower() not in seen:
            seen[login.lower()] = login
    return tuple(seen.values())


def _aware(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _parse_time(value: str) -> datetime:
    text = value.strip().replace("Z", "+00:00")
    return _aware(datetime.fromisoformat(text))


def author_allowed(login: str, allowed: str | None = None) -> bool:
    """Only an owner, any of them. With no owner configured nobody is allowed."""
    who = {name.lower() for name in owners_of(ASSIGNEE if allowed is None else allowed)}
    return login.strip().lower() in who


def parse_command(body: str) -> tuple[str, str] | None:
    """First ``/rivet`` line. Unknown verbs and trailing words are ignored."""
    for line in (body or "").splitlines():
        stripped = line.strip()
        if not stripped.lower().startswith("/rivet"):
            continue
        parts = stripped.split()
        if len(parts) < 2 or parts[0].lower() != "/rivet":
            continue
        verb = parts[1].lower()
        if verb not in _VERBS:
            return None
        if verb in {"hold", "exempt", "approve"}:
            reason = stripped.split(maxsplit=2)[2].strip() if len(parts) >= 3 else ""
            return (verb, reason)
        if verb == "option":
            if len(parts) != 3:
                return None
            return ("option", parts[2])
        if len(parts) != 2:
            return None
        return (verb, "")
    return None


def encode_state(state: dict) -> str:
    payload = json.dumps(state, sort_keys=True, separators=(",", ":"))
    return f"{_state_prefix(MARKER)} {payload} -->"


def parse_state(body: str) -> dict:
    match = _STATE.search(body or "")
    if not match:
        return {}
    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def state_from_comments(comments: tuple[CommentView, ...]) -> dict:
    for comment in comments:
        if MARKER in comment.body:
            found = parse_state(comment.body)
            if found:
                return found
    return {}


def _sentences(body: str) -> list[str]:
    text = re.sub(r"<!--.*?-->", " ", body or "", flags=re.S)
    parts = re.split(r"(?<=[.!?])\s+", " ".join(text.split()))
    return [part.strip() for part in parts if part.strip()][:2]


def refresher(title: str, body: str, reason: str) -> str:
    """Two or three lines: what the pull request is, and why it is blocked."""
    lines = [title.strip() or "This pull request."]
    lines.extend(_sentences(body)[:1])
    why = f"It is blocked because {reason}." if reason else "It is waiting on a decision."
    if why not in lines:
        lines.append(why)
    return "\n".join(lines[:3])


_STUCK = {
    "draft": "is a draft",
    "conflicted": "has merge conflicts",
    "failing": "has failing checks",
    "held": "is held with do-not-merge",
}
_BLOCKER_WORDS = {
    **_STUCK,
    "landing": "is open with nothing blocking it",
    "closed": "has closed",
    "unknown": "could not be read",
}


def job_id_from_url(url: str) -> str:
    """The check run id. A job's id in its details URL is its check run id."""
    match = re.search(r"/job/(\d+)", url or "")
    return match.group(1) if match else ""


def batching_checks(
    checks: tuple[CheckView, ...], patterns: tuple[str, ...]
) -> tuple[CheckView, ...]:
    """The failed batching-gate checks, when they are the ONLY failed checks.

    A real failure beside the gate is not a batching hold: the pull request has
    something of its own to fix first, and the generic path handles that.
    """
    failed = [check for check in checks if check.conclusion.upper() == "FAILURE"]
    gate = [
        check
        for check in failed
        if any(pattern.lower() in check.name.lower() for pattern in patterns)
    ]
    if not gate or len(gate) != len(failed):
        return ()
    return tuple(gate)


def blocker_numbers(messages: list[str], *, own: int) -> tuple[int, ...]:
    """Pull request numbers a gate's failure annotation names, in order."""
    found: list[int] = []
    for message in messages:
        for raw in re.findall(r"#(\d+)", message or ""):
            number = int(raw)
            if number != own and number not in found:
                found.append(number)
    return tuple(found)


def blocker_state(row: dict) -> str:
    """Whether an older pull request can land without anyone doing anything."""
    if str(row.get("state") or "OPEN").upper() != "OPEN":
        return "closed"
    if row.get("isDraft"):
        return "draft"
    if str(row.get("mergeable") or "").upper() == "CONFLICTING":
        return "conflicted"
    labels = {
        str(item.get("name") if isinstance(item, dict) else item).lower()
        for item in row.get("labels") or []
    }
    if "do-not-merge" in labels:
        return "held"
    for item in row.get("statusCheckRollup") or []:
        if isinstance(item, dict) and str(item.get("conclusion") or "").upper() == "FAILURE":
            return "failing"
    return "landing"


def stuck_blockers(hold: BatchingHold) -> tuple[Blocker, ...]:
    return tuple(item for item in hold.blockers if item.state in _STUCK)


def batching_seen(hold: BatchingHold) -> dict[str, str]:
    """What the gate would count, coarsely. CI going red and green is not a change."""
    coarse = {"landing": "open", "failing": "open", "held": "open", "unknown": "open"}
    return {str(item.number): coarse.get(item.state, item.state) for item in hold.blockers}


def _blocker_list(blockers: tuple[Blocker, ...]) -> str:
    return ", ".join(
        f"#{item.number} {_BLOCKER_WORDS.get(item.state, item.state)}" for item in blockers
    )


def batching_reason(hold: BatchingHold) -> str:
    if not hold.blockers:
        return "the batching gate failed, and its annotation names no pull request"
    count = len(hold.blockers)
    noun = "pull request changes" if count == 1 else "pull requests change"
    return (
        f"the batching gate: {count} older open {noun} the same code "
        f"({_blocker_list(hold.blockers)})"
    )


def batching_options(hold: BatchingHold, exempt_label: str = "batch-exempt") -> tuple[Option, ...]:
    names = ", ".join(f"#{item.number}" for item in hold.blockers) or "the older pull requests"
    fold = f"#{hold.blockers[0].number}" if hold.blockers else "an older pull request"
    return (
        Option(
            "1",
            "Land the older pull requests first",
            f"This one passes the gate once {names} merge or close. Rivet reruns the gate "
            "when one of them stops counting. The diff stays as it is.",
            "rerun",
        ),
        Option(
            "2",
            "Exempt this pull request",
            f"Adds `{exempt_label}` with your reason and reruns the gate. Use it when this "
            "change is independent. Whichever overlapping pull request lands later may need a rebase.",
            "exempt",
        ),
        Option(
            "3",
            "Close and fold",
            f"Closes this pull request so the change can go into {fold}. Nothing is merged.",
            "close",
        ),
    )


def _recommend_batching(options: tuple[Option, ...], hold: BatchingHold) -> tuple[Option, str]:
    stuck = stuck_blockers(hold)
    if stuck:
        return options[1], f"{_blocker_list(stuck)}, so waiting has no end in sight."
    if not hold.blockers:
        return options[1], "Rivet could not tell which pull requests to wait for."
    return options[0], "Nothing blocks the older pull requests; no decision is needed."


_HUMAN_HOLD_PREFIXES = (
    "waiting on",
    "human_route",
    "changes requested",
    "held_for_owner_review",
)
_FAILING_CONCLUSIONS = frozenset(
    {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE", "ACTION_REQUIRED", "ERROR"}
)


def checks_are_green(checks: tuple[CheckView, ...]) -> bool:
    """True when no latest check failed. Cancelled is not a failure."""
    return not any(check.conclusion.upper() in _FAILING_CONCLUSIONS for check in checks)


_PASSED_CONCLUSIONS = frozenset({"SUCCESS", "SKIPPED", "NEUTRAL"})


def checks_have_recovered(checks: tuple[CheckView, ...]) -> bool:
    """True when every latest check finished without failing. Empty or running is not recovered."""
    if not checks:
        return False
    return all(check.conclusion.upper() in _PASSED_CONCLUSIONS for check in checks)


_CHECK_FAILURE_MARKERS = (
    "check failed",
    "checks not green",
    "checks not passing",
    "no mechanical repair",
    "rerun failed checks",
)


def is_check_failure_reason(reason: str) -> bool:
    """True when the hold is a CI failure, not a human-review decision."""
    text = str(reason or "").lower()
    return any(marker in text for marker in _CHECK_FAILURE_MARKERS)


def sticky_needs_comment(comments: tuple[CommentView, ...]) -> str:
    for comment in comments:
        if MARKER in comment.body:
            return comment.body
    return ""


def sticky_was_check_failure(body: str) -> bool:
    text = str(body or "").lower()
    if "the earlier hold cleared" in text:
        return False
    return is_check_failure_reason(text) or "**blocking:**" in text and (
        "check failed" in text or "checks not green" in text
    )


def remaining_owner_hold(status: str, reason: str, foreign: tuple[str, ...] = ()) -> bool:
    """True when a person still has to decide after a check failure has cleared."""
    if is_check_failure_reason(reason):
        return False
    return needs_owner(status, reason, foreign)


def sticky_cleared(*, pull: PullSnapshot, state: dict) -> str:
    """Keep the marker so a later hold updates this comment instead of posting another.

    What was rerun is kept. The waiting clock is not: a later hold starts its own.
    """
    saved = {
        **{key: state[key] for key in ("cancel_reran", "batch_seen") if state.get(key)},
        "cleared": True,
        "reran": list(state.get("reran") or []),
    }
    return "\n".join(
        [
            MARKER,
            encode_state(saved),
            "",
            "## Rivet: the earlier hold cleared",
            "",
            pull.title.strip() or "This pull request.",
            "What needed a decision is gone. Nothing is waiting on you.",
            "",
        ]
    )


def is_human_review_hold(reason: str) -> bool:
    text = str(reason or "")
    return text.startswith(_HUMAN_HOLD_PREFIXES) or text.startswith("protected")


def is_quota_hold(reason: str) -> bool:
    lowered = str(reason or "").lower()
    return lowered.startswith("org quota") or "key limit exceeded" in lowered


def quota_notice(reasons: list[str] | tuple[str, ...]) -> str:
    """One org-level line when any waiting pull request hit a key or quota limit."""
    if not any(is_quota_hold(reason) for reason in reasons):
        return ""
    return (
        "Org quota: an API key limit is exceeded. Raise the key limit or billing "
        "cap. Rerunning individual pull requests will not help."
    )


def quota_notice_for(
    rows: list[WaitingRow], held_why: list[tuple[int, str, str]]
) -> str:
    """The org quota line for one landing pass: what each waiting or held pull request waits on."""
    return quota_notice([row.blocking for row in rows] + [reason for _n, _s, reason in held_why])


def failing_names(checks: tuple[CheckView, ...]) -> tuple[str, ...]:
    return tuple(check.name for check in checks if check.conclusion.upper() in _FAILING_CONCLUSIONS)


def plain(pull: PullSnapshot, reason: str) -> str:
    """The reason as the card says it. The code itself still decides the options."""
    return rivet_charts.plain_reason(reason, failing_names(pull.checks))


def options_for(
    reason: str, *, rerunning: tuple[str, ...], checks_green: bool = False, nothing_failed: bool = False
) -> tuple[Option, ...]:
    if rerunning:
        names = ", ".join(rerunning)
        return (
            Option(
                "1",
                "Wait for the rerun",
                f"Reran {names}. A stale failure clears when its cause is gone. The diff stays as it is.",
                "rerun",
            ),
            Option(
                "2",
                "Hold",
                "Records a Hold comment and do-not-merge so the lander cannot merge it while you decide.",
                "hold",
            ),
            Option(
                "3",
                "Close",
                "Closes the pull request without merging. The branch is left in place.",
                "close",
            ),
        )
    if "do-not-merge" in reason:
        return (
            Option(
                "1",
                "Keep the hold",
                "The pull request stays unmerged until the Releases line is satisfied. It will not land by accident.",
                "hold",
            ),
            Option(
                "2",
                "Merge",
                "Lands it now. Use this only when the hold reason is already resolved.",
                "merge",
            ),
            Option(
                "3",
                "Close",
                "Closes the pull request without merging. The branch is left in place.",
                "close",
            ),
        )
    if is_quota_hold(reason):
        return (
            Option(
                "1",
                "Raise the org key limit",
                "This is an org quota or billing limit, not a test break. Rerunning CI spends minutes and cannot succeed until the key limit is raised.",
                "hold",
            ),
            Option(
                "2",
                "Hold",
                "Records a Hold comment and do-not-merge so the lander cannot merge it while the quota is restored.",
                "hold",
            ),
            Option(
                "3",
                "Close",
                "Closes the pull request without merging. The branch is left in place.",
                "close",
            ),
        )
    if checks_green and is_human_review_hold(reason) and not reason.startswith("protected"):
        return (
            Option(
                "1",
                "Approve and merge",
                "CI is green. Comment `/rivet merge` to land it, or approve the review. A new commit needs a fresh look.",
                "merge",
            ),
            Option(
                "2",
                "Hold",
                "Records a Hold comment and do-not-merge so the lander cannot merge it while you decide.",
                "hold",
            ),
            Option(
                "3",
                "Request changes",
                "Leave a review that requests changes. The pull request stays open for the author.",
                "hold",
            ),
            Option(
                "4",
                "Close",
                "Closes the pull request without merging. The branch is left in place.",
                "close",
            ),
        )
    if reason.startswith("protected"):
        return (
            Option(
                "1",
                "Approve",
                "Comment `Approved: <reason>` (or `/rivet approve <reason>`), or add the label "
                f"{rivet_approval.DEFAULT_LABEL}. RIVET then lands it after CI like any other "
                "pull request, main green first. A new commit needs approving again.",
                "approve",
            ),
            Option(
                "2",
                "Merge now",
                "Merges it at once, outside the queue: no wait for main green or a batch.",
                "merge",
            ),
            Option(
                "3",
                "Hold",
                "Records why it stays open. A protected path stays out of the auto-land path.",
                "hold",
            ),
            Option(
                "4",
                "Close",
                "Closes it if this change should not ship. Nothing is merged.",
                "close",
            ),
        )
    if nothing_failed:
        return (
            Option(
                "1",
                "Hold",
                "Records a Hold comment and do-not-merge so the lander cannot merge it while you decide.",
                "hold",
            ),
            Option(
                "2",
                "Close",
                "Closes the pull request without merging. The branch is left in place.",
                "close",
            ),
        )
    return (
        Option(
            "1",
            "Rerun failed checks",
            "Runs the failed jobs again. It spends CI minutes and does not fix a real test break.",
            "rerun",
        ),
        Option(
            "2",
            "Hold",
            "Stops the lander until you remove do-not-merge. The failure stays visible.",
            "hold",
        ),
        Option(
            "3",
            "Close",
            "Closes the pull request without merging so the work can be folded elsewhere.",
            "close",
        ),
    )


def _recommend(options: tuple[Option, ...], reason: str, rerunning: tuple[str, ...]) -> Option:
    if rerunning or "do-not-merge" in reason:
        return options[0]
    if is_quota_hold(reason):
        return options[0]
    if reason.startswith("protected") and ("security" in reason or "pricing" in reason):
        # Money and credentials: recommend holding until the owner approves.
        return next((o for o in options if o.action == "hold"), options[0])
    if reason.startswith("protected"):
        return options[0]
    if options and options[0].title == "Approve and merge":
        return options[0]
    return options[0]


def sticky_body(
    *,
    pull: PullSnapshot,
    reason: str,
    now: datetime,
    state: dict,
    urgent: bool,
    rerunning: tuple[str, ...],
    skip_reran: tuple[str, ...] = (),
    batching: BatchingHold | None = None,
    exempt_label: str = "batch-exempt",
) -> str:
    """One comment a later run can find. The marker is the identity.

    ``skip_reran`` names reruns tracked per head SHA (cancelled checks) instead of
    once per pull request. ``batching`` swaps in the batching-gate options.
    """
    del urgent
    heading = "## Rivet: needs a decision"
    why = ""
    advice = ""
    nothing_failed = not failing_names(pull.checks) and not is_check_failure_reason(reason)
    if batching is not None and not rerunning:
        options = batching_options(batching, exempt_label)
        choice, why = _recommend_batching(options, batching)
        if choice.key == "1":
            heading = "## Rivet: queued behind older pull requests"
    else:
        options = options_for(
            reason, rerunning=rerunning, checks_green=checks_are_green(pull.checks), nothing_failed=nothing_failed
        )
        choice = _recommend(options, reason, rerunning)
        if options[0].title == "Hold":
            advice = (
                "Settle the reason above, then `/rivet merge`. No check failed."
                if checks_have_recovered(pull.checks)
                else "Push a commit, or close and reopen the pull request, to start its checks. No check has failed."
            )
    waiting_since = str(state.get("waiting_since") or now.isoformat())
    reran = list(
        dict.fromkeys([*(state.get("reran") or []), *(n for n in rerunning if n not in skip_reran)])
    )
    saved = {
        "waiting_since": waiting_since,
        "last_reminded": str(state.get("last_reminded") or now.isoformat()),
        "options": {item.key: item.action for item in options},
        "reran": reran,
    }
    if state.get("cancel_reran"):
        saved["cancel_reran"] = state["cancel_reran"]
    if state.get("batch_seen"):
        saved["batch_seen"] = state["batch_seen"]
    if state.get("reminded"):
        saved["reminded"] = state["reminded"]
    lines = [
        MARKER,
        encode_state(saved),
        "",
        heading,
        "",
        refresher(pull.title, pull.body, plain(pull, reason)),
        "",
        f"**Blocking:** {plain(pull, reason)}",
        "",
        "**Options:**",
        "",
    ]
    for item in options:
        lines.append(f"{item.key}. **{item.title}.** {item.tradeoff}")
    lines.extend(
        [
            "",
            "**Recommendation:** " + (advice or f"{choice.key}. {choice.title}. {why or choice.tradeoff}"),
            "",
            "Reply with one of these:",
            "",
            "- `/rivet merge`",
            "- `/rivet option <X>`",
            "- `/rivet hold <reason>`",
            *([] if nothing_failed and not rerunning else ["- `/rivet rerun`"]),
            "- `/rivet close`",
        ]
    )
    if batching is not None:
        lines.append("- `/rivet exempt <reason>`")
    lines.append("")
    return "\n".join(lines)


def _hold_key(reason: str) -> str:
    """One hold, however its numbers and details change between passes."""
    return re.sub(r"\d+", "#", reason.split(";")[0]).strip().lower()


def reminders_sent(state: dict, reason: str) -> int:
    """How many reminders this hold already had. A different hold starts again at none."""
    seen = state.get("reminded")
    if not isinstance(seen, dict) or seen.get("hold") != _hold_key(reason):
        return 0
    return int(seen.get("count") or 0)


def _reminder(
    pull: PullSnapshot, reason: str, state: dict, now: datetime, config: ReminderConfig, hours: int
) -> tuple[str | None, dict]:
    """The reminder to post now, if any, and the state to save with it."""
    sent = reminders_sent(state, reason)
    if sent >= config.max_reminders or not remind_due(
        state, pull.comments, now, hours=hours, assignee=config.assignee
    ):
        return None, dict(state)
    text = fresh_remind(
        pull, reason, now, last=sent + 1 >= config.max_reminders, chat=config.chat_approvals
    )
    saved = {"hold": _hold_key(reason), "count": sent + 1}
    return text, {**state, "last_reminded": now.isoformat(), "reminded": saved}


def fresh_remind(
    pull: PullSnapshot, reason: str, now: datetime, *, last: bool = False, chat: bool = False
) -> str:
    """A new comment. It mentions the owner and does not carry the sticky marker."""
    del now
    ways = []
    if is_human_review_hold(reason) and not reason.startswith("protected"):
        ways = [
            "If the review is not coming, an owner can settle it: `/rivet merge` lands it without "
            "waiting, or ask someone else to review.",
            "",
        ]
    if chat:
        ways += [
            "A clear yes in your own chat session, naming this pull request, settles it too.",
            "",
        ]
    if last:
        ways += [
            "This is the only reminder for this hold. It stays listed in the RIVET issue.",
            "",
        ]
    return "\n".join(
        [
            f"{' '.join('@' + name for name in OWNERS)} this pull request is still waiting.",
            "",
            refresher(pull.title, pull.body, plain(pull, reason)),
            "",
            f"Blocking: {plain(pull, reason)}",
            "",
            *ways,
            "Reply with `/rivet merge`, `/rivet option <X>`, `/rivet hold <reason>`, "
            "`/rivet rerun`, or `/rivet close`.",
            "",
        ]
    )


def remind_due(
    state: dict,
    comments: tuple[CommentView, ...],
    now: datetime,
    *,
    hours: int,
    assignee: str,
) -> bool:
    raw = str(state.get("last_reminded") or "")
    if not raw:
        return False
    anchor = _parse_time(raw)
    owners = {name.lower() for name in owners_of(assignee)}
    for comment in comments:
        if comment.author.lower() not in owners or MARKER in comment.body:
            continue
        if _aware(comment.created_at) > anchor:
            anchor = _aware(comment.created_at)
    return _aware(now) - anchor >= timedelta(hours=hours)


def _word_pattern(word: str) -> re.Pattern[str]:
    if word == "prod":
        return re.compile(r"\bprod(?:uction)?\b", re.I)
    return re.compile(rf"\b{re.escape(word)}\b", re.I)


def is_urgent(pull: PullSnapshot, config: ReminderConfig) -> bool:
    labels = {item.lower() for item in pull.labels}
    if labels & {item.lower() for item in config.urgent_labels}:
        return True
    blob = "\n".join((pull.title, pull.body, *pull.files))
    if any(pattern.search(blob) for pattern in config.urgent_words):
        return True
    return any(pattern.search(path) for path in pull.files for pattern in config.urgent_paths)


def format_wait(seconds: int) -> str:
    remaining = max(0, int(seconds))
    days, remaining = divmod(remaining, 86400)
    hours, remaining = divmod(remaining, 3600)
    minutes = remaining // 60
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def sort_waiting(rows: list[WaitingRow]) -> list[WaitingRow]:
    """Urgent pull requests first, and the longest wait first inside that group."""
    return sorted(rows, key=lambda row: (not row.urgent, -row.waited_seconds, row.number))


def issue_body(rows: list[WaitingRow], *, now: datetime, notice: str = "") -> str:
    """``notice`` is about the queue as a whole (red main, a merge not on main): it goes first."""
    del now
    lines = [
        f"{_state_prefix(MARKER).removesuffix('-state')}-issue -->",
        "",
        f"# {ISSUE_TITLE}",
        "",
    ]
    if notice.strip():
        lines.extend([notice.strip(), ""])
    lines.extend(["Pull requests waiting on a decision, most urgent first.", ""])
    if not rows:
        lines.extend(["No pull requests are waiting.", ""])
        return "\n".join(lines)
    lines.extend(
        [
            "| PR | Waited | Urgent | Blocking |",
            "| --- | --- | --- | --- |",
        ]
    )
    for row in rows:
        title = row.title.replace("|", "\\|")
        reason = rivet_charts.plain_reason(row.blocking).replace("|", "\\|")
        flag = "yes" if row.urgent else "no"
        waited = format_wait(row.waited_seconds)
        lines.append(f"| [#{row.number} {title}]({row.url}) | {waited} | {flag} | {reason} |")
    lines.append("")
    return "\n".join(lines)


def check_request(*, name: str, sha: str, held: bool, summary: str) -> dict:
    text = " ".join(summary.split())
    if not text or text.lower() in {"success", "ok"}:
        raise ValueError("refusing an empty Rivet check summary")
    conclusion = "neutral" if held else "success"
    title = rivet_queue.short_title(text) if held else "Clear"
    return {
        "name": name,
        "head_sha": sha,
        "status": "completed",
        "conclusion": conclusion,
        "output": {"title": title, "summary": text},
    }


def claim_is_leaked(
    events: list[dict],
    *,
    now: datetime,
    ttl_s: int,
    closed: bool,
    label: str = "rivet:claimed",
) -> bool:
    """A claim with no live timestamp, or older than the TTL, is a leak."""
    if closed:
        return True
    times = [
        event["created_at"]
        for event in events
        if event.get("event") == "labeled" and event.get("label") == label
    ]
    if not times:
        return True
    latest = max(_aware(moment) for moment in times)
    return (_aware(now) - latest).total_seconds() > ttl_s


def run_id_from_url(url: str) -> str:
    match = re.search(r"/actions/runs/(\d+)", url or "")
    return match.group(1) if match else ""


def rerun_targets(
    checks: tuple[CheckView, ...],
    patterns: tuple[str, ...],
    already: set[str],
) -> list[CheckView]:
    """Failed checks whose cause may have cleared, each rerun at most once per pull request.

    The names come from rerun_check_names (a gate whose failure may clear on
    its own, such as a batching gate or a flaky shared-database suite).
    """
    found: list[CheckView] = []
    for check in checks:
        conclusion = check.conclusion.upper()
        if conclusion not in {"FAILURE", "CANCELLED"}:
            continue
        if check.name in already or not check.run_id:
            continue
        if rivet_queue.deterministic_static(check.name, check.failed_steps):
            continue
        if any(pattern.lower() in check.name.lower() for pattern in patterns):
            found.append(check)
    return found


def cancelled_targets(
    checks: tuple[CheckView, ...],
    required: frozenset[str] | set[str],
    state: dict,
    head_sha: str,
) -> list[CheckView]:
    """Required checks whose latest conclusion is CANCELLED, each rerun once per head SHA.

    A cancelled required check is not a failure of the change: a superseded run, a
    runner lost, a concurrency group. Rerun it before the pull request is treated as failing.
    """
    done = state.get("cancel_reran") or {}
    seen = set(done.get("names") or []) if done.get("sha") == head_sha else set()
    return [
        check
        for check in checks
        if check.conclusion.upper() == "CANCELLED"
        and check.name in required
        and check.run_id
        and check.name not in seen
    ]


def needs_owner(status: str, reason: str, foreign: tuple[str, ...] = ()) -> bool:
    """True when the owner has something to decide.

    ``foreign`` are the claims.foreign_labels from the config: another agent's
    claim is not the owner's to decide, except the human hold, do-not-merge.
    """
    if status == "landed":
        return False
    if "do-not-merge" not in reason and any(
        label != "do-not-merge" and label in reason for label in foreign
    ):
        return False
    if status == "escalated" or "do-not-merge" in reason or reason.startswith("protected"):
        return True
    if is_quota_hold(reason):
        return True
    if status == "waiting" and (
        reason.startswith("waiting on") or reason.startswith("changes requested")
    ):
        return True
    return False


#: What only a person can decide, as the start of an outcome's reason. RIVET also
#: escalates what it has not fixed (a draft, a conflict, a failing check, no fixer);
#: those are the author's or RIVET's to work, and listing them as "needs you" sent
#: the owner a queue of things they could not usefully act on.
_DECISION_REASONS = (
    "do-not-merge",
    "protected",
    "human_route",
    "waiting on",
    "changes requested",
    "try-cap",
    "round cap",
    "raci-skip",
    "approver not on the roster",
    "held_for_owner_review",
    "foreign-claim:do-not-merge",
    "org quota",
)


def is_a_decision(status: str, reason: str) -> bool:
    """True when this outcome is a decision for the owner, not work for the author or RIVET."""
    if status == "landed":
        return False
    return str(reason or "").startswith(_DECISION_REASONS)


def pull_read_plan(event: str, focus: int | None) -> str:
    """A pull-request event reads that pull request. A schedule reads the open set."""
    if event in {"schedule", "workflow_dispatch", "workflow_run"}:
        return "list"
    if event in {"pull_request", "issue_comment", "pull_request_review"}:
        return "view"
    return "list" if focus is None else "view"


def decide_pull(
    *,
    pull: PullSnapshot,
    outcome: Outcome,
    now: datetime,
    config: ReminderConfig,
    required_cancelled: frozenset[str] | set[str] = frozenset(),
    batching: BatchingHold | None = None,
) -> Decision:
    """``batching`` is set when the batching gate is the only thing failing."""
    state = state_from_comments(pull.comments)
    existing_sticky = sticky_needs_comment(pull.comments)
    recovered = checks_have_recovered(pull.checks) and (
        is_check_failure_reason(outcome.reason) or sticky_was_check_failure(existing_sticky)
    )
    if recovered and not remaining_owner_hold(
        outcome.status, outcome.reason, config.foreign_claim_labels
    ):
        if existing_sticky and "the earlier hold cleared" not in existing_sticky.lower():
            return Decision(
                sticky_cleared(pull=pull, state=state),
                None,
                (),
                False,
                check_request(
                    name=config.check_name,
                    sha=pull.head_sha,
                    held=False,
                    summary="The earlier check failure cleared. Nothing is waiting on the owner.",
                ),
                (),
                (config.waiting_label,),
            )
        return Decision(None, None, (), False, None, (), (config.waiting_label,))
    interested = needs_owner(outcome.status, outcome.reason, config.foreign_claim_labels)
    if recovered and remaining_owner_hold(
        outcome.status, outcome.reason, config.foreign_claim_labels
    ):
        interested = True
    if not interested:
        batching = None
    targets: list[CheckView] = []
    if interested and not is_quota_hold(outcome.reason):
        targets = rerun_targets(
            pull.checks, config.rerun_check_names, set(state.get("reran") or [])
        )
    cancelled: list[CheckView] = []
    if config.rerun_cancelled:
        cancelled = [
            item
            for item in cancelled_targets(pull.checks, required_cancelled, state, pull.head_sha)
            if item.run_id not in {t.run_id for t in targets}
        ]
    if cancelled:
        previous = state.get("cancel_reran") or {}
        names_done = (
            set(previous.get("names") or []) if previous.get("sha") == pull.head_sha else set()
        )
        state = {
            **state,
            "cancel_reran": {
                "sha": pull.head_sha,
                "names": sorted(names_done | {item.name for item in cancelled}),
            },
        }
        targets = [*targets, *cancelled]
    if batching is not None:
        # The gate is rerun when what it would count has changed since the last look:
        # an older pull request closed, became a draft, or went into conflict.
        # So is the exempt label: the gate reads it, and no longer runs for every label change.
        seen = batching_seen(batching)
        if config.batch_exempt_label in pull.labels:
            seen["exempt"] = "yes"
        previous_seen = state.get("batch_seen") or {}
        newly_exempt = "exempt" in seen and "exempt" not in previous_seen
        if not targets and (newly_exempt or previous_seen and previous_seen != seen):
            targets = [item for item in batching.checks if item.run_id]
        state = {**state, "batch_seen": seen}
    if targets:
        names = tuple(item.name for item in targets)
        sticky = sticky_body(
            pull=pull,
            reason=outcome.reason or "checks not green",
            now=now,
            state=state,
            urgent=is_urgent(pull, config),
            rerunning=names,
            skip_reran=tuple(item.name for item in cancelled),
        )
        summary = (
            f"Reran {', '.join(names)} before treating the pull request as failing. "
            f"{outcome.reason or 'checks are failing'}."
        )
        return Decision(
            sticky=sticky,
            fresh=None,
            rerun_run_ids=tuple(item.run_id for item in targets),
            escalate=False,
            check=check_request(
                name=config.check_name, sha=pull.head_sha, held=True, summary=summary
            ),
            add_labels=(config.waiting_label,),
            remove_labels=(),
        )
    if not interested:
        # While checks run, or after one fails, the hold may be back at the next look.
        if (
            existing_sticky
            and checks_have_recovered(pull.checks)
            and "the earlier hold cleared" not in existing_sticky.lower()
        ):
            return Decision(
                sticky_cleared(pull=pull, state=state),
                None,
                (),
                False,
                None,
                (),
                (config.waiting_label,),
            )
        return Decision(None, None, (), False, None, (), (config.waiting_label,))
    if batching is not None:
        return _decide_batching(pull, batching, state, now, config)
    urgent = is_urgent(pull, config)
    hours = config.urgent_remind_after_hours if urgent else config.remind_after_hours
    fresh, posted = _reminder(pull, outcome.reason, state, now, config, hours)
    sticky = sticky_body(
        pull=pull,
        reason=outcome.reason,
        now=now,
        state=posted,
        urgent=urgent,
        rerunning=(),
    )
    summary = f"Held: {outcome.reason}. The Rivet comment lists the options and a recommendation."
    return Decision(
        sticky=sticky,
        fresh=fresh,
        rerun_run_ids=(),
        escalate=True,
        check=check_request(name=config.check_name, sha=pull.head_sha, held=True, summary=summary),
        add_labels=(config.waiting_label,),
        remove_labels=(),
    )


def _decide_batching(
    pull: PullSnapshot,
    hold: BatchingHold,
    state: dict,
    now: datetime,
    config: ReminderConfig,
) -> Decision:
    """Ask the owner only when waiting has no end: a stuck or unnamed blocker."""
    reason = batching_reason(hold)
    urgent = is_urgent(pull, config)
    asking = bool(stuck_blockers(hold)) or not hold.blockers
    hours = config.urgent_remind_after_hours if urgent else config.remind_after_hours
    fresh, posted = None, dict(state)
    if asking:
        fresh, posted = _reminder(pull, reason, state, now, config, hours)
    sticky = sticky_body(
        pull=pull,
        reason=reason,
        now=now,
        state=posted,
        urgent=urgent,
        rerunning=(),
        batching=hold,
        exempt_label=config.batch_exempt_label,
    )
    if asking:
        summary = f"Held: {reason}. The Rivet comment lists the options and a recommendation."
    else:
        summary = f"Queued: {reason}. Rivet reruns the gate when one of them stops counting."
    return Decision(
        sticky=sticky,
        fresh=fresh,
        rerun_run_ids=(),
        escalate=asking,
        check=check_request(name=config.check_name, sha=pull.head_sha, held=True, summary=summary),
        add_labels=(config.waiting_label,) if asking else (),
        remove_labels=() if asking else (config.waiting_label,),
    )


def command_plan(
    command: tuple[str, str],
    *,
    author: str,
    number: int,
    repo: str,
    state: dict,
    run_ids: tuple[str, ...] = (),
    gate_run_ids: tuple[str, ...] = (),
    exempt_label: str = "batch-exempt",
) -> list[list[str]]:
    """Argv for ``gh``. Only an owner gets a plan, recorded in that owner's name."""
    if not author_allowed(author):
        return []
    owner = _as_owner(author)
    verb, arg = command
    if verb == "option":
        mapped = str((state.get("options") or {}).get(arg) or "")
        if mapped not in _VERBS - {"option"}:
            mapped = arg if arg in _VERBS - {"option"} else ""
        if not mapped:
            return [
                [
                    "pr",
                    "comment",
                    str(number),
                    "--repo",
                    repo,
                    "--body",
                    f"Unknown Rivet option {arg}.",
                ]
            ]
        verb = mapped
        if verb == "hold":
            arg = f"{owner} selected hold from the RIVET comment."
        if verb == "exempt":
            arg = ""  # an exemption needs the owner's own reason, not a canned one
    if verb == "merge":
        return [["pr", "merge", str(number), "--repo", repo, "--squash"]]
    if verb == "approve":
        # The owner's own comment is the record (rivet_approval reads it); this only answers.
        if not arg.strip():
            return [["pr", "comment", str(number), "--repo", repo, "--body",
                     "An approval needs a reason: comment `Approved: <reason>` or "
                     "`/rivet approve <reason>`, or add the label "
                     f"{rivet_approval.DEFAULT_LABEL}."]]
        return [["pr", "comment", str(number), "--repo", repo, "--body",
                 f"Approval recorded from {author}: {arg.strip()}. RIVET lands it after CI like any "
                 "other pull request (main green first). A new commit needs approving again."]]
    if verb == "close":
        return [
            [
                "pr",
                "close",
                str(number),
                "--repo",
                repo,
                "--comment",
                "Closed by /rivet close.",
            ]
        ]
    if verb == "rerun":
        if run_ids:
            return [["run", "rerun", run_id, "--repo", repo, "--failed"] for run_id in run_ids]
        return [["run", "rerun", "--failed"]]
    if verb == "exempt":
        if not arg.strip():
            return [
                [
                    "pr",
                    "comment",
                    str(number),
                    "--repo",
                    repo,
                    "--body",
                    "A /rivet exempt needs a reason: `/rivet exempt <reason>`.",
                ]
            ]
        comment = f"Batch exemption: {arg.strip()}\nRequested-by: {owner}\n"
        return [
            ["pr", "edit", str(number), "--repo", repo, "--add-label", exempt_label],
            ["pr", "comment", str(number), "--repo", repo, "--body", comment],
            *(["run", "rerun", run_id, "--repo", repo, "--failed"] for run_id in gate_run_ids),
        ]
    if verb == "hold":
        if not arg.strip():
            return [
                [
                    "pr",
                    "comment",
                    str(number),
                    "--repo",
                    repo,
                    "--body",
                    "A /rivet hold needs a reason.",
                ]
            ]
        comment = f"Hold: {arg.strip()}\nReleases: {owner}\n"
        return [
            ["pr", "edit", str(number), "--repo", repo, "--add-label", "do-not-merge"],
            ["pr", "comment", str(number), "--repo", repo, "--body", comment],
        ]
    return []


def rate_limited(result: Cmd) -> bool:
    if result.returncode == 0:
        return False
    text = f"{result.stderr}\n{result.stdout}"
    return bool(re.search(r"rate limit|HTTP 429|secondary rate", text, re.I))


def retry_seconds(text: str, attempt: int) -> float:
    base = min(60.0, 2.0 * (2**attempt))
    match = re.search(r"retry after (\d+)", text, re.I)
    if match:
        return max(float(match.group(1)), base)
    return base


#: Reads in flight at once. GitHub allows 100; a hosted runner has two to four cores.
_READS_AT_ONCE = 8


class GhClient:
    """``gh`` with backoff when GitHub asks us to slow down.

    A pass asks the same few questions of every open pull request, and one at a time that
    took over four minutes with 23 open. :meth:`ahead` asks them together. Each answer is used
    once, by the call that would have asked, so a later read of the same thing is fresh."""

    def __init__(self, run, sleep, attempts: int = 5) -> None:
        self._run = run
        self._sleep = sleep
        self._attempts = attempts
        self._ahead: dict[tuple[str, ...], Cmd] = {}

    def ahead(self, reads: list[list[str]]) -> None:
        """Do ``reads`` now, together. One that fails is dropped, so its caller asks again."""
        if len(reads) < 2:
            return
        with ThreadPoolExecutor(max_workers=min(_READS_AT_ONCE, len(reads))) as pool:
            for args, answer in zip(reads, pool.map(self._ask, reads), strict=True):
                if answer.returncode == 0:
                    self._ahead[tuple(args)] = answer

    def __call__(self, args: list[str]) -> Cmd:
        return self._ahead.pop(tuple(args), None) or self._ask(args)

    def _ask(self, args: list[str]) -> Cmd:
        last = Cmd(1, "", "no attempt")
        for attempt in range(self._attempts):
            last = self._run(args)
            if not rate_limited(last) or attempt + 1 == self._attempts:
                return last
            detail = f"{last.stderr}\n{last.stdout}"
            self._sleep(retry_seconds(detail, attempt))
        return last


def _ask_ahead(client, reads: list[list[str]]) -> None:
    """:meth:`GhClient.ahead`, where the client can."""
    ahead = getattr(client, "ahead", None)
    if ahead is not None:
        ahead(reads)


def _run_gh(args: list[str]) -> Cmd:
    # Fixed gh argv. The token comes from GH_TOKEN, not from these arguments.
    proc = subprocess.run(  # noqa: S603
        ["gh", *args],
        check=False,
        stdin=subprocess.DEVNULL,  # gh must never wait for an answer
        capture_output=True,
        text=True,
    )
    return Cmd(proc.returncode, proc.stdout, proc.stderr)


def _word_patterns(words: list[str]) -> tuple[re.Pattern[str], ...]:
    seen: list[re.Pattern[str]] = []
    for word in words:
        pattern = _word_pattern(word.strip().lower())
        if pattern.pattern not in {item.pattern for item in seen}:
            seen.append(pattern)
    return tuple(seen)


def chat_policy(data: dict) -> rivet_relay.Policy:
    """``[chat_approval]``. A mistake in it turns relayed approvals off, never the lander."""
    try:
        return rivet_relay.policy(data)
    except ValueError as exc:
        print(f"::warning::{exc}; approvals relayed from chat are off")
        return rivet_relay.Policy()


def load_reminder_config(path: Path, owner: str = "") -> ReminderConfig:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    reminders = data.get("reminders") or {}
    claims = data.get("claims") or {}
    human = data.get("human_paths") or {}
    paths: list[re.Pattern[str]] = []
    for category in ("pricing", "security"):
        for pattern in human.get(category) or []:
            paths.append(re.compile(str(pattern), re.I))
    words = [str(item) for item in reminders.get("urgent_words") or []]
    # The action's owner input wins over [reminders] assignee; both take a comma-separated list.
    owners = owners_of(owner) or owners_of(str(reminders.get("assignee") or ASSIGNEE))
    assignee = ",".join(owners)
    # Never empty: an empty title fails issue creation, and an empty marker matches
    # every comment, so RIVET would edit someone else's comment as its own.
    return ReminderConfig(
        assignee=assignee,
        issue_title=str(reminders.get("issue_title") or "").strip()
        or _needs_title(owners),
        sticky_marker=str(reminders.get("sticky_marker") or "").strip()
        or "<!-- rivet-needs-owner -->",
        waiting_label=str(reminders.get("waiting_label") or "rivet:waiting"),
        remind_after_hours=int(reminders.get("remind_after_hours") or 24),
        urgent_remind_after_hours=int(reminders.get("urgent_remind_after_hours") or 4),
        urgent_labels=tuple(str(item) for item in reminders.get("urgent_labels") or []),
        urgent_words=_word_patterns(words),
        urgent_paths=tuple(paths),
        rerun_check_names=tuple(str(item) for item in reminders.get("rerun_check_names") or []),
        check_name=str(reminders.get("check_name") or "Rivet"),
        claim_label=str(claims.get("label") or "rivet:claimed"),
        claim_ttl_s=int(claims.get("claim_ttl_s") or 3600),
        foreign_claim_labels=tuple(str(item) for item in claims.get("foreign_labels") or []),
        rerun_cancelled=bool(reminders.get("rerun_cancelled", True)),
        batching_check_names=tuple(
            str(item) for item in reminders.get("batching_check_names", ["batching"])
        ),
        batch_exempt_label=str(reminders.get("batch_exempt_label") or "batch-exempt"),
        stale_warn_days=int((data.get("stale") or {}).get("warn_days") or 0),
        stale_close_days=int((data.get("stale") or {}).get("close_days") or 0),
        stale_keep_labels=tuple(
            str(item)
            for item in (data.get("stale") or {}).get(
                "keep_labels", ["keep-open", "hold: owner review", "do-not-merge"]
            )
        ),
        max_reminders=int(reminders.get("max_reminders", 1)),
        chat_approvals=chat_policy(data).mode == "live",
    )


def _event_payload() -> dict:
    path = os.environ.get("GITHUB_EVENT_PATH") or ""
    if not path or not Path(path).is_file():
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


def _focus(event: str) -> int | None:
    raw = (os.environ.get("PR_NUMBER") or "").strip()
    if not raw:
        payload = _event_payload()
        number = (payload.get("pull_request") or {}).get("number") or (
            payload.get("issue") or {}
        ).get("number")
        raw = str(number or "")
    focus = int(raw) if raw.isdigit() else None
    if pull_read_plan(event, focus) == "list":
        return None
    return focus


def _write_json(payload: dict) -> str:
    handle = tempfile.NamedTemporaryFile(  # noqa: SIM115
        mode="w",
        encoding="utf-8",
        suffix=".json",
        delete=False,
    )
    with handle:
        json.dump(payload, handle)
    return handle.name


def _gh_json(client: GhClient, args: list[str]) -> object:
    result = client(args)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "gh failed").strip())
    if not (result.stdout or "").strip():
        return None
    return json.loads(result.stdout)


def _comments_from(raw: object) -> tuple[CommentView, ...]:
    if not isinstance(raw, list):
        return ()
    found: list[CommentView] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        created = str(item.get("createdAt") or item.get("created_at") or "")
        if not created:
            continue
        author = item.get("author") or item.get("user") or {}
        login = author.get("login") if isinstance(author, dict) else str(author or "")
        raw_id = item.get("id")
        comment_id = raw_id if isinstance(raw_id, int) else None
        if isinstance(raw_id, str) and raw_id.isdigit():
            comment_id = int(raw_id)
        found.append(
            CommentView(
                body=str(item.get("body") or ""),
                author=str(login or ""),
                created_at=_parse_time(created),
                comment_id=comment_id,
            )
        )
    return tuple(found)


def _latest_runs(raw: list) -> list:
    """Each check's latest run. A repeated run (marking a draft ready, a rerun) leaves the
    first, cancelled run in the rollup beside the new one; the check is judged by the new one.
    The same name in two workflows is two checks."""
    best: dict[tuple[str, str], tuple[tuple[str, int], dict]] = {}
    order: list[tuple[str, str]] = []
    for index, item in enumerate(rivet_charts.without_replaced(rivet_queue.started_runs(raw))):
        running = str(item.get("status") or "").upper() in {
            "QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED",
        }
        stamp = ("9999" if running else str(item.get("completedAt") or item.get("startedAt") or ""), index)
        key = (str(item.get("workflowName") or ""), str(item.get("name") or item.get("context") or index))
        if key not in best:
            order.append(key)
        elif stamp < best[key][0]:
            continue
        best[key] = (stamp, item)
    return [best[key][1] for key in order]


def _is_bot_login(login: str) -> bool:
    low = login.lower()
    return low.endswith("[bot]") or low.startswith("app/") or low in {"github-actions", "dependabot"}


def _last_activity(row: dict) -> datetime | None:
    """The newest commit, or the newest comment from a person. A bot's comment is not activity."""
    moments: list[datetime] = []
    for commit in row.get("commits") or []:
        if isinstance(commit, dict):
            when = str(commit.get("committedDate") or commit.get("authoredDate") or "")
            if when:
                moments.append(_parse_time(when))
    for comment in _comments_from(row.get("comments")):
        if not _is_bot_login(comment.author) and MARKER not in comment.body:
            moments.append(comment.created_at)
    return max(moments, key=_aware) if moments else None


STALE_MARKER = "<!-- rivet-stale-warn -->"


def stale_plan(pull: PullSnapshot, now: datetime, config: ReminderConfig) -> str:
    """``warn``, ``close`` or nothing, for a pull request nobody has touched.

    Off unless ``[stale]`` sets both thresholds. A keep label, or a dependency bot's pull
    request, is never swept. Activity after the warning ends it. The warning comes first and
    a close needs the grace period since it.
    """
    warn_days, close_days = config.stale_warn_days, config.stale_close_days
    if warn_days <= 0 or close_days <= warn_days:
        return ""
    if any(label in pull.labels for label in config.stale_keep_labels) or _is_bot_login(pull.author):
        return ""
    last = pull.last_activity_at or pull.created_at
    if _aware(now) - _aware(last) < timedelta(days=warn_days):
        return ""
    warned = [c.created_at for c in pull.comments if STALE_MARKER in c.body]
    if not warned:
        return "warn"
    if _aware(now) - _aware(max(warned, key=_aware)) >= timedelta(days=close_days - warn_days):
        return "close" if _aware(now) - _aware(last) >= timedelta(days=close_days) else ""
    return ""


def _sweep_stale(
    client: GhClient, repo: str, pulls: list[PullSnapshot], config: ReminderConfig, now: datetime
) -> None:
    """Warn, then close, the pull requests nobody has touched. A branch is never deleted."""
    for pull in pulls:
        plan = stale_plan(pull, now, config)
        if not plan:
            continue
        last = pull.last_activity_at or pull.created_at
        idle = max(0, (_aware(now) - _aware(last)).days)
        if plan == "warn":
            on = (_aware(now) + timedelta(days=config.stale_close_days - config.stale_warn_days)).date()
            body = (
                f"{STALE_MARKER}\n**RIVET:** nothing has happened on this pull request for {idle} days "
                f"(no commit, no comment from a person). If that stays true, RIVET closes it on "
                f"{on.isoformat()}. Closing keeps the branch; reopen the pull request to continue. "
                f"To keep it open, push, comment, or add the label `{config.stale_keep_labels[0]}`."
            )
            result = client(["pr", "comment", str(pull.number), "--repo", repo, "--body", body])
        else:
            body = (
                f"**RIVET:** closed. Nothing happened here for {idle} days and the warning "
                f"went unanswered. The branch is kept. Reopen this pull request to continue."
            )
            result = client(["pr", "close", str(pull.number), "--repo", repo, "--comment", body])
        print(f"#{pull.number}: stale, {plan}" + ("" if result.returncode == 0 else " (failed)"))


def _checks_from(raw: object) -> tuple[CheckView, ...]:
    if not isinstance(raw, list):
        return ()
    found: list[CheckView] = []
    for item in _latest_runs(raw):
        url = str(item.get("detailsUrl") or item.get("targetUrl") or "")
        found.append(
            CheckView(
                name=str(item.get("name") or item.get("context") or ""),
                conclusion=str(item.get("conclusion") or ""),
                url=url,
                run_id=run_id_from_url(url),
            )
        )
    return tuple(check for check in found if check.name)


def _snapshot_from_row(row: dict) -> PullSnapshot:
    author = row.get("author") or {}
    login = author.get("login") if isinstance(author, dict) else str(author or "")
    labels = []
    for item in row.get("labels") or []:
        if isinstance(item, str):
            labels.append(item)
        elif isinstance(item, dict) and item.get("name"):
            labels.append(str(item["name"]))
    files = []
    for item in row.get("files") or []:
        if isinstance(item, str):
            files.append(item)
        elif isinstance(item, dict) and item.get("path"):
            files.append(str(item["path"]))
    created = str(row.get("createdAt") or row.get("created_at") or "")
    return PullSnapshot(
        number=int(row["number"]),
        title=str(row.get("title") or ""),
        body=str(row.get("body") or ""),
        url=str(row.get("url") or ""),
        labels=tuple(labels),
        files=tuple(files),
        created_at=_parse_time(created) if created else datetime.now(UTC),
        head_sha=str(row.get("headRefOid") or row.get("head_sha") or ""),
        author=str(login or ""),
        checks=_checks_from(row.get("statusCheckRollup")),
        comments=_comments_from(row.get("comments")),
        last_activity_at=_last_activity(row),
    )


def _post_or_update_comment(
    client: GhClient, repo: str, number: int, body: str, marker: str
) -> None:
    if not marker.strip():
        raise ValueError("refusing to post a sticky comment without a marker")
    listed = _gh_json(client, ["api", f"repos/{repo}/issues/{number}/comments?per_page=100"])
    comment_id = None
    if isinstance(listed, list):
        for item in listed:
            if isinstance(item, dict) and marker in str(item.get("body") or ""):
                comment_id = item.get("id")
                break
    payload = _write_json({"body": body})
    if comment_id:
        result = client(
            ["api", "-X", "PATCH", f"repos/{repo}/issues/comments/{comment_id}", "--input", payload]
        )
    else:
        result = client(
            ["api", "-X", "POST", f"repos/{repo}/issues/{number}/comments", "--input", payload]
        )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "comment failed").strip())


def _still_ready(client: GhClient, repo: str, pull: PullSnapshot) -> bool:
    """False when the pull request became a draft, closed or moved since this pass read it.

    Somebody who makes one a draft and cancels its runs means it. On 2027-01-02 RIVET had read
    the pull request 30 seconds earlier and started them again. An unreadable answer changes nothing.
    """
    try:
        row = json.loads(client(["api", f"repos/{repo}/pulls/{pull.number}"]).stdout or "")
        head = str((row.get("head") or {}).get("sha") or "")
    except (AttributeError, TypeError, ValueError):
        return True
    return not (
        row.get("draft") is True
        or row.get("state") == "closed"
        or bool(head and pull.head_sha and head != pull.head_sha)
    )


def _apply_decision(
    client: GhClient, repo: str, pull: PullSnapshot, decision: Decision, config: ReminderConfig
) -> None:
    if decision.rerun_run_ids and not _still_ready(client, repo, pull):
        print(f"#{pull.number}: it is a draft, closed or has a new commit by now; no check is run again")
        return
    if decision.sticky:
        _post_or_update_comment(client, repo, pull.number, decision.sticky, config.sticky_marker)
    if decision.fresh:
        result = client(
            ["pr", "comment", str(pull.number), "--repo", repo, "--body", decision.fresh]
        )
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "remind failed").strip())
    for label in decision.add_labels:
        client(["pr", "edit", str(pull.number), "--repo", repo, "--add-label", label])
    for label in decision.remove_labels:
        client(["pr", "edit", str(pull.number), "--repo", repo, "--remove-label", label])
    for run_id in decision.rerun_run_ids:
        result = client(["run", "rerun", run_id, "--repo", repo, "--failed"])
        if result.returncode != 0:
            # A run whose only bad job was cancelled may have nothing GitHub calls
            # "failed"; re-run the whole run instead of leaving the check stuck.
            result = client(["run", "rerun", run_id, "--repo", repo])
        if result.returncode != 0:
            print(result.stderr or result.stdout)
    if decision.check and pull.head_sha:
        payload = _write_json(decision.check)
        result = client(["api", "-X", "POST", f"repos/{repo}/check-runs", "--input", payload])
        if result.returncode != 0:
            print(result.stderr or result.stdout)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary and decision.check:
        text = str(decision.check["output"]["summary"])
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")


def _waiting_row(
    pull: PullSnapshot, reason: str, now: datetime, config: ReminderConfig
) -> WaitingRow:
    state = state_from_comments(pull.comments)
    if state.get("waiting_since"):
        started = _parse_time(str(state["waiting_since"]))
    else:
        started = now if state.get("cleared") else pull.created_at
    waited = int((_aware(now) - _aware(started)).total_seconds())
    return WaitingRow(
        pull.number,
        pull.title,
        pull.url,
        max(0, waited),
        is_urgent(pull, config),
        reason,
    )


def _publish_issue(
    client: GhClient,
    repo: str,
    rows: list[WaitingRow],
    config: ReminderConfig,
    now: datetime,
    *,
    notice: str = "",
) -> None:
    found = _gh_json(
        client,
        [
            "issue",
            "list",
            "--repo",
            repo,
            "--state",
            "all",
            "--limit",
            "100",
            "--json",
            "number,title,state",
            "--search",
            f"{config.issue_title} in:title",
        ],
    )
    existing = None
    if isinstance(found, list):
        for item in found:
            if isinstance(item, dict) and item.get("title") == config.issue_title:
                existing = item
                break
    body_path = _write_json({})
    # The issue body is markdown, not the JSON helper. Write it beside that file.
    text_path = body_path + ".md"
    Path(text_path).write_text(
        issue_body(sort_waiting(rows), now=now, notice=notice), encoding="utf-8"
    )
    if not rows and not notice.strip():
        # Nothing for the owner to decide: close the issue, and do not open one.
        if existing is not None and str(existing.get("state") or "").lower() != "closed":
            client(["issue", "edit", str(existing["number"]), "--repo", repo, "--body-file", text_path])
            result = client(
                ["issue", "close", str(existing["number"]), "--repo", repo, "--reason", "completed",
                 "--comment", "Nothing is waiting on a decision. RIVET reopens this when something is."]
            )
            if result.returncode != 0:
                raise RuntimeError((result.stderr or result.stdout or "issue close failed").strip())
        return
    if existing is None:
        result = client(
            [
                "issue",
                "create",
                "--repo",
                repo,
                "--title",
                config.issue_title,
                *(arg for login in config.owners for arg in ("--assignee", login)),
                "--body-file",
                text_path,
            ]
        )
    else:
        number = str(existing["number"])
        if str(existing.get("state") or "").lower() == "closed":
            client(["issue", "reopen", number, "--repo", repo])
        result = client(
            [
                "issue",
                "edit",
                number,
                "--repo",
                repo,
                *(arg for login in config.owners for arg in ("--add-assignee", login)),
                "--body-file",
                text_path,
            ]
        )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or "issue update failed").strip())


def _is_bot(actor: dict) -> bool:
    login = str(actor.get("login") or "")
    return str(actor.get("type") or "") == "Bot" or login.endswith("[bot]")


def auto_merge_turned_off_by(timeline: list) -> str:
    """Who turned auto-merge off, when that is still the latest word on it.

    A person turning auto-merge off on a pull request means "do not merge this yet". The
    lander merges green pull requests whether or not auto-merge is armed, so without this
    check that signal was ignored (a pull request once merged hours after a person turned
    auto-merge off, because it still carried rivet:waiting). Returns the login
    when the latest auto-merge event is a person's ``auto_merge_disabled``, else "". Turning
    auto-merge back on, or ``/rivet merge``, releases it. A bot's disable (GitHub drops
    auto-merge itself on a new push from a fork, a base change, or a conflict) is not a hold.
    """
    latest: dict | None = None
    for item in timeline or []:
        if isinstance(item, dict) and item.get("event") in (
            "auto_merge_enabled",
            "auto_merge_disabled",
        ):
            latest = item
    if not latest or latest.get("event") != "auto_merge_disabled":
        return ""
    actor = latest.get("actor") or {}
    if not isinstance(actor, dict) or _is_bot(actor):
        return ""
    return str(actor.get("login") or "")


def _timeline_read(repo: str, number: int) -> list[str]:
    return ["api", "--paginate", f"repos/{repo}/issues/{number}/timeline?per_page=100"]


def _auto_merge_holder(client: GhClient, repo: str, number: int) -> str:
    result = client(_timeline_read(repo, number))
    if result.returncode != 0:
        # Fail closed: when we cannot tell, the lander does not merge it this run.
        return "unknown (timeline unreadable)"
    items: list = []
    # --paginate concatenates one JSON array per page.
    decoder = json.JSONDecoder()
    text = (result.stdout or "").strip()
    while text:
        page, end = decoder.raw_decode(text)
        if isinstance(page, list):
            items.extend(page)
        text = text[end:].lstrip()
    return auto_merge_turned_off_by(items)


def _cleanup_claims(
    client: GhClient, repo: str, numbers: list[int], config: ReminderConfig, now: datetime
) -> None:
    for number in numbers:
        try:
            timeline = _gh_json(client, ["api", f"repos/{repo}/issues/{number}/timeline"])
        except (RuntimeError, json.JSONDecodeError):
            continue
        events = []
        closed = False
        if isinstance(timeline, list):
            for item in timeline:
                if not isinstance(item, dict):
                    continue
                if item.get("event") == "closed":
                    closed = True
                label = item.get("label") or {}
                name = label.get("name") if isinstance(label, dict) else ""
                created = item.get("created_at") or ""
                if item.get("event") == "labeled" and name and created:
                    events.append(
                        {
                            "event": "labeled",
                            "label": str(name),
                            "created_at": _parse_time(str(created)),
                        }
                    )
        if claim_is_leaked(
            events, now=now, ttl_s=config.claim_ttl_s, closed=closed, label=config.claim_label
        ):
            client(
                [
                    "pr",
                    "edit",
                    str(number),
                    "--repo",
                    repo,
                    "--remove-label",
                    config.claim_label,
                ]
            )


def _runner_stdout(client: GhClient):
    from axiom.extensions.builtins.release.lander.adapters import ForgeUnavailable

    def runner(args: list[str]) -> str:
        result = client(args)
        if result.returncode != 0:
            raise ForgeUnavailable((result.stderr or result.stdout or "gh failed").strip())
        return result.stdout

    return runner


def _reading_ahead(client: GhClient, repo: str):
    """The forge's runner. The answer to its open list also starts the reads it makes next, one
    or two for each pull request. A package that words them differently just asks as before."""
    from axiom.extensions.builtins.release.lander import adapters

    runner = _runner_stdout(client)
    owner, _, name = repo.partition("/")

    def reads(rows: list) -> list[list[str]]:
        out = []
        for row in rows:
            number = str(row["number"])
            out.append(["pr", "view", number, "--repo", repo, "--json", adapters._detail_fields(row)])
            if not row.get("isDraft"):
                variables = ["-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}"]
                out.append(["api", "graphql", "-f", f"query={adapters._READY}", *variables])
        return out

    def run(args: list[str]) -> str:
        out = runner(args)
        if args[:2] == ["pr", "list"] and "open" in args:
            try:
                _ask_ahead(client, reads(json.loads(out or "[]")))
            except (AttributeError, KeyError, TypeError, ValueError):
                pass  # the forge asks one at a time, and says what is wrong with the list
        return out

    return run


class _Idle:
    def __init__(self) -> None:
        self.outcomes: list = []

    def to_dict(self) -> dict:
        return {"stopped": "", "outcomes": []}


class _NextPass:
    """The queue's guard once the next batch has started: a landing now would spoil it."""

    def may_land(self, number: int, sha: str) -> str:
        return "its checks have just passed; RIVET lands it on the next pass"

    def wait_for(self, number: int, sha: str) -> bool:
        return False

    def landed(self, number: int, sha: str) -> None:
        return None


def needs_repair(pull) -> bool:
    """The lander may ask a model to fix this one, which can take minutes."""
    return bool(getattr(pull, "failing_checks", ()) or getattr(pull, "review_findings", ()))


def _hand_over(client: GhClient, repo: str, red: list, *, start: bool):
    """Leave repairs to their own workflow, when the repository has one (``rivet_repair``).

    Starts it if a red commit has no diagnosis yet. The provider returned repairs nothing and
    says what was found; None means this pass repairs as before."""
    workflow = os.environ.get("RIVET_REPAIR_WORKFLOW", "").strip()
    if not workflow:
        return None
    import rivet_repair

    try:
        seen = rivet_repair.found(client, repo, red)
        waiting = [pull.number for pull in red if rivet_repair.due(pull, seen.get(pull.number))]
        # No key: the repository has no fixer, or today's cap is spent.
        if waiting and start and os.environ.get("OPENROUTER_API_KEY"):
            got = client(["workflow", "run", workflow, "--repo", repo])
            if got.returncode != 0:
                print(f"::warning::RIVET could not start {workflow}: {got.stderr.strip()[:160]}")
                return None
            print(f"started {workflow} for {', '.join(f'#{number}' for number in waiting)}")
        return rivet_repair.telling({number: row["title"] for number, row in seen.items() if row["title"]})
    except Exception as exc:  # noqa: BLE001 - a landing pass never fails over a repair
        print(f"::warning::RIVET's repair job could not be handed over to: {exc}")
        return None


def _together(first, second):
    """Two halves of one pass, as one result."""
    if not first.outcomes and not getattr(first, "stopped", ""):
        return second
    first.outcomes.extend(second.outcomes)
    if getattr(second, "stopped", ""):
        first.stopped = second.stopped
    return first


def _load_pulls(client: GhClient, repo: str, config_path: Path, focus: int | None):
    """One pull request on a pull-request event. The open set on a schedule."""
    from axiom.extensions.builtins.release.lander.adapters import GitHubForge, parse_pr
    from axiom.extensions.builtins.release.lander.config import load_config
    from axiom.infra.paths import get_user_state_dir

    state_dir = get_user_state_dir()
    lander = load_config(state_dir, repo, explicit=config_path)
    runner = _runner_stdout(client)
    if focus is None:
        forge = GitHubForge(
            runner=_reading_ahead(client, repo),
            limit=lander.pr_limit,
            self_landers=tuple(lander.self_landers),
        )
        loaded = forge.list_open(repo)
    else:
        raw = runner(["pr", "view", str(focus), "--repo", repo, "--json", _VIEW_FIELDS])
        row = json.loads(raw or "{}")
        loaded = [parse_pr(row, self_landers=tuple(lander.self_landers))]
    return loaded, lander, state_dir


def _act(client: GhClient, repo: str, loaded: list, lander, state_dir: Path, guard=None, provider=None):
    """``guard`` is the landing queue (``rivet_queue.Queue``): the last word before a merge.
    ``provider`` replaces the config's fixer."""
    from axiom.extensions.builtins.release.lander.actor import GitEffects, run_actor
    from axiom.infra.orchestrator.approval import ApprovalGate
    from axiom.infra.orchestrator.approval_store import FileActionStore

    if not loaded:
        return _Idle()

    claim_label = getattr(lander, "claim_label", "")

    class _Backoff(GitEffects):
        """Also claims a pull request only when the pass is about to change its branch. A label on
        and off again for each one that only waits took four seconds, five minutes with forty
        open, and started every workflow that listens for labels. A merge takes no claim: it is
        pinned to the tested head, and the label restarts a required check that listens for
        labels, so GitHub refuses the merge that follows."""

        def __init__(self, **kwargs) -> None:
            GitEffects.__init__(self, **kwargs)
            self.unclaimed: set[int] = set()

        def add_label(self, number: int, label: str) -> None:
            if guard is not None and label == claim_label:
                self.unclaimed.add(number)
            else:
                GitEffects.add_label(self, number, label)

        def remove_label(self, number: int, label: str) -> None:
            if label == claim_label and number in self.unclaimed:
                self.unclaimed.discard(number)
            else:
                GitEffects.remove_label(self, number, label)

        def _claim(self, number: int) -> None:
            if number in self.unclaimed:
                self.unclaimed.discard(number)
                GitEffects.add_label(self, number, claim_label)

        def apply(self, number: int, fix, head_sha: str) -> str:
            self._claim(number)
            return GitEffects.apply(self, number, fix, head_sha)

        def update_branch(self, number: int, sha: str) -> str:
            self._claim(number)
            return GitEffects.update_branch(self, number, sha)

        def _run(self, args: list[str], **kwargs) -> str:
            from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused

            last: Exception | None = None
            for attempt in range(5):
                try:
                    return GitEffects._run(self, args, **kwargs)
                except LanderRefused as exc:
                    last = exc
                    asked = server_merge(args, repo, str(exc))
                    if asked:
                        for wait in (*CHECK_RESTART_WAITS, None):
                            try:
                                return GitEffects._run(self, asked, **kwargs)
                            except LanderRefused as refused:
                                if server_stack_refused(str(refused)):
                                    # In the words the package knows: it lands the bottom of a
                                    # stack through the asynchronous merge, at the same head.
                                    raise LanderRefused(f"{STACK_REFUSAL}; the asynchronous merge is needed: {refused}") from refused
                                if wait is None or not check_restarting(str(refused)):
                                    print(f"GitHub's server refused the merge too: {refused}")
                                    raise exc from refused
                                print(f"#{args[3]}: a required check has just restarted; asking again in {wait} s")
                                time.sleep(wait)
                    if not rate_limited(Cmd(1, "", str(exc))) or attempt == 4:
                        raise
                    time.sleep(retry_seconds(str(exc), attempt))
            raise last or RuntimeError("gh failed")

        def rerun(self, number: int, sha: str) -> str:
            # The lander reads the checks once more just before every merge. A pull request
            # the queue will not take now reads as not passing, so the lander leaves it with
            # the queue's reason and escalates nothing.
            while True:
                state = GitEffects.rerun(self, number, sha)
                if guard is None:
                    return state
                why = guard.may_land(number, sha) if state == "passing" else ""
                running = state == "pending" or (why.startswith("waiting for ") and why.endswith(" to finish"))
                if not (running and guard.wait_for(number, sha)):
                    return rivet_queue.QUEUE_TAG + why if why else state

        def land(self, number: int, sha: str, method: str) -> None:
            from axiom.extensions.builtins.release.lander.loop_guard import LanderRefused

            while True:
                try:
                    GitEffects.land(self, number, sha, method)
                    break
                except LanderRefused as exc:
                    if guard is None or not rivet_queue.not_yet(str(exc)) or not guard.wait_for(number, sha):
                        raise
            if guard is not None:
                guard.landed(number, sha)

    gate = ApprovalGate(
        FileActionStore(
            state_dir / "agents" / "rivet" / "approvals.json",
            ttl_hours=lander.approval_ttl_hours,
        )
    )
    return run_actor(
        loaded,
        repo=repo,
        config=lander,
        state_dir=state_dir,
        effects=_Backoff(repo=repo, token_env=lander.token_env),
        gate=gate,
        provider=provider,
    )


def record_held_back(state_dir: Path, repo: str, loaded: list, held: list[tuple[int, str, str]]) -> int:
    """Put the pull requests this script kept from the pass into the decision ledger (#2390).

    ``held`` is ``(number, status, reason)``: ``reran`` for a stale or cancelled check RIVET
    re-ran itself, ``waiting`` for one whose auto-merge a person turned off. The actor never
    sees them, so without this the ledger has no record of why they did not land. Never raises.
    """
    if not held:
        return 0
    try:
        from types import SimpleNamespace

        from axiom.extensions.builtins.release.lander.decisions import record_pass

        heads = {getattr(pull, "number", None): getattr(pull, "head_sha", "") for pull in loaded}
        outcomes = [
            SimpleNamespace(number=n, status=status, reason=reason, head_sha=heads.get(n, ""), steps=(), action_id="")
            for n, status, reason in held
        ]
        return record_pass(state_dir, repo, loaded, SimpleNamespace(outcomes=outcomes, stopped=""))
    except Exception as exc:  # noqa: BLE001 - measuring never stops the lander
        print(f"decision ledger: held-back pull requests not recorded: {type(exc).__name__}")
        return 0


def _verify_signature(public: bytes, message: bytes, signature: bytes) -> bool:
    # The lander's package is installed beside this script and holds the only key code.
    from axiom.vega.identity.keypair import verify

    return verify(public, message, signature)


def _approval_reads(repo: str, number: int) -> tuple[list[str], list[str]]:
    return (
        ["pr", "view", str(number), "--repo", repo, "--json", rivet_relay.VIEW_FIELDS],
        ["api", f"repos/{repo}/issues/{number}/events", "--paginate", "--jq", ".[]"],
    )


def _read_approval(
    client: GhClient,
    repo: str,
    number: int,
    approvers: tuple[str, ...],
    rules: rivet_relay.Policy = rivet_relay.Policy(),  # noqa: B008 - frozen, and off
):
    """The owner approval on one pull request, read from the forge: typed, or relayed from chat."""
    view, history = _approval_reads(repo, number)
    row = _gh_json(client, view)
    row = row if isinstance(row, dict) else {}
    result = client(history)
    events: list | None = None
    if result.returncode == 0:
        events = []
        for line in (result.stdout or "").splitlines():
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                events.append(item)
    labels = [
        str(item.get("name") if isinstance(item, dict) else item) for item in row.get("labels") or []
    ]
    comments = list(row.get("comments") or [])
    typed = rivet_approval.approval(
        labels=labels,
        events=events,
        comments=comments,
        commits=list(row.get("commits") or []),
        approvers=approvers,
    )
    if typed.ok or not any(rivet_relay.is_relay_comment(str(c.get("body") or "")) for c in comments):
        return typed
    files = None
    if rules.mode == "live":
        listed = client(
            ["api", f"repos/{repo}/pulls/{number}/files?per_page=100", "--paginate", "--jq", ".[]"]
        )
        if listed.returncode == 0:
            files = [json.loads(line) for line in (listed.stdout or "").splitlines() if line.strip()]
    relay = rivet_relay.check(
        comments,
        rivet_relay.read_pull(repo, number, row, files),
        rules=rules,
        approvers=approvers,
        verify=_verify_signature,
    )
    return rivet_approval.with_relay(typed, relay)


def _for_lander(client: GhClient, repo: str, pulls: list, queue, lander, *, act: bool) -> list:
    """What the queue leaves for the lander, and, when its fixer takes review findings, the
    pull requests held by one, carrying what the review said. Those still cannot land."""
    excluded = queue.excluded if queue is not None else set()
    found = queue.findings if queue is not None else set()
    try:
        from axiom.extensions.builtins.release.lander import review_findings
    except ImportError:  # a pinned release older than this script
        takes = False
    else:
        takes = act and "repair" in lander.auto_allowed and review_findings.enabled(lander)
    if not takes:
        return [pull for pull in pulls if pull.number not in excluded]
    run = _runner_stdout(client)
    out = []
    for pull in pulls:
        if pull.number in excluded and pull.number not in found:
            continue
        if pull.number in found or pull.changes_requested_by:
            pull = review_findings.attach([pull], lander, repo, run)[0]
        if pull.number in found and not (pull.review_findings or pull.reviews_unread):
            continue
        out.append(pull)
    return out


def _clear_approved(
    client: GhClient,
    repo: str,
    pulls: list,
    lander,
    approvers: tuple[str, ...],
    rules: rivet_relay.Policy = rivet_relay.Policy(),  # noqa: B008 - frozen, and off
):
    """Protected pull requests the owner approved go to the lander without their paths, so the
    protected hold does not apply and they land after CI like any other. Returns the pulls and
    each protected pull request's approval (or why it has none).

    With ``[chat_approval]`` live, a relayed approval also answers a review RIVET itself waits
    on: the owner's own request, and another person's only when the owner said not to wait."""
    from axiom.extensions.builtins.release.lander.protect import config_categories

    def needs(pull) -> tuple[bool, tuple]:
        protected = bool(config_categories(pull.files, lander))
        pending = tuple(getattr(pull, "pending_human_reviewers", ()) or ())
        return protected or bool(rules.mode == "live" and pending), (protected, pending)

    asked = {pull.number: needs(pull) for pull in pulls}
    _ask_ahead(client, [read for number, (ask, _) in asked.items() if ask for read in _approval_reads(repo, number)])
    found: dict[int, object] = {}
    out = []
    for pull in pulls:
        ask, (protected, pending) = asked[pull.number]
        if not ask:
            out.append(pull)
            continue
        try:
            seen = _read_approval(client, repo, pull.number, approvers, rules)
        except (RuntimeError, json.JSONDecodeError) as exc:
            seen = rivet_approval.Approval(False, why_not=f"could not read the approval: {exc}")
        found[pull.number] = seen
        if seen.ok and (protected or seen.relay is not None):
            what = "protected paths approved" if protected else "approved"
            print(f"#{pull.number}: {what} by {seen.by} ({seen.how}); landing on green")
            changes: dict[str, object] = {"files": ()}
            if seen.relay is not None:
                print(f"#{pull.number}: {seen.sentence}")
                changes["pending_human_reviewers"] = seen.relay.remaining_reviewers(pending)
            # The installed package may be older than this script and lack the newer fields.
            known = {field.name for field in dataclasses.fields(pull)}
            changes["approval"] = seen.sentence
            if seen.relay is not None:
                changes["approval_note"] = f"Approval {seen.sentence}."
            out.append(
                dataclasses.replace(pull, **{k: v for k, v in changes.items() if k in known})
            )
        else:
            out.append(pull)
    return out, found


def _required_reader(client: GhClient, repo: str):
    """The default branch's required checks, read the lander's way. ``()`` when unknown."""

    def read(path: str) -> object:
        result = client(["api", path])
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "gh failed").strip())
        return json.loads(result.stdout or "null")

    def reader(base: str) -> tuple[str, ...]:
        from axiom.extensions.builtins.release.lander.checks import read_required

        return tuple(read_required(read, repo, base) or ())

    return reader


def _queue_for(
    client: GhClient, repo: str, config: ReminderConfig, config_path: Path, lander,
    *, act: bool, now: datetime, focus: int | None, loaded: list = (),
):
    """The landing queue for this pass, prepared. None when ``[queue]`` turns it off.

    A queue that cannot be prepared raises; the caller then lands nothing this pass:
    landing without it could merge into a stacked branch or onto red main."""
    try:
        data = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        data = {}
    from axiom.extensions.builtins.release.lander import owner_hold
    from axiom.extensions.builtins.release.lander.protect import config_categories

    pulls = {pull.number: pull for pull in loaded}

    def waits_for_person(number: int) -> bool:
        pull = pulls.get(number)
        if pull is None:
            return False
        if getattr(pull, "pending_human_reviewers", ()) or owner_hold.hold_for(pull, lander, repo=repo):
            return True
        return bool(config_categories(pull.files, lander)) and not _read_approval(
            client, repo, number, owner_approvers(config, lander)
        ).ok

    cfg = rivet_queue.load_queue_config(data, os.environ, flaky=config.rerun_check_names)
    if not cfg.enabled:
        return None
    queue = rivet_queue.Queue(
        client,
        repo,
        cfg,
        now=now,
        required_reader=_required_reader(client, repo),
        allowed=frozenset(lander.auto_allowed) if act else frozenset(),
        foreign_labels=config.foreign_claim_labels,
        writes=act and os.environ.get("AXIOM_LANDER_KILL", "") != "1",
        owners=config.owners,
        files={pull.number: pull.files for pull in loaded},
        held_for_owner=frozenset(
            pull.number for pull in loaded if pull.draft and owner_hold.hold_for(pull, lander, repo=repo)
        ),
        check_name=config.check_name,
        waits_for_person=waits_for_person,
    )
    queue.prepare(focus)
    return queue


def required_cancelled(client: GhClient, repo: str, number: int) -> frozenset[str]:
    """Names of required checks whose latest conclusion is cancelled.

    ``gh pr checks --required`` is the forge's own answer to which checks are
    required. It exits non-zero while checks are pending or none are required, and
    still prints the JSON, so the exit code is not read. Any error is no answer.
    """
    result = client(
        ["pr", "checks", str(number), "--repo", repo, "--required", "--json", "name,bucket"]
    )
    try:
        rows = json.loads(result.stdout or "[]")
    except json.JSONDecodeError:
        return frozenset()
    if not isinstance(rows, list):
        return frozenset()
    return frozenset(
        str(row.get("name"))
        for row in rows
        if isinstance(row, dict) and str(row.get("bucket") or "").lower() == "cancel"
    )


def _attach_failed_steps(
    client: GhClient, repo: str, checks: tuple[CheckView, ...], patterns: tuple[str, ...]
) -> tuple[CheckView, ...]:
    """Fill failed step names for a failing job so a static step is not rerun.

    Only for a check ``patterns`` would rerun: the steps of any other change nothing.
    """
    filled: list[CheckView] = []
    for check in checks:
        conclusion = check.conclusion.upper()
        job = rivet_queue.job_id_from_check_url(check.url) or job_id_from_url(check.url)
        would_rerun = any(pattern.lower() in check.name.lower() for pattern in patterns)
        if conclusion == "FAILURE" and job and would_rerun and not check.failed_steps:
            try:
                payload = _gh_json(client, ["api", f"repos/{repo}/actions/jobs/{job}"])
            except (RuntimeError, json.JSONDecodeError):
                filled.append(check)
                continue
            filled.append(
                dataclasses.replace(
                    check, failed_steps=rivet_queue.failed_step_names(payload)
                )
            )
        else:
            filled.append(check)
    return tuple(filled)


def _view_read(repo: str, number: int) -> list[str]:
    return ["pr", "view", str(number), "--repo", repo, "--json", _VIEW_FIELDS]


def _read_one(
    client: GhClient, repo: str, number: int, rerun_names: tuple[str, ...] = ()
) -> PullSnapshot:
    """``rerun_names`` is given only where the caller goes on to decide about a rerun."""
    row = _gh_json(client, _view_read(repo, number))
    if not isinstance(row, dict):
        raise RuntimeError(f"could not read pull request {number}")
    snap = _snapshot_from_row(row)
    return dataclasses.replace(snap, checks=_attach_failed_steps(client, repo, snap.checks, rerun_names))


_BLOCKER_FIELDS = "number,title,url,state,isDraft,mergeable,labels,statusCheckRollup"
_MAX_BLOCKERS = 10


def _batching_hold(
    client, repo: str, pull: PullSnapshot, config: ReminderConfig
) -> BatchingHold | None:
    """Read who the batching gate is waiting for. None when this is not a batching hold.

    The names come from the gate's own failure annotation, so RIVET repeats the
    gate's verdict and never recomputes it. A read that fails leaves the list
    empty or the blocker "unknown"; it never hides the hold.
    """
    gate = batching_checks(pull.checks, config.batching_check_names)
    if not gate:
        return None
    messages: list[str] = []
    for check in gate:
        job = job_id_from_url(check.url)
        if not job:
            continue
        try:
            rows = _gh_json(client, ["api", f"repos/{repo}/check-runs/{job}/annotations"])
        except (RuntimeError, json.JSONDecodeError):
            continue
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and str(row.get("annotation_level")) == "failure":
                messages.append(str(row.get("message") or ""))
    blockers: list[Blocker] = []
    for number in blocker_numbers(messages, own=pull.number)[:_MAX_BLOCKERS]:
        try:
            row = _gh_json(
                client, ["pr", "view", str(number), "--repo", repo, "--json", _BLOCKER_FIELDS]
            )
        except (RuntimeError, json.JSONDecodeError):
            row = None
        if not isinstance(row, dict):
            blockers.append(Blocker(number, "", "", "unknown"))
            continue
        blockers.append(
            Blocker(
                number, str(row.get("title") or ""), str(row.get("url") or ""), blocker_state(row)
            )
        )
    return BatchingHold(checks=gate, blockers=tuple(blockers))


def _ensure_label(client: GhClient, repo: str, name: str, color: str, description: str) -> None:
    listed = _gh_json(client, ["label", "list", "--repo", repo, "--limit", "200", "--json", "name"])
    names = set()
    if isinstance(listed, list):
        names = {str(item.get("name")) for item in listed if isinstance(item, dict)}
    if name not in names:
        client(
            [
                "label",
                "create",
                name,
                "--repo",
                repo,
                "--color",
                color,
                "--description",
                description,
            ]
        )


def _approves(payload: dict, body: str) -> bool:
    """An owner's approval that carries no /rivet command: a comment or an approving review."""
    review = payload.get("review") or {}
    return rivet_approval.is_approval_comment(body) or rivet_relay.is_relay_comment(body) or (
        str(review.get("state") or "").lower() == "approved"
    )


def _start_landing_pass(client: GhClient) -> int:
    """Ask for a landing pass now, so an approval does not wait hours for the schedule.

    It is dispatched, not run here: the caller puts landing passes in one queue, and a second
    pass beside it could land past the batch size. A caller without `workflow_dispatch`
    refuses; the approval then counts on the next pass, as it did before.
    """
    repo = (os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    # owner/repo/.github/workflows/rivet-lander.yml@refs/heads/main
    workflow = (os.environ.get("GITHUB_WORKFLOW_REF") or "").split("@")[0].rsplit("/", 1)[-1]
    if not repo or not workflow:
        print("approval seen; it counts on the next landing pass")
        return 0
    done = client(["workflow", "run", workflow, "--repo", repo])
    if done.returncode != 0:
        print(f"approval seen; no landing pass could be started ({done.stderr.strip()[:200]}); it counts on the next one")
        return 0
    print("approval seen; started a landing pass")
    return 0


def run_command(client: GhClient, config: ReminderConfig) -> int:
    payload = _event_payload()
    author = ""
    body = ""
    number = _focus(os.environ.get("GITHUB_EVENT_NAME") or "")
    if "comment" in payload:
        author = str((payload["comment"].get("user") or {}).get("login") or "")
        body = str(payload["comment"].get("body") or "")
        number = int((payload.get("issue") or {}).get("number") or number or 0) or number
    elif "review" in payload:
        author = str((payload["review"].get("user") or {}).get("login") or "")
        body = str(payload["review"].get("body") or "")
        number = int((payload.get("pull_request") or {}).get("number") or number or 0) or number
    parsed = parse_command(body)
    if not parsed and author_allowed(author) and number and _approves(payload, body):
        return _start_landing_pass(client)
    if not parsed or not author_allowed(author) or not number:
        print("ignored rivet command")
        return 0
    repo = (os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    snap = _read_one(client, repo, number)
    state = state_from_comments(snap.comments)
    run_ids = tuple(
        check.run_id
        for check in snap.checks
        if check.run_id and check.conclusion.upper() == "FAILURE"
    )
    plan = command_plan(
        parsed,
        author=author,
        number=number,
        repo=repo,
        state=state,
        run_ids=run_ids if parsed[0] in {"rerun", "option"} else (),
        gate_run_ids=tuple(
            check.run_id
            for check in batching_checks(snap.checks, config.batching_check_names)
            if check.run_id
        ),
        exempt_label=config.batch_exempt_label,
    )
    if any("--add-label" in args and config.batch_exempt_label in args for args in plan):
        _ensure_label(
            client,
            repo,
            config.batch_exempt_label,
            "c5def5",
            "Exempt from the PR batching gate, with a recorded reason",
        )
    if run_plan(client, plan, repo, number):
        return 1
    print(f"acted on /rivet {parsed[0]} for {repo}#{number}")
    return 0


def run_plan(client: GhClient, plan: list[list[str]], repo: str, number: int) -> int:
    """Run a command's ``gh`` steps in order; 1 at the first that fails, after saying why.

    A merge GitHub refuses because the pull request is in a stack goes through the
    asynchronous merge (:func:`merge_async`); any other refused merge is tried once more
    with ``--admin``.
    """
    for args in plan:
        result = client(args)
        if result.returncode != 0 and args[:2] == ["pr", "merge"]:
            if stack_refused(result):
                method = "squash" if "--squash" in args else "merge"
                result = merge_async(client, repo, number, method)
            else:
                result = client([*args, "--admin"])
        if result.returncode != 0:
            print(result.stderr or result.stdout)
            return 1
    return 0


def server_merge(args: list[str], repo: str, refusal: str) -> list[str]:
    """The same merge, asked of GitHub's server. Empty when ``refusal`` is another one.

    ``gh pr merge`` gives up by itself when GitHub calls a pull request BLOCKED, and GitHub
    calls it that for everybody once a rule limits who may update the branch, also for the
    app the rule lets through. The server knows who asks: it still enforces every rule that
    binds RIVET, and the merge stays pinned to the tested head. Nothing is forced.
    """
    if args[:3] != ["gh", "pr", "merge"] or "--merge" not in args or "--match-head-commit" not in args:
        return []
    if "base branch policy prohibits the merge" not in refusal:
        return []
    sha = args[args.index("--match-head-commit") + 1]
    return ["gh", "api", "-X", "PUT", f"repos/{repo}/pulls/{args[3]}/merge",
            "-f", f"sha={sha}", "-f", "merge_method=merge"]


#: Seconds between tries while a required check restarts (a label, a retitle).
CHECK_RESTART_WAITS = (10, 20, 30)


def check_restarting(refusal: str) -> bool:
    """True when a required check has no result yet: GitHub drops the last one for some seconds
    when an event starts the check again, also one that is then skipped. One that failed, or is
    running, is worded differently, and a merge asked again is still refused if it fails."""
    return bool(re.search(r'Required status check "[^"]+" is expected', refusal))


#: What GitHub says when it refuses the ordinary merge for a pull request in a stack.
STACK_REFUSAL = "part of a stack"


def server_stack_refused(refusal: str) -> bool:
    """The merge endpoint's own words for it, unlike ``gh pr merge``'s (SoilMetrix #3938)."""
    return "stacked PRs via this endpoint" in refusal


def stack_refused(result: Cmd) -> bool:
    """True when a merge failed only because GitHub counts the pull request as in a stack."""
    text = f"{result.stderr}\n{result.stdout}"
    return STACK_REFUSAL in text and "asynchronous" in text


def merge_async(
    client: GhClient,
    repo: str,
    number: int,
    method: str,
    *,
    wait_s: float = 300.0,
    every_s: float = 5.0,
    sleep=time.sleep,
    clock=time.monotonic,
) -> Cmd:
    """Merge the bottom of a stack the way GitHub requires: ``PUT .../merge-async``.

    That API merges every open pull request below the one named, so it is used only when
    the pull request's base is the default branch. It is pinned to the head read here, and
    the result is followed until it ends. The same rule as the lander's (Axiom's
    ``lander/stacked_merge.py``), kept here because this script runs against whichever
    ``axiom-os-lm`` a repository pins.
    """
    view = client(["pr", "view", str(number), "--repo", repo, "--json", "baseRefName,headRefOid"])
    repo_view = client(["repo", "view", repo, "--json", "defaultBranchRef"])
    for done in (view, repo_view):
        if done.returncode != 0:
            return done
    try:
        pr = json.loads(view.stdout)
        default = str(json.loads(repo_view.stdout).get("defaultBranchRef", {}).get("name") or "")
    except (ValueError, AttributeError) as exc:
        return Cmd(1, "", f"could not read #{number} or {repo}: {exc}")
    base, head = str(pr.get("baseRefName") or ""), str(pr.get("headRefOid") or "")
    if not default or base != default:
        return Cmd(
            1,
            "",
            f"#{number} is stacked on {base or 'another branch'}, not {default or 'the default branch'}: "
            "the asynchronous merge would merge the pull requests below it too. Merge those first.",
        )
    done = client(
        ["api", "-X", "PUT", f"repos/{repo}/pulls/{number}/merge-async",
         "-f", f"sha={head}", "-f", f"merge_method={method}", "-f", "merge_action=direct_merge"]
    )  # fmt: skip
    deadline = clock() + wait_s
    while True:
        if done.returncode != 0:
            return done
        try:
            reply = json.loads(done.stdout)
        except ValueError:
            return Cmd(1, "", f"#{number}: the asynchronous merge answered something unreadable")
        details = reply.get("details") or {}
        status, uuid = str(reply.get("status") or ""), str(details.get("uuid") or "")
        if status != "pending":
            break
        if not uuid or clock() >= deadline:
            return Cmd(1, "", f"#{number}: the merge is still pending; it may still land")
        sleep(every_s)
        done = client(["api", f"repos/{repo}/pulls/{number}/merge-async/{uuid}"])
    if status != "merged":
        why = str(details.get("message") or "no reason given")
        return Cmd(1, "", f"#{number}: the asynchronous merge ended {status or 'unread'}: {why}")
    return Cmd(0, f"merged #{number} through the asynchronous merge", "")


def run_land(
    client: GhClient, config: ReminderConfig, config_path: Path, *, act: bool = True
) -> int:
    """One landing pass. ``act`` False reports only: nothing may be merged."""
    event = os.environ.get("EVENT_NAME") or os.environ.get("GITHUB_EVENT_NAME") or "schedule"
    focus = _focus(event)
    if pull_read_plan(event, focus) == "view" and focus is None:
        print("a pull request event needs a pull request number", file=sys.stderr)
        return 1
    repo = (os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY") or "").strip()
    if not repo:
        print("REPO is required", file=sys.stderr)
        return 1
    now = datetime.now(UTC)
    _ensure_label(client, repo, config.waiting_label, "fbca04", "Waiting on the owner via RIVET")
    _ensure_label(client, repo, config.claim_label, "5319e7", "Claimed by the Rivet PR lander")
    loaded, lander, state_dir = _load_pulls(client, repo, config_path, focus)
    claim_numbers: list[int] = []
    if focus is None:
        listed = _gh_json(
            client,
            [
                "pr",
                "list",
                "--repo",
                repo,
                "--label",
                config.claim_label,
                "--state",
                "all",
                "--limit",
                "100",
                "--json",
                "number",
            ],
        )
        if isinstance(listed, list):
            claim_numbers = [int(item["number"]) for item in listed if isinstance(item, dict)]
    else:
        claim_numbers = [pull.number for pull in loaded if config.claim_label in pull.labels]
    _cleanup_claims(client, repo, claim_numbers, config, now)

    held_back: set[int] = set()
    held_why: list[tuple[int, str, str]] = []
    reran: list[WaitingRow] = []
    for pull in loaded:
        names = [item.name for item in pull.failing_checks]
        stale = any(
            pattern.lower() in name.lower()
            for pattern in config.rerun_check_names
            for name in names
        )
        cancelled: frozenset[str] = frozenset()
        if names and config.rerun_cancelled:
            cancelled = required_cancelled(client, repo, pull.number)
        if not stale and not cancelled:
            continue
        snap = _read_one(client, repo, pull.number, config.rerun_check_names)
        preview = decide_pull(
            pull=snap,
            outcome=Outcome("escalated", "checks not green"),
            now=now,
            config=config,
            required_cancelled=cancelled,
        )
        if preview.rerun_run_ids:
            _apply_decision(client, repo, snap, preview, config)
            # RIVET reran them itself. That is its work, not a decision for the owner.
            held_back.add(pull.number)
            held_why.append((pull.number, "reran", "re-ran a stale or cancelled check"))
    _ask_ahead(client, [_timeline_read(repo, pull.number) for pull in loaded if pull.number not in held_back])
    for pull in loaded:
        if pull.number in held_back:
            continue
        holder = _auto_merge_holder(client, repo, pull.number)
        if not holder:
            continue
        held_back.add(pull.number)
        held_why.append((pull.number, "waiting", f"auto-merge was turned off by {holder}"))
        print(f"#{pull.number}: auto-merge turned off by {holder}; not landing it")
        try:
            snap = _read_one(client, repo, pull.number)
        except (RuntimeError, json.JSONDecodeError, KeyError, ValueError):
            continue
        reran.append(
            _waiting_row(
                snap,
                f"auto-merge was turned off by {holder}; turn it back on or reply /rivet merge to land",
                now,
                config,
            )
        )
    queue = None
    may_act = act
    try:
        queue = _queue_for(client, repo, config, config_path, lander, act=act, now=now, focus=focus, loaded=loaded)
    except Exception as exc:  # noqa: BLE001 - no queue, no landing: never merge blind
        print(f"::warning::RIVET queue could not be prepared ({exc}); nothing lands this pass")
        may_act = False
    approvers = owner_approvers(config, lander)
    for_actor, approvals = _clear_approved(
        client,
        repo,
        # Oldest first: the batch is the oldest ready pull requests.
        _for_lander(
            client,
            repo,
            sorted((pull for pull in loaded if pull.number not in held_back), key=lambda pull: pull.number),
            queue,
            lander,
            act=may_act,
        ),
        lander,
        approvers,
        chat_policy(tomllib.loads(config_path.read_text(encoding="utf-8"))),
    )
    # Repairs go last. One that asks a model took over three minutes, and every landing and the
    # next batch waited behind it.
    red = [pull for pull in for_actor if needs_repair(pull)]
    acting = lander if may_act else dataclasses.replace(lander, auto_allowed=())
    acted = _act(client, repo, [p for p in for_actor if not needs_repair(p)], acting, state_dir, guard=queue)
    if queue is not None:
        try:
            queue.batch.finish()
        except Exception as exc:  # noqa: BLE001 - the pass is reported even when no batch was built
            print(f"::warning::RIVET could not start the next batch test: {exc}")
    if red and not getattr(acted, "stopped", ""):
        elsewhere = _hand_over(client, repo, red, start=may_act and focus is None)
        more = {"provider": elsewhere} if elsewhere is not None else {}
        acted = _together(acted, _act(client, repo, red, acting, state_dir, guard=queue and _NextPass(), **more))
    record_held_back(state_dir, repo, loaded, held_why)
    output = os.environ.get("LANDER_OUTPUT_FILE") or ""
    if output:
        Path(output).write_text(json.dumps(acted.to_dict(), indent=2), encoding="utf-8")
    rows: list[WaitingRow] = []
    decided: set[int] = set()
    _ask_ahead(client, [_view_read(repo, o.number) for o in acted.outcomes if o.number not in held_back])
    for outcome in acted.outcomes:
        if outcome.number in held_back:
            continue
        try:
            snap = _read_one(client, repo, outcome.number, config.rerun_check_names)
        except (RuntimeError, json.JSONDecodeError, KeyError, ValueError) as exc:
            print(f"could not refresh #{outcome.number}: {exc}")
            continue
        status, reason = outcome.status, outcome.reason
        # A fixer outage is not a hold: the pull request is red and its author fixes it.
        status, reason = rivet_approval.fixer_outcome(
            status,
            reason,
            [c.name for c in snap.checks if c.conclusion.upper() in {"FAILURE", "TIMED_OUT", "STARTUP_FAILURE"}],
        )
        seen = approvals.get(outcome.number)
        why = getattr(seen, "why_not", "")
        if why and is_human_review_hold(reason) and not reason.startswith("protected"):
            reason = f"{reason}; approval not counted: {why}"
        if reason.startswith("protected"):
            reason = (
                f"{reason}; {f'approval not counted: {why}; ' if why else ''}"
                f"{rivet_approval.approval_hint(rivet_approval.DEFAULT_LABEL, approvers)}"
            )
        if queue is not None:
            # A queue wait or a merge GitHub refused while a check ran is not the owner's.
            status, reason = rivet_queue.queue_outcome(status, reason)
            if status != "landed":
                reason = queue.batch.reason(outcome.number) or reason
                queue.note(outcome.number, reason)
        hold = None
        if status != "landed":
            hold = _batching_hold(client, repo, snap, config)
        decision = decide_pull(
            pull=snap,
            outcome=Outcome(status, reason),
            now=now,
            config=config,
            batching=hold,
        )
        if decision.check:
            decided.add(snap.number)
        if decision.rerun_run_ids:
            _apply_decision(client, repo, snap, decision, config)
            continue
        if decision.escalate and decision.sticky:
            _apply_decision(client, repo, snap, decision, config)
            blocking = batching_reason(hold) if hold is not None else reason
            # The comment on the pull request goes to its author. Only a decision
            # is listed for the owner.
            if hold is not None or is_a_decision(status, reason):
                rows.append(_waiting_row(snap, blocking, now, config))
        elif decision.sticky:
            # Queued behind older pull requests that are landing: say so, ask nothing.
            _apply_decision(client, repo, snap, decision, config)
        elif decision.remove_labels:
            for label in decision.remove_labels:
                client(["pr", "edit", str(snap.number), "--repo", repo, "--remove-label", label])
    notice = ""
    if queue is not None:
        queue.publish(check_name=config.check_name, decided=decided)
        notice = queue.notice()
    quota = quota_notice_for(rows, held_why)
    if quota:
        notice = f"{quota}\n\n{notice}".strip() if notice else quota
    if focus is None:
        _publish_issue(client, repo, [*reran, *rows], config, now, notice=notice)
        if act and config.stale_warn_days > 0:
            old_enough = [
                p for p in loaded
                if (_aware(now) - _aware(p.created_at)).days >= config.stale_warn_days
            ]
            snaps: list[PullSnapshot] = []
            for pull in old_enough:
                try:
                    snaps.append(_read_one(client, repo, pull.number))
                except (RuntimeError, json.JSONDecodeError, KeyError, ValueError):
                    continue
            _sweep_stale(client, repo, snaps, config, now)
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    config_path = Path(".axiom/release-lander.toml")
    if "--config" in argv:
        config_path = Path(argv[argv.index("--config") + 1])
    if not os.environ.get("GH_TOKEN"):
        print("GH_TOKEN is required", file=sys.stderr)
        return 1 if os.environ.get("GITHUB_ACTIONS") else 0
    config = load_reminder_config(config_path, os.environ.get("OWNER", ""))
    configure(owner=config.assignee, issue_title=config.issue_title, marker=config.sticky_marker)
    act = "--act" in argv
    client = GhClient(_run_gh, time.sleep)
    event = os.environ.get("EVENT_NAME") or os.environ.get("GITHUB_EVENT_NAME") or ""
    try:
        if event in {"issue_comment", "pull_request_review"}:
            return run_command(client, config)
        return run_land(client, config, config_path, act=act)
    except (RuntimeError, json.JSONDecodeError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
