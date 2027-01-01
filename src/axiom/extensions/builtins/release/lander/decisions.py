# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The decision ledger: one append-only record per lander decision, and the numbers from them.

A pass already ends with one ``ActorOutcome`` per pull request. ``record_pass`` turns each
into a ``DecisionRecord`` (land, hold with its reason code, fix, rerun, close; a revert has
the same shape) and appends it through a ``DecisionStore``. ``summarize`` is a pure function
from records to the numbers RIVET is judged by: time from ready to main (median and p90),
holds by reason, and the revert rate; ``ledger_report`` builds the fuller report on them.

A hold is written when it starts or changes (another head, another reason), never once per
pass, so a pull request that waits a day is one record and the first record is when the
hold began. An action (land, fix, rerun, close, revert) is always written.

A pass itself leaves a record under pull request 0: ``stop`` when it stopped before deciding
anything (the kill switch, the release lock, red main, the budget's batching gate), with the
stop as its reason code, and ``go`` when it ran. Both repeat-suppress like a hold, so the
ledger holds the moments landing stopped and started again, and a ready pull request that
waited through a stop has that stop to explain it.

The store here is ``JsonlDecisionLedger``: JSON lines under ``<state>/agents/rivet/``, beside
the lander's other state. It lasts exactly as long as that directory does, which on a forge
workflow runner is one run: there ``collect_for_upload`` hands the file to an artifact named
``ARTIFACT_NAME``, and ``decision_ingest`` on a node appends those artifacts to the database
store (``decision_db``). Recording never fails a pass and never changes what the lander does.
"""

from __future__ import annotations

import functools
import json
import logging
import math
import os
import re
import shutil
import statistics
import sys
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, fields
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from axiom.infra.state import locked_append_jsonl

_log = logging.getLogger(__name__)

#: The record's schema number. A reader ignores fields it does not know.
SCHEMA = 1

DECISIONS = ("land", "hold", "fix", "rerun", "revert", "close", "stop", "go")

#: Decisions that are a state, not an act: written when they start or change, never repeated.
REPEATING = frozenset({"hold", "stop", "go"})

#: The pull request number a pass-level record (``stop``, ``go``) is filed under.
PASS = 0

#: The reason code of a landing a person made by hand (read from the forge at ingest).
BY_PERSON = "by-person"

#: The artifact every deciding workflow run uploads its records under, and ingest looks for.
ARTIFACT_NAME = "rivet-decisions"
#: The file inside it.
ARTIFACT_FILE = "decisions.jsonl"

#: Outcome statuses that mean the lander changed something, and the decision each is.
_ACTION_STATUS = {
    "applied": ("fix", ""),
    "repaired": ("fix", "base-drift"),
    "updated": ("rerun", "update-branch"),
    "ci-started": ("rerun", "ci-start"),
    "retargeted": ("rerun", "retarget"),
    "rebased": ("rerun", "base-drift"),
    # The action re-ran a check it reads as stale or cancelled before the pass.
    "reran": ("rerun", "stale-red"),
}

#: A hold's reason code, by how the lander's reason text starts. First match wins.
_HOLD_PREFIX = (
    ("held_for_owner_review", "owner-review"),
    ("waiting on", "review-pending"),
    ("changes requested", "changes-requested"),
    ("draft", "draft"),
    ("protected:", "protected-path"),
    ("land = false", "landing-off"),
    ("conflict", "merge-conflict"),
    ("tests not run", "tests-not-run"),
    ("checks not green", "checks-not-green"),
    ("not merged: rivet could not read", "checks-unreadable"),
    ("ci never ran", "ci-never-ran"),
    ("stacked on", "stacked"),
    ("wrong base", "wrong-base"),
    ("budget-", "budget"),
    ("batch wait", "batch-wait"),
    ("foreign-claim", "foreign-claim"),
    ("behind", "behind-base"),
    ("cancelled checks", "cancelled-checks"),
    ("stale failure", "stale-red"),
    ("handoff", "fixer-handoff"),
    ("fixer unavailable", "fixer-unavailable"),
    ("auto-merge was turned off", "auto-merge-off"),
    ("head moved", "head-moved"),
    ("approval ttl", "approval-expired"),
    ("round cap", "round-cap"),
    ("raci-skip", "raci-skip"),
    ("auto-approve failed", "auto-approve-failed"),
    ("approver not on the roster", "approver-not-on-roster"),
)

#: A wait whose reason is only the action type is a proposal waiting for its approver.
_ACTION_TYPES = frozenset({"merge", "enqueue", "repair", "rerun", "update_branch", "close"})

#: A diagnosis that names no kind, word for word: the hold says so rather than "needs-person".
_EXACT_REASON = {"unknown": "diagnosis-unknown", "human_route": "human-route"}

_STATUS_CODE = {
    "claim-expired": "claim-expired",
    "expired": "approval-expired",
    "rejected": "rejected",
    "invalidated": "head-moved",
    "escalated": "needs-person",
}


@dataclass(frozen=True)
class DecisionRecord:
    """One decision about one pull request. Times are ISO 8601 in UTC."""

    repo: str
    pr: int
    head_sha: str
    #: One of ``DECISIONS``.
    decision: str
    #: Why, as a stable code. Empty for a plain landing or fix.
    reason_code: str
    decided_at: str
    #: When the pull request last became ready for review; its opening when it was never
    #: a draft; None while it is a draft. Ready-to-main time is ``decided_at`` minus this.
    ready_at: str | None = None
    opened_at: str | None = None
    #: The lander's own words and outcome, kept so a code can be refined later.
    reason: str = ""
    status: str = ""
    steps: tuple[str, ...] = ()
    base_ref: str = ""
    author: str = ""
    checks: str = ""
    ci_attempts: int = 0
    action_id: str = ""
    #: ``merge`` lands now; ``enqueue`` arms the forge's own merge, so ``decided_at`` is the arming.
    land_method: str = ""
    #: The forge run that made the decision, when there is one.
    source_run: str = ""
    actor: str = "rivet"
    #: The owner's approval behind it, when one lifted a hold: ``typed by <login> (<how>)`` or
    #: ``relayed from session <id> ...`` with the owner's words.
    approval: str = ""
    #: Run cost. Nothing fills these yet.
    run_minutes: float | None = None
    cost_usd: float | None = None
    id: str = ""
    schema: int = SCHEMA

    def to_dict(self) -> dict[str, Any]:
        row = asdict(self)
        row["steps"] = list(self.steps)
        return row

    @classmethod
    def from_dict(cls, row: Mapping[str, Any]) -> DecisionRecord:
        known = {item.name for item in fields(cls)}
        data = {name: value for name, value in row.items() if name in known}
        data["pr"] = int(data.get("pr") or 0)
        data["steps"] = tuple(str(step) for step in data.get("steps") or ())
        return cls(**data)

    @property
    def key(self) -> tuple[str, int]:
        return (self.repo, self.pr)


#: The Dependabot rule's codes (``lander.dependabot``, R9). Its hold keeps the ``protected:``
#: reason first and names the rule it missed in brackets; that name is the code.
_DEPENDABOT_LANDED = "dependabot-patch-lockfile"
_DEPENDABOT_HOLD = re.compile(
    r"\((dependabot-(?:not-dependabot|foreign-commit|not-lockfile-only|protected-path"
    r"|metadata-missing|update-type-unknown|not-patch)):"
)


def _hold_code(status: str, reason: str, steps: Sequence[str]) -> str:
    text = reason.strip().lower()
    if "drift" in steps or text.startswith("drift"):
        return "base-drift"
    if text.startswith("protected:") and (found := _DEPENDABOT_HOLD.search(text)):
        return found.group(1)
    for prefix, code in _HOLD_PREFIX:
        if text.startswith(prefix):
            return code
    if text in _EXACT_REASON:
        return _EXACT_REASON[text]
    if status == "waiting" and text in _ACTION_TYPES:
        return "awaiting-approval"
    if status == "verified":
        return "checks-not-green"
    return _STATUS_CODE.get(status, status or "unknown")


def decision_for(status: str, reason: str = "", steps: Sequence[str] = ()) -> tuple[str, str]:
    """The decision and reason code for one lander outcome. An unknown status is a hold."""
    if status == "landed":
        if reason == "closed":
            return ("close", "superseded")
        return ("land", _DEPENDABOT_LANDED if reason.startswith(_DEPENDABOT_LANDED) else "")
    if status in _ACTION_STATUS:
        return _ACTION_STATUS[status]
    if status == "verified" and "apply" in steps:
        return ("fix", "")
    return ("hold", _hold_code(status, reason, steps))


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def from_outcome(
    outcome: Any,
    *,
    repo: str,
    pull: Any = None,
    decided_at: datetime,
    source_run: str = "",
    land_method: str = "",
) -> DecisionRecord:
    """Build the record for one ``ActorOutcome``. ``pull`` is its ``OpenPull`` when known."""
    steps = tuple(str(step) for step in getattr(outcome, "steps", ()) or ())
    status = str(getattr(outcome, "status", "") or "")
    reason = str(getattr(outcome, "reason", "") or "")
    decision, code = decision_for(status, reason, steps)
    opened = getattr(pull, "created_at", None)
    ready = None
    if pull is not None and not getattr(pull, "draft", False):
        ready = getattr(pull, "ready_at", None) or opened
    return DecisionRecord(
        repo=repo,
        pr=int(getattr(outcome, "number", 0) or 0),
        head_sha=str(getattr(outcome, "head_sha", "") or getattr(pull, "head_sha", "") or ""),
        decision=decision,
        reason_code=code,
        decided_at=_iso(decided_at) or "",
        ready_at=_iso(ready),
        opened_at=_iso(opened),
        reason=reason[:300],
        status=status,
        steps=steps,
        base_ref=str(getattr(pull, "base_ref", "") or ""),
        author=str(getattr(pull, "author", "") or ""),
        checks=str(getattr(pull, "checks", "") or ""),
        ci_attempts=int(getattr(pull, "ci_attempts", 0) or 0),
        action_id=str(getattr(outcome, "action_id", "") or ""),
        land_method=land_method if decision == "land" else "",
        source_run=source_run,
        approval=str(getattr(pull, "approval", "") or ""),
        id=uuid.uuid4().hex,
    )


def same_hold(earlier: DecisionRecord | None, record: DecisionRecord) -> bool:
    """True when ``record`` is a hold (or a pass's stop or go) that only repeats the record before it."""
    return (
        record.decision in REPEATING
        and earlier is not None
        and (earlier.decision, earlier.reason_code, earlier.head_sha)
        == (record.decision, record.reason_code, record.head_sha)
    )


class DecisionStore(Protocol):
    """Where decision records are kept. Append-only: nothing is edited or removed."""

    def append(self, records: Sequence[DecisionRecord]) -> int | None: ...

    def records(self, repo: str | None = None) -> list[DecisionRecord]: ...


def ledger_path(state_dir: Path) -> Path:
    return Path(state_dir) / "agents" / "rivet" / "decisions.jsonl"


class JsonlDecisionLedger:
    """JSON lines under the state directory, appended under the shared file lock."""

    def __init__(self, state_dir: Path) -> None:
        self.path = ledger_path(state_dir)

    def append(self, records: Sequence[DecisionRecord]) -> None:
        for record in records:
            locked_append_jsonl(self.path, record.to_dict())

    def records(self, repo: str | None = None) -> list[DecisionRecord]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        found: list[DecisionRecord] = []
        for line in lines:
            try:
                record = DecisionRecord.from_dict(json.loads(line))
            except (ValueError, TypeError):
                continue
            if repo is None or record.repo == repo:
                found.append(record)
        return found


def pass_record(
    repo: str,
    decision: str,
    *,
    code: str = "",
    reason: str = "",
    head_sha: str = "",
    decided_at: datetime,
    source_run: str = "",
) -> DecisionRecord:
    """A pass-level record (``stop`` or ``go``), filed under pull request ``PASS``.

    ``head_sha`` says which stop it is where that matters: red main's head, the lock's start.
    """
    return DecisionRecord(
        repo=repo,
        pr=PASS,
        head_sha=head_sha[:64],
        decision=decision,
        reason_code=code,
        decided_at=_iso(decided_at) or "",
        reason=reason[:300],
        status="stopped" if decision == "stop" else "ran",
        source_run=source_run,
        id=uuid.uuid4().hex,
    )


def _append_fresh(store: DecisionStore, repo: str, records: Sequence[DecisionRecord]) -> list[DecisionRecord]:
    """Append ``records`` less those that only repeat the record before them. Returns those appended."""
    latest: dict[tuple[str, int], DecisionRecord] = {}
    for earlier in store.records(repo):
        latest[earlier.key] = earlier
    fresh: list[DecisionRecord] = []
    for record in records:
        if same_hold(latest.get(record.key), record):
            continue
        latest[record.key] = record
        fresh.append(record)
    if fresh:
        store.append(fresh)
    return fresh


def record_pass(
    state_dir: Path,
    repo: str,
    pulls: Iterable[Any] | None,
    result: Any,
    *,
    writer: DecisionStore | None = None,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
    land_method: str = "",
) -> int:
    """Append the decisions of one lander pass. Returns how many pull-request decisions were
    written (the pass's own record is not counted); never raises.

    A pass that stopped (``result.stopped``) and decided nothing is one ``stop`` record; a
    pass that ran is a ``go`` record beside its outcomes. Both are written only on a change.
    """
    try:
        outcomes = list(getattr(result, "outcomes", ()) or ())
        stopped = str(getattr(result, "stopped", "") or "")
        env = os.environ if environ is None else environ
        moment = now or datetime.now(UTC)
        run_id = str(env.get("GITHUB_RUN_ID") or "")
        by_number = {getattr(pull, "number", None): pull for pull in pulls or ()}
        records: list[DecisionRecord] = []
        if stopped and not outcomes:
            records.append(pass_record(repo, "stop", code=stopped, reason=stopped, decided_at=moment, source_run=run_id))
        elif not stopped:
            records.append(pass_record(repo, "go", decided_at=moment, source_run=run_id))
        for outcome in outcomes:
            records.append(
                from_outcome(
                    outcome,
                    repo=repo,
                    pull=by_number.get(getattr(outcome, "number", None)),
                    decided_at=moment,
                    source_run=run_id,
                    land_method=land_method,
                )
            )
        written = _append_fresh(writer or JsonlDecisionLedger(Path(state_dir)), repo, records)
        return sum(1 for record in written if record.pr != PASS)
    except Exception:  # noqa: BLE001 - measuring the lander must never stop it
        _log.warning("decision ledger: this pass was not recorded", exc_info=True)
        return 0


def record_stop(
    state_dir: Path,
    repo: str,
    code: str,
    reason: str = "",
    *,
    head_sha: str = "",
    writer: DecisionStore | None = None,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Append one pass-level stop (``release-lock``, ``main-red``, ``batching``). Never raises."""
    try:
        env = os.environ if environ is None else environ
        record = pass_record(
            repo,
            "stop",
            code=code,
            reason=reason or code,
            head_sha=head_sha,
            decided_at=now or datetime.now(UTC),
            source_run=str(env.get("GITHUB_RUN_ID") or ""),
        )
        return len(_append_fresh(writer or JsonlDecisionLedger(Path(state_dir)), repo, [record]))
    except Exception:  # noqa: BLE001 - measuring the lander must never stop it
        _log.warning("decision ledger: this stop was not recorded", exc_info=True)
        return 0


def records_decisions(run: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap the actor so every caller of it records its pass: the one place decisions are written."""

    @functools.wraps(run)
    def recorded(pulls: Any, *args: Any, **kwargs: Any) -> Any:
        result = run(pulls, *args, **kwargs)
        try:
            state_dir = kwargs.get("state_dir")
            if state_dir is not None:
                record_pass(
                    Path(state_dir),
                    str(kwargs.get("repo") or "local"),
                    pulls,
                    result,
                    land_method=str(getattr(kwargs.get("config"), "land_method", "") or ""),
                )
        except Exception:  # noqa: BLE001 - measuring the lander must never stop it
            _log.warning("decision ledger: this pass was not recorded", exc_info=True)
        return result

    return recorded


_PULL_IN_SUBJECT = (re.compile(r"\(#(\d+)\)\s*$"), re.compile(r"^Merge pull request #(\d+)\b"))


def pull_number_from_subject(subject: str) -> int:
    """The pull request a default-branch commit came from, read from its first line; 0 when unnamed."""
    line = (subject or "").strip().splitlines()[0] if (subject or "").strip() else ""
    for pattern in _PULL_IN_SUBJECT:
        found = pattern.search(line)
        if found:
            return int(found.group(1))
    return 0


def record_revert(store: Any, decision: Any, *, now: datetime | None = None) -> None:
    """Append the record of one revert RIVET made. ``decision`` is the auto-revert's. Never raises."""
    if store is None:
        return
    try:
        checks = ", ".join(getattr(decision, "failing_checks", ()) or ()) or "no check named"
        record = DecisionRecord(
            repo=str(decision.repo),
            pr=pull_number_from_subject(str(getattr(decision, "subject", "") or "")),
            head_sha=str(decision.sha),
            decision="revert",
            reason_code="broke-main",
            decided_at=_iso(now or datetime.now(UTC)) or "",
            reason=f"{getattr(decision, 'workflow', '') or 'a required workflow'} failed: {checks}"[:300],
            status="reverted",
            author=str(getattr(decision, "author", "") or ""),
            source_run=str(getattr(decision, "run_id", "") or ""),
            id=uuid.uuid4().hex,
        )
        store.append([record])
    except Exception:  # noqa: BLE001 - the revert already happened; its record must not undo that
        _log.warning("decision ledger: the revert was not recorded", exc_info=True)


def collect_for_upload(state_dir: Path, out_dir: Path) -> Path | None:
    """Copy this run's records to ``out_dir`` for the artifact upload. None when there are none."""
    source = ledger_path(Path(state_dir))
    try:
        if source.stat().st_size == 0:
            return None
    except OSError:
        return None
    target = Path(out_dir) / ARTIFACT_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return target


def main(argv: Sequence[str] | None = None) -> int:
    """``python -m ...lander.decisions --collect DIR``: the workflow step. It always exits 0."""
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if len(args) != 2 or args[0] != "--collect":
            print("usage: --collect DIR")
            return 0
        from axiom.infra.paths import get_user_state_dir

        copied = collect_for_upload(get_user_state_dir(), Path(args[1]))
        print(f"decision records: {copied}" if copied else "no decision records in this run")
    except Exception as exc:  # noqa: BLE001 - an upload helper never fails the lander
        print(f"decision records not collected: {type(exc).__name__}: {exc}")
    return 0


def _when(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _p90(values: list[float]) -> float:
    """Nearest rank: the smallest value with at least 90% of the values at or below it."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.9 * len(ordered)) - 1)]


def summarize(
    records: Iterable[DecisionRecord],
    *,
    repo: str | None = None,
    since: datetime | None = None,
) -> dict[str, Any]:
    """The numbers from a list of records. Pure: no clock, no file, no forge.

    A pull request counts once per number: its first landing, each reason it was held for,
    one revert. Ready-to-main time uses landings that carry a ready time. The revert rate is
    landings later reverted over landings; a revert of something not seen landing is counted
    in ``reverts`` only.
    """
    chosen = []
    for record in records:
        moment = _when(record.decided_at)
        if repo is not None and record.repo != repo:
            continue
        if since is not None and (moment is None or moment < since):
            continue
        chosen.append((moment, record))
    chosen.sort(key=lambda item: item[0] or datetime.min.replace(tzinfo=UTC))

    lands: dict[tuple[str, int], DecisionRecord] = {}
    reverted: set[tuple[str, int]] = set()
    holds: dict[str, set[tuple[str, int]]] = {}
    counts = {"fix": 0, "rerun": 0, "close": 0}
    for _, record in chosen:
        if record.decision == "land":
            lands.setdefault(record.key, record)
        elif record.decision == "revert":
            reverted.add(record.key)
        elif record.decision == "hold":
            holds.setdefault(record.reason_code or "unknown", set()).add(record.key)
        elif record.decision in counts:
            counts[record.decision] += 1

    seconds = []
    for record in lands.values():
        ready, landed = _when(record.ready_at), _when(record.decided_at)
        if ready is not None and landed is not None and landed >= ready:
            seconds.append((landed - ready).total_seconds())
    reverted_lands = len(reverted & set(lands))
    moments = [moment for moment, _ in chosen if moment is not None]
    by_reason = sorted(holds.items(), key=lambda item: (-len(item[1]), item[0]))
    return {
        "repo": repo,
        "records": len(chosen),
        "window": {
            "first": moments[0].isoformat() if moments else None,
            "last": moments[-1].isoformat() if moments else None,
        },
        "lands": len(lands),
        "time_to_main_seconds": {
            "count": len(seconds),
            "median": float(statistics.median(seconds)) if seconds else None,
            "p90": float(_p90(seconds)) if seconds else None,
        },
        "held_pulls": len(set().union(*holds.values())) if holds else 0,
        "holds_by_reason": {code: len(keys) for code, keys in by_reason},
        "fixes": counts["fix"],
        "reruns": counts["rerun"],
        "closes": counts["close"],
        "reverts": len(reverted),
        "reverted_lands": reverted_lands,
        "revert_rate": (reverted_lands / len(lands)) if lands else None,
    }


def _span(seconds: float | None) -> str:
    if seconds is None:
        return "unknown"
    minutes = int(round(seconds / 60))
    return f"{minutes // 60}h {minutes % 60}m"


def render_numbers(numbers: Mapping[str, Any], *, where: str = "") -> str:
    """The numbers as a few plain lines."""
    name = numbers.get("repo") or "every repository"
    if not numbers.get("records"):
        looked = f" in {where}" if where else ""
        return (
            f"No decisions recorded for {name}{looked}. "
            "The lander writes one each time it lands, holds, fixes or re-runs a pull request."
        )
    window = numbers["window"]
    timing = numbers["time_to_main_seconds"]
    lines = [
        f"Decisions for {name}: {numbers['records']} records, "
        f"{str(window['first'])[:10]} to {str(window['last'])[:10]}",
        f"Landed: {numbers['lands']} pull requests",
    ]
    if timing["count"]:
        lines.append(
            f"Ready to main: median {_span(timing['median'])}, p90 {_span(timing['p90'])} "
            f"({timing['count']} landings with a ready time)"
        )
    else:
        lines.append("Ready to main: no landing with a ready time yet")
    lines.append(f"Held: {numbers['held_pulls']} pull requests")
    lines.extend(f"  {code}: {count}" for code, count in numbers["holds_by_reason"].items())
    lines.append(
        f"Fixes: {numbers['fixes']}; re-runs: {numbers['reruns']}; closed as superseded: {numbers['closes']}"
    )
    if numbers["revert_rate"] is None:
        lines.append(f"Reverts: {numbers['reverts']}")
    else:
        lines.append(
            f"Reverts: {numbers['reverted_lands']} of {numbers['lands']} landed "
            f"({numbers['revert_rate']:.0%})"
        )
    if where:
        lines.append(f"Read from: {where}")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "ARTIFACT_FILE",
    "ARTIFACT_NAME",
    "DECISIONS",
    "SCHEMA",
    "DecisionRecord",
    "DecisionStore",
    "JsonlDecisionLedger",
    "decision_for",
    "from_outcome",
    "collect_for_upload",
    "ledger_path",
    "pull_number_from_subject",
    "BY_PERSON",
    "PASS",
    "REPEATING",
    "pass_record",
    "record_pass",
    "record_revert",
    "record_stop",
    "records_decisions",
    "same_hold",
    "render_numbers",
    "summarize",
]
