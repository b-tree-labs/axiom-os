# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The local half of an approval relayed from chat (#2984): find the yes, check it, post it.

No model takes part. For one pull request this reads the owner's logged messages, asks the
verifier whether one of them agrees to this work, and builds the comment ``relay_rules``
describes. Before posting it runs the runner's own check on that comment, so nothing is posted
that the runner would refuse. What happens then is the repository's ``[chat_approval] mode``,
read from its default branch: ``off`` does nothing, ``shadow`` records a row, ``live`` posts.

A later "hold" from the owner voids the record, and the next pass posts a withdrawal.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import subprocess
import tomllib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from . import affirm, paths, relay_rules, shadow, store
from .transcript import parse_time
from .verify import AGREED, NOT_AGREED, Subject, Verdict, check_record, detect_actions, verify

CONFIG_PATH = ".axiom/release-lander.toml"
#: At most this many of the owner's messages are checked for one pull request.
MAX_CANDIDATES = 40
_BASE_MERGE = re.compile(r"^Merge (?:remote-tracking )?branch '[^']+' into ", re.IGNORECASE)

Run = Callable[[list[str]], str]


def gh(args: list[str]) -> str:
    return subprocess.run(
        ["gh", *args], capture_output=True, text=True, timeout=60, check=True
    ).stdout


def _lines(run: Run, path: str) -> list[dict]:
    out = run(["api", path, "--paginate", "--jq", ".[]"])
    return [json.loads(line) for line in out.splitlines() if line.strip()]


@dataclass(frozen=True)
class Repo:
    """What one repository says about relays, from its default branch and not from a checkout."""

    name: str
    private: bool
    login: str
    approvers: tuple[str, ...]
    rules: relay_rules.Policy


def read_repo(repo: str, run: Run = gh) -> Repo:
    about = json.loads(run(["api", f"repos/{repo}"]))
    text = run(
        [
            "api",
            f"repos/{repo}/contents/{CONFIG_PATH}?ref={about['default_branch']}",
            "-H",
            "Accept: application/vnd.github.raw",
        ]
    )
    config = tomllib.loads(text)
    named = [str(name) for name in (config.get("raci") or {}).get("approvers") or ()]
    # The shared action also counts its owner, whose default is [reminders] assignee.
    named += re.split(r"[,\s]+", str((config.get("reminders") or {}).get("assignee") or ""))
    return Repo(
        name=repo,
        private=bool(about.get("private")),
        login=run(["api", "user", "--jq", ".login"]).strip(),
        approvers=tuple(dict.fromkeys(n.removeprefix("@").partition(":")[0] for n in named if n)),
        rules=relay_rules.policy(config),
    )


@dataclass(frozen=True)
class Facts:
    pull: relay_rules.Pull
    subject: Subject
    comments: tuple[Mapping[str, object], ...]
    commits: tuple[Mapping[str, object], ...]
    open: bool
    draft: bool
    base: str
    reviewers: tuple[str, ...]


def read_facts(repo: str, number: int, run: Run = gh) -> Facts:
    fields = f"{relay_rules.VIEW_FIELDS},state,isDraft,baseRefName,reviewRequests"
    row = json.loads(run(["pr", "view", str(number), "--repo", repo, "--json", fields]))
    pull = relay_rules.read_pull(
        repo, number, row, _lines(run, f"repos/{repo}/pulls/{number}/files?per_page=100")
    )
    commits = tuple(item for item in row.get("commits") or () if isinstance(item, Mapping))
    subject = Subject(
        repo=repo,
        number=number,
        head_sha=pull.head,
        head_ref=pull.head_ref,
        title=pull.title,
        labels=pull.labels,
        files=pull.files or (),
        first_commit_at=parse_time(commits[0].get("committedDate")) if commits else None,
        patches=pull.patches,
    )
    return Facts(
        pull=pull,
        subject=subject,
        comments=tuple(row.get("comments") or ()),
        commits=commits,
        open=str(row.get("state") or "") == "OPEN",
        draft=bool(row.get("isDraft")),
        base=str(row.get("baseRefName") or ""),
        reviewers=tuple(
            str(item["login"]) for item in row.get("reviewRequests") or () if item.get("login")
        ),
    )


# --- finding the yes ---------------------------------------------------------------


def _seen_at(facts: Facts, said: datetime, run: Run) -> tuple[str, tuple[str, ...]]:
    """The commit and the files that existed when the owner said yes.

    A pull request that already had commits was agreed to as it stood: what was pushed between
    the yes and this pass is not part of the scope, and the runner then judges it as drift. One
    whose first commit came after the yes is the work the owner asked for, as it is now.
    """
    before = [
        item for item in facts.commits if (parse_time(item.get("committedDate")) or said) <= said
    ]
    after = [
        item for item in facts.commits[len(before) :]
        if not _BASE_MERGE.match(str(item.get("messageHeadline") or ""))
    ]  # fmt: skip
    if not before or not after:
        return facts.pull.head, tuple(sorted(set(facts.pull.files or ())))
    head = str(before[-1].get("oid") or "")
    seen = json.loads(run(["api", f"repos/{facts.pull.repo}/compare/{facts.base}...{head}"]))
    files = [item for item in seen.get("files") or () if isinstance(item, Mapping)]
    if not files or len(files) >= 300:  # the forge lists at most 300 here
        return head, ()
    names = {
        str(item[key])
        for item in files
        for key in ("filename", "previous_filename")
        if item.get(key)
    }
    return head, tuple(sorted(names))


def candidates(
    state_dir, repo: str, number: int, now: datetime, window: timedelta
) -> list[store.PromptEntry]:
    """The owner's logged messages that could agree to this pull request, newest first."""
    log = store.read_prompts(state_dir)
    if not log.intact:
        return []
    found = [
        entry
        for entry in reversed(log.entries)
        if entry.shape == "plain"
        and timedelta(0) <= now - entry.time <= window
        and affirm.agreeing_words(entry.prompt, repo=repo, pr=number)[0]
    ]
    return found[:MAX_CANDIDATES]


def find(
    facts: Facts,
    *,
    state_dir=None,
    projects_root=None,
    now: datetime | None = None,
    window: timedelta = timedelta(hours=relay_rules.DEFAULT_HOURS),
    run: Run = gh,
    save: bool = True,
) -> tuple[Verdict, store.Record | None]:
    """The agreement that covers this pull request, recorded if it was not yet.

    A record already made is used first. Otherwise each recent yes is checked in turn, and the
    first the verifier accepts is recorded. The irreversible steps on the record are only those
    the owner's words, or the question they answered, named.
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    # An existing record is judged on its own scope: the runner's check is the one that asks
    # whether the files changed since still fit it.
    verdict = verify(
        facts.subject, state_dir=state_dir, projects_root=projects_root, now=moment, window=window
    )
    if verdict.decision == AGREED:
        return verdict, next(r for r in store.read_records(state_dir) if r.id == verdict.record_id)
    best = verdict
    steps = (*relay_rules.CLASSES, relay_rules.WAIVE_REVIEW)
    for entry in candidates(state_dir, facts.pull.repo, facts.pull.number, moment, window):
        head, scope = _seen_at(facts, entry.time, run)
        subject = replace(facts.subject, head_sha=head, files=scope)
        draft = store.Record(
            id="candidate", repo=facts.pull.repo, pr=facts.pull.number, head_sha=head,
            work=facts.pull.title, paths=scope, actions=(), message_id=entry.id,
            message_sha=entry.prompt_sha, session_id=entry.session_id, created_at=moment.isoformat(),
        )  # fmt: skip
        check = lambda record, on=subject: check_record(  # noqa: E731
            record, on, state_dir=state_dir, projects_root=projects_root, now=moment, window=window
        )
        # Every step is claimed at once; the verifier says which of them nobody named.
        reasons = check(replace(draft, actions=steps)).reasons
        actions = [step for step in steps if f"irreversible_action_not_named:{step}" not in reasons]
        wanted = {*detect_actions(subject), relay_rules.WAIVE_REVIEW}
        draft = replace(draft, actions=tuple(sorted(set(actions) & wanted)))
        seen = check(draft)
        if seen.decision != AGREED:
            if best.reasons == ("no_record",):
                best = seen
            continue
        if save:
            draft = store.create_record(
                state_dir, message_id=entry.id, repo=draft.repo, pr=draft.pr, head_sha=head,
                work=draft.work, paths=draft.paths, actions=draft.actions, now=moment,
            )  # fmt: skip
        return replace(seen, record_id=draft.id), draft
    return best, None


# --- the comment ---------------------------------------------------------------------


def build(verdict: Verdict, record: store.Record, repo: Repo, *, signer=None) -> dict:
    """The payload. The owner's words go in only for a private repository."""
    said = parse_time(verdict.agreed_at)
    payload: dict[str, object] = {
        "v": 1,
        "repo": record.repo,
        "pr": record.pr,
        "head": record.head_sha,
        "at": said.isoformat(timespec="seconds"),
        "expires": (said + timedelta(hours=repo.rules.expires_hours)).isoformat(timespec="seconds"),
        "scope": list(record.paths),
        "actions": list(record.actions),
        "session": verdict.session_id,
        "record": record.id,
    }
    if repo.private and repo.rules.quote == "auto":
        payload["quote"] = relay_rules.clean_quote(verdict.words)
    if repo.rules.keys:
        if signer is None:
            from axiom.vega.identity.node_key import node_signer

            signer = node_signer()
        payload["key_id"] = signer.key_id
        payload["sig"] = base64.b64encode(signer.sign(relay_rules.signed_bytes(payload))).decode()
    return payload


def _verify_signature(public: bytes, message: bytes, signature: bytes) -> bool:
    from axiom.vega.identity.keypair import verify as good

    return good(public, message, signature)


def relays_path(state_dir=None) -> Path:
    return paths.agreement_dir(state_dir) / "relays.jsonl"


def asks_path(state_dir=None) -> Path:
    return paths.agreement_dir(state_dir) / "asks.jsonl"


def _read(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            rows.append(json.loads(raw))
        except ValueError:
            continue
    return rows


def read_relays(state_dir=None, repo: str | None = None) -> list[dict]:
    return [row for row in _read(relays_path(state_dir)) if repo is None or row.get("repo") == repo]


def _append(path: Path, row: dict) -> None:
    store.append_line(path, json.dumps(row, sort_keys=True))


@dataclass(frozen=True)
class Done:
    """What a pass did for one pull request."""

    number: int
    #: ``posted``, ``already``, ``shadow``, ``withdrawn``, ``off`` or ``refused``.
    status: str
    why: str = ""
    record: str = ""
    decision: str = ""


def relay(
    repo: Repo,
    number: int,
    *,
    state_dir=None,
    projects_root=None,
    now: datetime | None = None,
    run: Run = gh,
    post: bool = True,
    signer=None,
) -> Done:
    """Relay the owner's yes to one pull request, or say why there is nothing to relay."""
    if repo.rules.mode == "off":
        return Done(number, "off", f"[chat_approval] is off in {repo.name}")
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    facts = read_facts(repo.name, number, run)
    if not facts.open or facts.draft:
        return Done(number, "refused", "it is a draft" if facts.open else "it is not open")
    window = timedelta(hours=repo.rules.expires_hours)
    verdict, record = find(
        facts, state_dir=state_dir, projects_root=projects_root, now=moment, window=window, run=run
    )
    why = verdict.detail
    body = ""
    if record is not None:
        live = replace(repo.rules, mode="live")
        judge = lambda comments: relay_rules.check(  # noqa: E731
            comments,
            facts.pull,
            rules=live,
            approvers=repo.approvers,
            now=moment,
            verify=_verify_signature,
        )
        if judge(facts.comments).ok:
            return Done(
                number, "already", "the pull request carries it", record.id, verdict.decision
            )
        try:
            body = relay_rules.render(build(verdict, record, repo, signer=signer))
        except (ValueError, RuntimeError) as exc:
            why = str(exc)
        else:
            # The runner's own rules, on the comment about to be posted, beside those there now.
            mine = {"author": {"login": repo.login}, "createdAt": moment.isoformat(), "body": body}
            seen = judge([*facts.comments, mine])
            why, body = seen.why_not, body if seen.ok else ""
    would = bool(body)
    posting = would and post and repo.rules.mode == "live"
    if posting:
        run(["pr", "comment", str(number), "--repo", repo.name, "--body", body])
        _append(
            relays_path(state_dir),
            {
                "kind": "relayed", "time": moment.isoformat(), "repo": repo.name, "pr": number,
                "head": record.head_sha, "record": record.id, "session": verdict.session_id,
                "at": verdict.agreed_at, "actions": list(record.actions),
                "words": relay_rules.clean_quote(verdict.words),
            },
        )  # fmt: skip
    shadow.record(
        facts.subject, verdict, moment, state_dir,
        relay="posted" if posting else "would post" if would else "refused",
        relay_why=why,
    )  # fmt: skip
    if would:
        return Done(number, "posted" if posting else "shadow", "", record.id, verdict.decision)
    return Done(number, "refused", why, record.id if record else "", verdict.decision)


def withdraw_voided(
    repo: Repo, *, state_dir=None, projects_root=None, now: datetime | None = None, run: Run = gh
) -> list[Done]:
    """Take back each relay whose yes the owner has since taken back in chat."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    window = timedelta(hours=repo.rules.expires_hours)
    rows = read_relays(state_dir, repo.name)
    gone = {row.get("record") for row in rows if row.get("kind") == "withdrawn"}
    records = {record.id: record for record in store.read_records(state_dir)}
    done = []
    for row in rows:
        record = records.get(str(row.get("record")))
        said = parse_time(row.get("at"))
        if (
            row.get("kind") != "relayed"
            or record is None
            or record.id in gone
            or said is None
            or moment - said > window
        ):
            continue
        subject = Subject(
            repo.name, record.pr, record.head_sha, title=record.work, files=record.paths
        )
        seen = check_record(
            record,
            subject,
            state_dir=state_dir,
            projects_root=projects_root,
            now=moment,
            window=window,
        )
        if seen.decision != NOT_AGREED or "voided_by_later_message" not in seen.reasons:
            continue
        body = relay_rules.render_withdrawal(
            record=record.id, pr=record.pr, why="the owner said to hold in a later chat message"
        )
        run(["pr", "comment", str(record.pr), "--repo", repo.name, "--body", body])
        _append(
            relays_path(state_dir),
            {
                "kind": "withdrawn",
                "time": moment.isoformat(),
                "repo": repo.name,
                "pr": record.pr,
                "record": record.id,
            },
        )
        gone.add(record.id)
        done.append(Done(record.pr, "withdrawn", "a later message holds it", record.id))
    return done


def sweep(
    name: str,
    numbers: Iterable[int],
    *,
    state_dir=None,
    projects_root=None,
    now: datetime | None = None,
    run: Run = gh,
    post: bool = True,
) -> list[Done]:
    """One pass over held pull requests. With nothing the owner said to act on, no forge call."""
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    longest = timedelta(hours=relay_rules.MAX_HOURS)
    live = [n for n in numbers if candidates(state_dir, name, n, moment, longest)]
    posted = [
        row
        for row in read_relays(state_dir, name)
        if (parse_time(row.get("at")) or moment) >= moment - longest
    ]
    if not live and not posted:
        return []
    repo = read_repo(name, run)
    if repo.rules.mode == "off":
        return []
    common = {"state_dir": state_dir, "projects_root": projects_root, "now": moment, "run": run}
    done = withdraw_voided(repo, **common) if post and repo.rules.mode == "live" else []
    for number in live:
        try:
            done.append(relay(repo, number, post=post, **common))
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
            done.append(Done(number, "refused", f"could not be read: {type(exc).__name__}"))
    return done


# --- asking once ---------------------------------------------------------------------


@dataclass(frozen=True)
class Ask:
    number: int
    #: The one question whose yes settles it. Empty when no yes in chat can.
    question: str
    why: str


def ask_for(facts: Facts, repo: Repo) -> Ask:
    """The question to put to the owner in chat, naming every step a yes would have to name."""
    number = facts.pull.number
    if facts.pull.review_decision.upper() == "CHANGES_REQUESTED":
        return Ask(number, "", "a reviewer asked for changes; the author answers them on GitHub")
    if facts.pull.review_decision.upper() == "REVIEW_REQUIRED":
        return Ask(
            number,
            "",
            "the branch's own rules require another person's review on GitHub. No yes in chat "
            "replaces it: ask a different person with write access, or change the rule",
        )
    steps = detect_actions(facts.subject)
    kept = [step for step in steps if step in repo.rules.owner_only]
    if kept:
        return Ask(
            number,
            "",
            f"this repository wants the owner's own approval on GitHub for {relay_rules.named(kept)}",
        )
    # The title goes in its own sentence, so nothing in it can change what the question asks.
    title = relay_rules.clean_quote(facts.pull.title).replace("?", "").rstrip(". ")
    question = f"{title}. Shall RIVET land https://github.com/{repo.name}/pull/{number}"
    if steps:
        question += f", including {relay_rules.named(steps).replace(' or ', ' / ')}"
    others = [name for name in facts.reviewers if name.lower() != repo.login.lower()]
    if others:
        question += f", without waiting for {', '.join(others)} to review it"
    return Ask(number, question + "?", "a yes in chat settles it")


def asks(
    repo: Repo, numbers: Iterable[int], *, state_dir=None, run: Run = gh, again: bool = False
) -> list[Ask]:
    """What to ask the owner in chat, each question once. The same question is not repeated."""
    told = {(row.get("repo"), row.get("pr"), row.get("ask")) for row in _read(asks_path(state_dir))}
    out = []
    for number in numbers:
        facts = read_facts(repo.name, number, run)
        if not facts.open or facts.draft:
            continue
        ask = ask_for(facts, repo)
        key = hashlib.sha256(f"{ask.question}|{ask.why}".encode()).hexdigest()[:12]
        if (repo.name, number, key) in told and not again:
            continue
        _append(
            asks_path(state_dir),
            {"repo": repo.name, "pr": number, "ask": key, "time": datetime.now(UTC).isoformat()},
        )
        out.append(ask)
    return out


# --- the report ----------------------------------------------------------------------


def listing(
    name: str, *, days: int = 14, state_dir=None, run: Run = gh, now: datetime | None = None
) -> list[dict]:
    """Every relayed approval on the repository's pull requests, read from GitHub.

    It reads the comments there and not only this machine's log, so a relay this machine did
    not post is listed too, and says so: the owner can see one they never gave.
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    since = (moment - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    comments = _lines(run, f"repos/{name}/issues/comments?since={since}&per_page=100")
    mine = {
        str(row.get("record"))
        for row in read_relays(state_dir, name)
        if row.get("kind") == "relayed"
    }
    taken_back = {
        str(data.get("record"))
        for data in (
            relay_rules.withdrawal_payload(str(item.get("body") or "")) for item in comments
        )
        if data
    }
    rows, pulls = [], {}
    for item in comments:
        body = str(item.get("body") or "")
        if not relay_rules.is_relay_comment(body):
            continue
        number = int(str(item.get("issue_url") or "0").rsplit("/", 1)[-1])
        if number not in pulls:
            pulls[number] = json.loads(
                run(["pr", "view", str(number), "--repo", name, "--json", "state,mergedAt,title"])
            )
        data = relay_rules.relay_payload(body) or {}
        record = str(data.get("record") or "")
        rows.append(
            {
                "repo": name,
                "pr": number,
                "title": str(pulls[number].get("title") or ""),
                "state": str(pulls[number].get("state") or "").lower(),
                "landed_at": pulls[number].get("mergedAt") or "",
                "posted_by": str((item.get("user") or {}).get("login") or ""),
                "posted_at": str(item.get("created_at") or ""),
                "edited": item.get("updated_at") != item.get("created_at"),
                "session": str(data.get("session") or ""),
                "said_at": str(data.get("at") or ""),
                "head": str(data.get("head") or ""),
                "record": record,
                "steps": [str(step) for step in data.get("actions") or ()],
                "withdrawn": record in taken_back,
                "from_this_machine": record in mine,
            }
        )
    return rows
