# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The agreement commands: ``agree``, ``record``, ``prompts``, ``verify``, ``relay``, ``asks``,
``relays``, ``replay`` and ``hook``.

Reached as ``axi release agree`` and ``axi release agreement <verb>``, and as
``python -m axiom.extensions.builtins.release.agreement <verb>`` (the hook's fast path).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta

from . import hook, relay, shadow, store
from .affirm import ACTION_WORDS, HOLD, YES, reading
from .verify import Subject, verify


def _brand_cli() -> str:
    """The command the operator actually typed (a product's CLI name brands the command)."""
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name
    except Exception:  # noqa: BLE001
        return "axi"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=f"{_brand_cli()} release agreement")
    sub = parser.add_subparsers(dest="verb", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--state-dir", dest="state_dir", default=None, help="state folder (default: ~/.axi)"
    )
    common.add_argument("--format", dest="format", choices=("text", "json"), default="text")

    sub.add_parser("hook", help="UserPromptSubmit hook: log the prompt on stdin. Silent, exit 0.")

    agree = sub.add_parser(
        "agree",
        parents=[common],
        help="Record that the owner agreed, citing a logged prompt by id.",
    )
    agree.add_argument("--repo", required=True, help="owner/name")
    agree.add_argument("--pr", type=int, required=True)
    agree.add_argument("--head", required=True, help="the head sha being agreed to")
    agree.add_argument("--message", required=True, help="id of the logged prompt (see: prompts)")
    agree.add_argument(
        "--work", required=True, help="the work, in words the assistant said to the owner"
    )
    agree.add_argument(
        "--paths", required=True, help="comma-separated paths or prefixes the work covers"
    )
    agree.add_argument(
        "--action",
        dest="actions",
        action="append",
        default=[],
        help="an irreversible step the owner agreed to by name ("
        + ", ".join(ACTION_WORDS)
        + "); repeatable",
    )
    agree.add_argument(
        "--handoff-kind",
        dest="handoff_kind",
        choices=("cross-session-message", "memory"),
        default=None,
    )
    agree.add_argument(
        "--handoff-ref",
        dest="handoff_ref",
        default=None,
        help="path of the message transcript or memory file",
    )

    prompts = sub.add_parser(
        "prompts", parents=[common], help="List recent logged prompts with their ids."
    )
    prompts.add_argument("--last", type=int, default=10)
    prompts.add_argument("--session", default=None)

    check = sub.add_parser(
        "verify", parents=[common], help="What the verifier says about one pull request."
    )
    check.add_argument("--repo", required=True)
    check.add_argument("--pr", type=int, required=True)
    check.add_argument("--head", default="", help="head sha (default: read from GitHub)")
    check.add_argument("--head-ref", dest="head_ref", default="")
    check.add_argument("--title", default="")
    check.add_argument(
        "--files", default="", help="comma-separated changed paths (default: read from GitHub)"
    )
    check.add_argument(
        "--first-commit", dest="first_commit", default="", help="ISO time of the first commit"
    )

    record = sub.add_parser(
        "record",
        parents=[common],
        help="Record the owner's latest logged yes for a pull request; the tool picks the prompt.",
    )
    record.add_argument("--repo", required=True, help="owner/name")
    record.add_argument("--pr", type=int, required=True)
    record.add_argument(
        "--session", default=None, help="only consider prompts logged by this session id"
    )
    record.add_argument(
        "--action",
        dest="actions",
        action="append",
        default=[],
        help="an irreversible step the owner agreed to by name; never inferred. Repeatable.",
    )

    send = sub.add_parser(
        "relay",
        parents=[common],
        help="Relay the owner's yes to a pull request, where the repository turned that on.",
    )
    send.add_argument("--repo", required=True, help="owner/name")
    send.add_argument("--pr", type=int, required=True)
    send.add_argument(
        "--dry-run", dest="dry_run", action="store_true", help="check and record, post nothing"
    )

    asks = sub.add_parser(
        "asks",
        parents=[common],
        help="The question to put to the owner in chat for each pull request, once.",
    )
    asks.add_argument("--repo", required=True, help="owner/name")
    asks.add_argument("--pr", dest="prs", type=int, action="append", required=True)
    asks.add_argument("--again", action="store_true", help="repeat a question already given")

    relays = sub.add_parser(
        "relays", parents=[common], help="Every approval relayed from chat, and what it landed."
    )
    relays.add_argument("--repo", required=True, help="owner/name")
    relays.add_argument("--days", type=int, default=14)

    replay = sub.add_parser(
        "replay", parents=[common], help="Compare shadow rows with what the owner did on GitHub."
    )
    replay.add_argument(
        "--owner",
        dest="owners",
        action="append",
        default=[],
        help="owner login; repeatable (default: the repo's account)",
    )
    replay.add_argument("--repo", default=None)
    return parser


def _out(args: argparse.Namespace, value: object, text: str) -> None:
    print(json.dumps(value, indent=2, sort_keys=True) if args.format == "json" else text)


def _agree(args: argparse.Namespace) -> int:
    handoff = None
    if args.handoff_kind:
        handoff = {"kind": args.handoff_kind, "ref": args.handoff_ref or ""}
    try:
        record = store.create_record(
            args.state_dir,
            message_id=args.message,
            repo=args.repo,
            pr=args.pr,
            head_sha=args.head,
            work=args.work,
            paths=[p for p in args.paths.split(",")],
            actions=args.actions,
            handoff=handoff,
        )
    except store.AgreementRefused as exc:
        print(
            f"{exc}; nothing recorded. Only a prompt the hook logged can be cited.", file=sys.stderr
        )
        return 2
    value = {**record.__dict__, "paths": list(record.paths), "actions": list(record.actions)}
    _out(
        args,
        value,
        f"recorded {record.id} for {record.repo}#{record.pr} citing {record.message_id}",
    )
    return 0


def _prompts(args: argparse.Namespace) -> int:
    entries = [
        e
        for e in store.read_prompts(args.state_dir).entries
        if not args.session or e.session_id == args.session
    ]
    rows = [
        {
            "id": e.id,
            "time": e.time.isoformat(),
            "session_id": e.session_id,
            "shape": e.shape,
            "prompt": e.prompt[:120],
        }
        for e in entries[-args.last :]
    ]
    _out(
        args,
        rows,
        "\n".join(
            f"{r['id']}  {r['time']}  {r['session_id'][:8]}  {r['shape']:7}  {r['prompt']!r}"
            for r in rows
        ),
    )
    return 0


def _read_pull(repo: str, pr: int) -> dict:
    """The pull request's head, branch, title, changed files and commits, from GitHub."""
    done = subprocess.run(
        [
            "gh",
            "pr",
            "view",
            str(pr),
            "-R",
            repo,
            "--json",
            "headRefOid,headRefName,title,files,commits",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return json.loads(done.stdout)


#: How long a logged yes stays usable (ADR-291 decision 7).
YES_WINDOW = timedelta(hours=24)


def latest_yes(
    state_dir, *, session: str | None = None, now: datetime | None = None
) -> tuple[store.PromptEntry | None, str]:
    """The owner's newest logged yes, and why there is none when there is not.

    Reads the log newest first and skips prompts that say nothing either way. The first
    one that reads as a yes is chosen; a hold, stop or no found first means no yes
    (newest wins). Only plain prompts count (not wrapped or relayed shapes), and a yes
    older than the window is never chosen. The log must be intact.
    """
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    log = store.read_prompts(state_dir)
    if not log.intact:
        return None, "the prompt log was edited or truncated after it was written"
    for entry in reversed(log.entries):
        if session and entry.session_id != session:
            continue
        if entry.shape != "plain":
            continue
        if moment - entry.time.astimezone(UTC) > YES_WINDOW:
            return None, "no yes in the last 24 hours"
        said = reading(entry.prompt)
        if said == HOLD:
            return None, f"the newest clear reply ({entry.id}) is a hold"
        if said == YES:
            return entry, ""
    return None, "no logged prompt reads as a yes"


def _record(args: argparse.Namespace) -> int:
    entry, why = latest_yes(args.state_dir, session=args.session)
    if entry is None:
        print(f"nothing recorded: {why}.", file=sys.stderr)
        return 2
    try:
        data = _read_pull(args.repo, args.pr)
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"cannot read the pull request from GitHub: {exc}", file=sys.stderr)
        return 3
    files = [f.get("path", "") for f in data.get("files", ()) if f.get("path")]
    head = data.get("headRefOid", "")
    if not (files and head):
        print(
            "nothing recorded: the pull request shows no head or no changed files.", file=sys.stderr
        )
        return 2
    try:
        rec = store.create_record(
            args.state_dir,
            message_id=entry.id,
            repo=args.repo,
            pr=args.pr,
            head_sha=head,
            work=data.get("title", ""),
            paths=files,
            actions=args.actions,
        )
    except store.AgreementRefused as exc:
        print(f"{exc}; nothing recorded.", file=sys.stderr)
        return 2
    # The record is only a claim. The verifier still reads the transcript and decides.
    first = None
    commits = data.get("commits") or []
    if commits and commits[0].get("committedDate"):
        first = datetime.fromisoformat(commits[0]["committedDate"].replace("Z", "+00:00"))
    subject = Subject(
        args.repo,
        args.pr,
        head,
        data.get("headRefName", ""),
        data.get("title", ""),
        (),
        tuple(files),
        first,
    )
    verdict = verify(subject, state_dir=args.state_dir)
    value = {
        "record_id": rec.id,
        "message_id": entry.id,
        "decision": verdict.decision,
        "would_have_skipped_the_owners_github_review": verdict.skips_review,
        "reasons": list(verdict.reasons),
        "detail": verdict.detail,
    }
    _out(
        args,
        value,
        f"recorded {rec.id} citing {entry.id}; verifier says {verdict.decision} "
        f"(skips the owner's review: {verdict.skips_review}): {verdict.detail}",
    )
    return 0


def _verify(args: argparse.Namespace) -> int:
    head, head_ref, title = args.head, args.head_ref, args.title
    files = tuple(f for f in args.files.split(",") if f)
    first = (
        datetime.fromisoformat(args.first_commit.replace("Z", "+00:00"))
        if args.first_commit
        else None
    )
    if not (head and files):
        try:
            data = _read_pull(args.repo, args.pr)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"cannot read the pull request from GitHub: {exc}", file=sys.stderr)
            return 3
        head = head or data.get("headRefOid", "")
        head_ref = head_ref or data.get("headRefName", "")
        title = title or data.get("title", "")
        files = files or tuple(f.get("path", "") for f in data.get("files", ()))
        commits = data.get("commits") or []
        if first is None and commits and commits[0].get("committedDate"):
            first = datetime.fromisoformat(commits[0]["committedDate"].replace("Z", "+00:00"))
    subject = Subject(args.repo, args.pr, head, head_ref, title, (), files, first)
    verdict = verify(subject, state_dir=args.state_dir)
    value = {
        "decision": verdict.decision,
        "would_have_skipped_the_owners_github_review": verdict.skips_review,
        "reasons": list(verdict.reasons),
        "record_id": verdict.record_id,
        "uncovered": list(verdict.uncovered),
        "detail": verdict.detail,
    }
    _out(
        args,
        value,
        f"{verdict.decision} (skips the owner's review: {verdict.skips_review}): {verdict.detail}",
    )
    return 0


def _replay(args: argparse.Namespace) -> int:
    rows = [
        r for r in shadow.read_shadow(args.state_dir) if not args.repo or r.get("repo") == args.repo
    ]
    if not rows:
        _out(
            args,
            {"rows": 0},
            "no shadow rows yet: the lander records one for each pull request it evaluates "
            "on a machine where the prompt hook has run.",
        )
        return 0
    owners = tuple(args.owners) or tuple(sorted({str(r["repo"]).split("/")[0] for r in rows}))
    report = shadow.compare(rows, shadow.fetch_github, owners=owners)
    lines = [report["sentence"]]
    for key in ("yes", "uncertain", "no"):
        if key in report["would_skip"]:
            lines.append(
                f"  would skip review = {key}: "
                + ", ".join(f"{k} {v}" for k, v in sorted(report["would_skip"][key].items()))
            )
    for item in report["false_skips"]:
        lines.append(f"  false skip: {item['repo']}#{item['pr']} ({item['outcome']})")
    lines.append(
        f"  ready to go live: {'yes' if report['ready_to_go_live'] else 'no'} "
        f"(needs {report['minimum_sample']} known outcomes and at most {int(shadow.MAX_FALSE_SKIP_SHARE * 100)}% changed or rejected)"
    )
    _out(args, report, "\n".join(lines))
    return 0


def _relay(args: argparse.Namespace) -> int:
    repo = relay.read_repo(args.repo)
    if repo.rules.mode == "live" and not args.dry_run:
        relay.withdraw_voided(repo, state_dir=args.state_dir)
    done = relay.relay(repo, args.pr, state_dir=args.state_dir, post=not args.dry_run)
    says = {
        "posted": "relayed to the pull request",
        "already": "the pull request already carries it",
        "shadow": "it would be relayed; nothing was posted",
    }.get(done.status, f"not relayed: {done.why}")
    _out(args, done.__dict__, f"{args.repo}#{args.pr}: {says}")
    return 0 if done.status in {"posted", "already", "shadow"} else 2


def _asks(args: argparse.Namespace) -> int:
    rows = relay.asks(
        relay.read_repo(args.repo), args.prs, state_dir=args.state_dir, again=args.again
    )
    text = "\n".join(f"#{row.number}: {row.question or row.why}" for row in rows)
    _out(args, [row.__dict__ for row in rows], text or "nothing new to ask")
    return 0


def _relays(args: argparse.Namespace) -> int:
    rows = relay.listing(args.repo, days=args.days, state_dir=args.state_dir)
    lines = []
    for row in rows:
        marks = [row["state"]]
        marks += ["taken back"] if row["withdrawn"] else []
        marks += ["edited, so it does not count"] if row["edited"] else []
        marks += [] if row["from_this_machine"] else ["not in this machine's log"]
        lines.append(
            f"#{row['pr']}  said {row['said_at']}  session {row['session'][:8]}  "
            f"by {row['posted_by']}  {', '.join(marks)}  {row['title']}"
        )
    _out(args, rows, "\n".join(lines) or f"no relayed approvals in the last {args.days} days")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "hook":
        return hook.main()
    args = build_parser().parse_args(argv)
    verbs = {
        "agree": _agree,
        "relay": _relay,
        "asks": _asks,
        "relays": _relays,
        "prompts": _prompts,
        "verify": _verify,
        "replay": _replay,
        "record": _record,
    }
    try:
        return verbs[args.verb](args)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"cannot read from GitHub or the config: {exc}", file=sys.stderr)
        return 3
