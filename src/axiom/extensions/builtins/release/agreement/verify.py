# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""AGREED, NOT_AGREED or UNCERTAIN: did the owner agree in chat to this pull request's work?

The evidence is two files the harness wrote: the prompt log (the hook) and the
session transcript (Claude Code). A record only points at them. Nothing in a pull
request, a tool result, a message from another session or an agent's own account
can create an agreement, and the subject below has no field for such text.

NOT_AGREED means the evidence says no (no record, a forged one, not the owner's
words, a no, a hold since, expired). UNCERTAIN means it cannot be told (the reply
was not a clear yes to named work, the scope grew, an irreversible action was not
named, the transcript is not here). Both wait for the owner's GitHub review.
Only AGREED can skip it, and in shadow mode even that changes nothing.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import affirm, paths, relay_rules, store
from . import transcript as tr

AGREED = "AGREED"
NOT_AGREED = "NOT_AGREED"
UNCERTAIN = "UNCERTAIN"

#: A yes expires after this long, and silence never extends it (issue #2471).
DEFAULT_WINDOW = timedelta(hours=24)
#: A prompt this fresh may not be in the transcript yet (the file is written asynchronously).
TRANSCRIPT_LAG = timedelta(seconds=120)

_NOT_OWNER = {
    tr.TOOL_RESULT: "tool_result",
    tr.PEER: "peer",
    tr.TASK_NOTIFICATION: "task_notification",
    tr.SUMMARY: "summary",
    tr.COMMAND: "command",
    tr.SYSTEM: "system",
    tr.ASSISTANT: "assistant",
    tr.OTHER: "other",
}


@dataclass(frozen=True)
class Subject:
    """A pull request as the lander sees it. No body, no comments: text there is data, never evidence."""

    repo: str
    number: int
    head_sha: str
    head_ref: str = ""
    title: str = ""
    labels: tuple[str, ...] = ()
    files: tuple[str, ...] = ()
    #: When the pull request's first commit was made, or None when unknown (a carry then cannot be shown).
    first_commit_at: datetime | None = None
    #: Each changed file's diff, when it was read: a migration is judged by what it does.
    patches: Mapping[str, str] | None = field(default=None, compare=False)


@dataclass(frozen=True)
class Verdict:
    decision: str
    reasons: tuple[str, ...]
    record_id: str = ""
    uncovered: tuple[str, ...] = ()
    detail: str = ""
    session_id: str = ""
    agreed_at: str = ""
    words: str = ""
    named_actions: tuple[str, ...] = ()
    extras: dict = field(default_factory=dict, compare=False)

    @property
    def skips_review(self) -> str:
        return {AGREED: "yes", NOT_AGREED: "no"}.get(self.decision, "uncertain")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


covered = relay_rules.covered
_BLANKET = relay_rules.BLANKET
_is_blanket = relay_rules.is_blanket


def detect_actions(subject: Subject) -> tuple[str, ...]:
    """Irreversible actions the pull request itself shows, by the runner's own rules."""
    return relay_rules.detect_classes(
        title=subject.title,
        head_ref=subject.head_ref,
        labels=subject.labels,
        files=subject.files,
        patches=subject.patches,
    )


# --- the check ---------------------------------------------------------------


def _inside(path: Path, root: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False


def _find_turn(turns: list[tr.Turn], entry: store.PromptEntry) -> int | None:
    if entry.prompt_id:
        # The harness gave the row the hook's own id. Matching by text over a whole transcript is
        # the slow path, for a row that carries none.
        mine = [i for i, turn in enumerate(turns) if turn.prompt_id == entry.prompt_id]
        found = _match([turns[i] for i in mine], entry)
        if found is not None:
            return mine[found]
    return _match(turns, entry)


def _match(turns: list[tr.Turn], entry: store.PromptEntry) -> int | None:
    wanted = _norm(entry.prompt)
    best: tuple[tuple[int, float], int] | None = None
    for position, turn in enumerate(turns):
        if turn.kind == tr.ASSISTANT:
            continue
        if turn.session_id and entry.session_id and turn.session_id != entry.session_id:
            continue
        by_id = bool(entry.prompt_id) and turn.prompt_id == entry.prompt_id
        texts = {_norm(turn.text), _norm(turn.searchable)}
        same = wanted in texts or (by_id and any(t and (wanted in t or t in wanted) for t in texts))
        if not same:
            continue
        gap = abs((turn.time - entry.time).total_seconds()) if turn.time else 1e9
        rank = (0 if by_id else 1, gap)
        if best is None or rank < best[0]:
            best = (rank, position)
    return None if best is None else best[1]


def _mentions_pull(turns: list[tr.Turn], subject: Subject) -> bool:
    """The session worked on this pull request: its branch, its link, or its number in a session
    that also names the repository (the same number exists in every repository)."""
    link = f"{subject.repo}/pull/{subject.number}".lower()
    number = re.compile(rf"\b(?:PR|pull request|pull)\s*#?{subject.number}\b", re.I)
    numbered = repo_named = False
    for turn in turns:
        text = turn.searchable
        lowered = text.lower()
        if re.search(re.escape(link) + r"\b", lowered) or (
            subject.head_ref and subject.head_ref in text
        ):
            return True
        numbered = numbered or bool(number.search(text))
        repo_named = repo_named or subject.repo.lower() in lowered
    return numbered and repo_named


def _scope_heard(record: store.Record, proposal: str) -> bool:
    scope = [p for p in record.paths if p.strip() not in _BLANKET]
    return bool(scope) and all(p.strip() in proposal for p in scope)


def _carry_work_matches(record: store.Record, subject: Subject, proposal: str) -> bool:
    if subject.head_ref and subject.head_ref.lower() in proposal.lower():
        return True
    tickets = re.findall(r"#\d{2,}", record.work)
    cited = f"{subject.title} {subject.head_ref}"
    if tickets and all(t in cited for t in tickets):
        return True
    return _scope_heard(record, proposal)


def _pointer_cites(record: store.Record, projects_root: Path, yes_time: datetime) -> str:
    """Empty when the handoff pointer is a real message or note that cites the record; otherwise the reason."""
    handoff = record.handoff or {}
    kind, ref = str(handoff.get("kind", "")), str(handoff.get("ref", ""))
    target = Path(ref) if ref else None
    if target is None or not _inside(target, projects_root) or not target.is_file():
        return "handoff_pointer_not_found"
    if kind == "cross-session-message":
        try:
            turns = tr.read_transcript(target)
        except OSError:
            return "handoff_pointer_not_found"
        for turn in turns:
            if (
                turn.kind == tr.PEER
                and record.id in turn.text
                and (turn.time is None or turn.time >= yes_time)
            ):
                return ""
        return "handoff_pointer_does_not_cite_the_record"
    if kind == "memory":
        try:
            stamp = datetime.fromtimestamp(target.stat().st_mtime, UTC)
            if (
                record.id in target.read_text(encoding="utf-8", errors="replace")
                and stamp >= yes_time
            ):
                return ""
        except OSError:
            return "handoff_pointer_not_found"
        return "handoff_pointer_does_not_cite_the_record"
    return "handoff_pointer_kind_unknown"


def _names_another_repo(proposal: str, subject: Subject) -> bool:
    """The message links this number in some other repository, and not in this one."""
    links = {
        name.lower()
        for name, number in re.findall(r"([\w.-]+/[\w.-]+)/pull/(\d+)", proposal)
        if int(number) == subject.number
    }
    return bool(links) and subject.repo.lower() not in links


@functools.lru_cache(maxsize=4)
def _read(path: str, _size: int, _changed: int) -> list[tr.Turn]:
    return tr.read_transcript(path)


def _turns(path: Path) -> list[tr.Turn]:
    """The transcript's rows. A sweep asks about one session many times, and they are large."""
    stat = path.stat()
    return _read(str(path), stat.st_size, stat.st_mtime_ns)


def _decide(reasons: list[str], hard_no: set[str]) -> str:
    if any(r.split(":")[0] in hard_no or r in hard_no for r in reasons):
        return NOT_AGREED
    return UNCERTAIN if reasons else AGREED


_NO_REASONS = {
    "no_record",
    "message_not_logged",
    "message_hash_mismatch",
    "message_not_in_transcript",
    "owner_said_no",
    "voided_by_later_message",
    "expired",
    "record_predates_message",
    "not_owner_prompt",
}


def _check(
    record: store.Record,
    subject: Subject,
    *,
    log: store.PromptLog,
    projects_root: Path,
    now: datetime,
    window: timedelta,
    extra_prompts: tuple[store.PromptEntry, ...],
) -> Verdict:
    entry = log.find(record.message_id)
    if entry is None:
        return Verdict(
            NOT_AGREED,
            ("message_not_logged",),
            record.id,
            detail="the cited message is not in the prompt log",
        )
    if not log.intact:
        return Verdict(
            UNCERTAIN,
            ("prompt_log_chain_broken",),
            record.id,
            detail="the prompt log was edited after it was written",
        )
    if store.sha(entry.prompt) != record.message_sha:
        return Verdict(
            NOT_AGREED,
            ("message_hash_mismatch",),
            record.id,
            detail="the record does not match the logged message",
        )
    if entry.truncated:
        return Verdict(
            UNCERTAIN, ("message_truncated",), record.id, detail="the logged message was cut short"
        )

    transcript_path = Path(entry.transcript_path) if entry.transcript_path else None
    if transcript_path is None or not _inside(transcript_path, projects_root):
        return Verdict(
            UNCERTAIN,
            ("transcript_not_local",),
            record.id,
            detail="the session is not one of this machine's local transcripts",
        )
    if not transcript_path.is_file():
        return Verdict(
            UNCERTAIN,
            ("transcript_not_found",),
            record.id,
            detail="the session transcript cannot be found",
        )
    try:
        turns = _turns(transcript_path)
    except OSError:
        return Verdict(
            UNCERTAIN,
            ("transcript_not_found",),
            record.id,
            detail="the session transcript cannot be read",
        )

    position = _find_turn(turns, entry)
    if position is None:
        if now - entry.time < TRANSCRIPT_LAG:
            return Verdict(
                UNCERTAIN,
                ("transcript_may_lag",),
                record.id,
                detail="the message is too new to be in the transcript yet",
            )
        return Verdict(
            NOT_AGREED,
            ("message_not_in_transcript",),
            record.id,
            detail="no such message in the session transcript",
        )
    turn = turns[position]
    if turn.kind != tr.OWNER:
        name = _NOT_OWNER.get(turn.kind, "other")
        return Verdict(
            NOT_AGREED,
            (f"not_owner_prompt:{name}",),
            record.id,
            detail=f"the cited message is a {name.replace('_', ' ')}, not something the owner typed",
        )

    yes_time = turn.time or entry.time
    reasons: list[str] = []
    detail: list[str] = []

    created = tr.parse_time(record.created_at)
    if created is None or created < yes_time:
        reasons.append("record_predates_message")
    if now - yes_time > window:
        reasons.append("expired")
        detail.append(f"the yes is older than {int(window.total_seconds() // 3600)} hours")

    if turn.raw.get("promptSource") == "suggestion_accepted":
        # The harness offered the words and a key press took them: a model wrote this, not the owner.
        reasons.append("suggested_words")
        detail.append("the message was a suggestion the owner accepted, not words they typed")
    said, orders_it = affirm.agreeing_words(entry.prompt, repo=subject.repo, pr=subject.number)
    if not said:
        if affirm.reading(entry.prompt) == affirm.HOLD:
            reasons.append("owner_said_no")
        else:
            reasons.append("not_affirmative")
            detail.append("the reply is not a clear yes")

    proposal = ""
    for earlier in reversed(turns[:position]):
        if earlier.kind == tr.ASSISTANT and earlier.text.strip():
            proposal = earlier.text
            break
        if earlier.kind in (tr.OWNER, tr.COMMAND):
            break
    focus = affirm.asked(proposal, said) if proposal else ""
    first_commit = subject.first_commit_at
    there_already = first_commit is not None and first_commit <= yes_time
    if orders_it:
        pass  # the owner named the pull request; there is no question to find
    elif not proposal:
        reasons.append("no_assistant_proposal")
        detail.append("no assistant message just before the yes")
    elif not focus:
        reasons.append("question_was_not_about_the_work")
        detail.append("the message the owner answered did not end in one question about this work")
    elif there_already and not affirm.asks_landing(focus, said):
        reasons.append("landing_was_not_asked")
        detail.append("the owner was not asked to land it")
    elif affirm.other_pulls(focus, work=record.work, pr=subject.number):
        reasons.append("more_than_one_pull_request_named")
        detail.append("the question named more than one pull request")
    elif not affirm.names_work(
        focus, work=record.work, pr=subject.number, branch=subject.head_ref
    ) or _names_another_repo(proposal, subject):
        reasons.append("assistant_did_not_name_the_work")
        detail.append("the message the owner answered did not name the work")

    owner_words = said or affirm.owner_words(entry.prompt)
    uncovered: tuple[str, ...] = ()
    if _is_blanket(record.paths):
        reasons.append("scope_is_blanket")
        detail.append("the record names no specific scope")
    elif not subject.files:
        reasons.append("files_unknown")
    else:
        uncovered = tuple(sorted(f for f in subject.files if not covered(f, record.paths)))
        if uncovered:
            reasons.append("paths_outside_scope")
            detail.append("paths outside what was agreed: " + ", ".join(uncovered))

    needed = tuple(sorted(set(detect_actions(subject)) | set(record.actions)))
    for action in needed:
        named = affirm.names_action(owner_words, action) or (
            not orders_it and affirm.asks_action(focus, action)
        )
        if action not in record.actions or not named:
            reasons.append(f"irreversible_action_not_named:{action}")
            detail.append(
                f"the owner was not asked about the irreversible step: {action.replace('_', ' ')}"
            )

    work_terms = tuple(affirm.content_words(record.work))
    for later in (*log.entries, *extra_prompts):
        if later.id == entry.id or later.time <= yes_time or later.time > now:
            continue
        if affirm.is_hold(
            later.prompt, pr=subject.number, branch=subject.head_ref, work_terms=work_terms
        ):
            reasons.append("voided_by_later_message")
            detail.append(
                f'a later message in session {later.session_id[:8]} says "{_norm(affirm.owner_words(later.prompt))[:60]}"'
            )
            break

    carried = not _mentions_pull(turns, subject)
    if carried:
        reasons_before = len(reasons)
        if not record.handoff:
            reasons.append("carry_needs_handoff_pointer")
        else:
            problem = _pointer_cites(record, projects_root, yes_time)
            if problem:
                reasons.append(problem)
        first = subject.first_commit_at
        if first is None:
            reasons.append("first_commit_time_unknown")
        elif first < yes_time:
            reasons.append("pull_request_predates_the_yes")
        elif first > yes_time + window:
            reasons.append("pull_request_started_after_the_window")
        if proposal and not _carry_work_matches(record, subject, proposal):
            reasons.append("carry_work_not_matched")
        if len(reasons) > reasons_before:
            detail.append("another session opened this pull request and the carry is not shown")
        else:
            reasons.append("carried_from_session")

    soft = [r for r in reasons if r != "carried_from_session"]
    decision = _decide(soft, _NO_REASONS)
    if decision == AGREED:
        sentence = (
            f'agreed in session {entry.session_id} at {yes_time.isoformat()}: "{owner_words}"'
        )
    else:
        sentence = "; ".join(detail) or ", ".join(soft)
    return Verdict(
        decision,
        tuple(reasons),
        record.id,
        uncovered=uncovered,
        detail=sentence,
        session_id=entry.session_id,
        agreed_at=yes_time.isoformat(),
        words=owner_words,
        named_actions=needed,
    )


def check_record(
    record: store.Record,
    subject: Subject,
    *,
    state_dir: Path | str | None = None,
    projects_root: Path | str | None = None,
    now: datetime | None = None,
    window: timedelta = DEFAULT_WINDOW,
) -> Verdict:
    """The verdict on one record, written down or not. ``verify`` judges those on disk."""
    return _check(
        record,
        subject,
        log=store.read_prompts(state_dir),
        projects_root=Path(projects_root) if projects_root else paths.default_projects_root(),
        now=(now or datetime.now(UTC)).astimezone(UTC),
        window=window,
        extra_prompts=(),
    )


_ORDER = {AGREED: 0, UNCERTAIN: 1, NOT_AGREED: 2}


def verify(
    subject: Subject,
    *,
    state_dir: Path | str | None = None,
    projects_root: Path | str | None = None,
    now: datetime | None = None,
    window: timedelta = DEFAULT_WINDOW,
    extra_prompts: tuple[store.PromptEntry, ...] = (),
) -> Verdict:
    """The verdict for one pull request. The best record wins, and nothing else is read."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    root = Path(projects_root) if projects_root else paths.default_projects_root()
    records = [
        r
        for r in store.read_records(state_dir)
        if r.repo == subject.repo and r.pr == subject.number
    ]
    if not records:
        return Verdict(
            NOT_AGREED, ("no_record",), detail="no agreement record for this pull request"
        )
    log = store.read_prompts(state_dir)
    verdicts = [
        _check(
            r,
            subject,
            log=log,
            projects_root=root,
            now=moment,
            window=window,
            extra_prompts=extra_prompts,
        )
        for r in sorted(records, key=lambda r: r.created_at, reverse=True)
    ]
    return min(verdicts, key=lambda v: _ORDER[v.decision])
