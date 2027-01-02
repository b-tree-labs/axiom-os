# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""An approval the owner gave in chat, relayed to the pull request by their local RIVET.

The local RIVET checks the owner's message against the session transcript on their machine and
posts one comment: a visible sentence and a hidden JSON payload. This module is both sides of
that comment, the text (``render``) and the check a runner makes before it counts (``check``).

What a relay proves: an account that may approve posted it, for this pull request, and the
payload is unchanged (an edited comment never counts). With ``[chat_approval] keys`` set it also
proves a machine holding that key made it. What it does not prove: that the owner said the
words. The runner cannot read the transcript, and any process that can use the owner's GitHub
login can post a comment. The transcript check is the local RIVET's, and its record stays there.

So a relay is held to more than a typed approval: it names a commit, a scope and an expiry, it
needs the irreversible steps named, and it never stands in for a review the branch's own rules
require. ``mode`` is off unless a repository turns it on.

Standard library only. Two copies are kept byte for byte the same, because a runner may use an
older release of the package: ``actions/rivet-land/scripts/rivet_relay.py`` and
``release/agreement/relay_rules.py``. A test compares them.
"""

from __future__ import annotations

import base64
import binascii
import fnmatch
import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

TITLE = "**Approval relayed from chat**"
WITHDRAWN_TITLE = "**Relayed approval withdrawn**"
_MARKER = re.compile(r"<!-- rivet-relayed-approval (\{.*?\}) -->")
_WITHDRAWN = re.compile(r"<!-- rivet-relay-withdrawn (\{.*?\}) -->")

MODES = ("off", "shadow", "live")
DEFAULT_HOURS = 24
MAX_HOURS = 168
#: A clock on another machine may be this far ahead.
SKEW = timedelta(minutes=5)
MAX_QUOTE = 160
#: A forge comment holds 65,536 characters; a relay is refused well before that.
MAX_BODY = 40_000

#: Steps a general yes never covers, and how each reads in a sentence.
CLASSES = {
    "release": "a release",
    "tag": "a tag",
    "node_change": "a deploy or a change to a running node",
    "secrets": "secrets",
    "permissions": "permissions",
    "delete_data": "deleting data or a destructive migration",
}
#: Not a class of change: the owner said not to wait for a review RIVET itself was waiting on.
WAIVE_REVIEW = "waive_review"

BLANKET = frozenset({"", "*", "**", "**/*", "/", ".", "./", "*/", "**/"})


# --- the switch --------------------------------------------------------------


@dataclass(frozen=True)
class Policy:
    """``[chat_approval]`` in the repository's RIVET config. Absent means off."""

    mode: str = "off"
    expires_hours: float = DEFAULT_HOURS
    #: ``auto`` quotes the owner only in a private repository; ``never`` nowhere.
    quote: str = "auto"
    #: Classes that always need the owner's own approval on the pull request.
    owner_only: tuple[str, ...] = ()
    #: Key id to base64 Ed25519 public key. When set, an unsigned relay does not count.
    keys: Mapping[str, str] = field(default_factory=dict)


def policy(config: Mapping[str, object]) -> Policy:
    """The policy in a parsed config. ``ValueError`` says what is wrong with it."""
    table = config.get("chat_approval")
    if table is None:
        return Policy()
    if not isinstance(table, Mapping):
        raise ValueError("chat_approval must be a table")
    mode = table.get("mode", "off")
    if mode not in MODES:
        raise ValueError(f"chat_approval.mode must be one of {', '.join(MODES)}")
    hours = table.get("expires_hours", DEFAULT_HOURS)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= MAX_HOURS:
        raise ValueError(f"chat_approval.expires_hours must be more than 0 and at most {MAX_HOURS}")
    quote = table.get("quote", "auto")
    if quote not in ("auto", "never"):
        raise ValueError('chat_approval.quote must be "auto" or "never"')
    owner_only = table.get("owner_only", [])
    if not isinstance(owner_only, list) or set(map(str, owner_only)) - set(CLASSES):
        raise ValueError(f"chat_approval.owner_only may list only {', '.join(CLASSES)}")
    keys = table.get("keys", {})
    if not isinstance(keys, Mapping) or not all(isinstance(v, str) and v for v in keys.values()):
        raise ValueError("chat_approval.keys must map a key id to a base64 public key")
    return Policy(str(mode), float(hours), str(quote), tuple(map(str, owner_only)), dict(keys))


# --- what a change is ----------------------------------------------------------

_TEXT_RULES = {
    "release": re.compile(r"\brelease[sd]?\b|\bpublish(es|ed|ing)?\b", re.I),
    "tag": re.compile(r"\btag(s|ged|ging)?\b|\bretag", re.I),
    "node_change": re.compile(
        r"\bdeploy(s|ed|ing|ment)?\b|\brollout\b|\broll(ed)? back\b|\brollback\b", re.I
    ),
    "secrets": re.compile(
        r"\bsecrets?\b|\bcredentials?\b|\bvault\b|\brotat(e|es|ed|ion)\b|\bapi[- ]keys?\b", re.I
    ),
    "permissions": re.compile(
        r"\bpermissions?\b|\biam\b|\brbac\b|\baccess (control|rights)\b", re.I
    ),
    "delete_data": re.compile(
        r"\b(delete|drop|purge|wipe|truncate|destroy)\b.{0,40}\b(data|tables?|columns?|database|records?|"
        r"rows?|backups?|volumes?|buckets?|snapshots?)\b",
        re.I,
    ),
}
_NODE_DIRS = ("deploy/", "charts/", "k8s/", "helm/", "nodes/", "infra/")
_SECRET_PARTS = {"vault", "secrets", "credentials"}
_PERMISSION_PATH = re.compile(
    r"(^|/)(iam|rbac)(/|[._-])|(^|/)codeowners$|(^|/)\.axiom/release-lander\.toml$|(^|/)\.claude/approvals\.ya?ml$"
)
_DESTRUCTIVE_NAME = re.compile(r"drop|delete|purge|truncate|wipe", re.I)
_MIGRATION = re.compile(r"(^|/)migrations?/|\.sql$")
_DESTRUCTIVE_LINE = re.compile(
    r"\bdrop\s+(table|column|schema|database|type)\b|\btruncate\b|\bdelete\s+from\b"
    r"|\bdrop_(table|column|all)\b|\bdelete\(|(?<!def )\bdowngrade\(",
    re.I,
)
_DEF = re.compile(r"\bdef\s+(\w+)\s*\(")


def _added(patch: str) -> list[str]:
    return [ln[1:] for ln in patch.splitlines() if ln.startswith("+") and not ln.startswith("+++")]


def _destroys(patch: str) -> bool:
    """An added line that loses data, outside a migration's ``downgrade``."""
    undoing = False
    for line in patch.splitlines():
        found = _DEF.search(line)
        if found:
            undoing = found.group(1) == "downgrade"
        if not undoing and line.startswith("+") and _DESTRUCTIVE_LINE.search(line):
            return True
    return False


def detect_classes(
    *,
    title: str = "",
    head_ref: str = "",
    labels: Iterable[str] = (),
    files: Iterable[str] = (),
    patches: Mapping[str, str] | None = None,
) -> tuple[str, ...]:
    """The steps the pull request itself shows. Text here can only raise the bar, never lower it.

    ``patches`` maps a file to its diff. With it, a migration is read, and one whose diff the
    forge did not give (too large) counts as destructive. Without it only names are read.
    """
    found: set[str] = set()
    # "fix(release): ..." names the area a change is in, not an act of releasing.
    subject = re.sub(r"^\s*\w+(\([^)]*\))?!?:\s*", "", title)
    branch = head_ref if head_ref.startswith(("release/", "hotfix/")) else ""
    text = " ".join((subject, branch, *labels))
    for name, rule in _TEXT_RULES.items():
        if rule.search(text):
            found.add(name)
    for path in files:
        lowered = path.lower()
        parts = lowered.split("/")
        workflow = lowered.startswith(".github/workflows/")
        if (
            lowered.startswith(_NODE_DIRS)
            or "/deploy/" in lowered
            or (workflow and "deploy" in parts[-1])
        ):
            found.add("node_change")
        if _SECRET_PARTS & set(parts) or parts[-1].startswith(".env"):
            found.add("secrets")
        if workflow and re.search(r"release|publish|mirror", parts[-1]):
            found.add("release")
        if _PERMISSION_PATH.search(lowered):
            found.add("permissions")
        if _MIGRATION.search(lowered):
            unread = patches is not None and (path not in patches or _destroys(patches[path]))
            if unread or _DESTRUCTIVE_NAME.search(parts[-1]):
                found.add("delete_data")
        if patches is not None and (workflow or lowered.endswith(".tf")):
            if path not in patches:
                found.update(("permissions", "secrets"))
                continue
            added = "\n".join(_added(patches[path]))
            if re.search(r"^\s*permissions:|:\s*write(-all)?\s*$|_iam_", added, re.M):
                found.add("permissions")
            if re.search(
                r"\bsecrets\.(?!GITHUB_TOKEN\b)|\bsecrets:\s*inherit\b|secret_manager", added
            ):
                found.add("secrets")
    return tuple(sorted(found))


def covered(path: str, scope: Iterable[str]) -> bool:
    for entry in scope:
        entry = entry.strip()
        if entry in BLANKET:
            continue
        if any(ch in entry for ch in "*?["):
            if fnmatch.fnmatchcase(path, entry):
                return True
        elif entry.endswith("/"):
            if path.startswith(entry):
                return True
        elif path == entry or path.startswith(entry + "/"):
            return True
    return False


def is_blanket(scope: Iterable[str]) -> bool:
    entries = [entry.strip() for entry in scope]
    return not entries or any(entry in BLANKET for entry in entries)


# --- the comment -----------------------------------------------------------------


def clean_quote(text: str) -> str:
    """Words safe to show in a comment: one line, no markup, no mention that would notify."""
    text = re.sub(r"[`<>\[\]\x00-\x1f]", " ", text).replace("@", "(at)")
    text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= MAX_QUOTE else text[: MAX_QUOTE - 1].rstrip() + "…"


def signed_bytes(payload: Mapping[str, object]) -> bytes:
    """What the signature covers: every field but the signature itself."""
    body = {key: value for key, value in payload.items() if key != "sig"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def _embed(payload: Mapping[str, object]) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    # Nothing inside may end the hidden comment early.
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("--", "-\\u002d")


def named(classes: Iterable[str]) -> str:
    return ", ".join(CLASSES.get(name, name.replace("_", " ")) for name in classes)


def render(payload: Mapping[str, object]) -> str:
    """The comment's body for a payload. ``ValueError`` when it would be too long to post."""
    scope = [str(item) for item in payload["scope"]]
    shown = ", ".join(f"`{item}`" for item in scope[:10])
    if len(scope) > 10:
        shown += f" and {len(scope) - 10} more"
    actions = [str(item) for item in payload.get("actions") or ()]
    lines = [
        f"{TITLE} (not typed here)",
        "",
        "The owner approved this work in a chat session. Their local RIVET matched the message to "
        "the session transcript on that machine and posted this for them.",
        "",
        f"- **Commit:** `{str(payload['head'])[:12]}`, and later ones that stay inside the scope",
        f"- **Scope:** {shown}",
        f"- **Said:** {payload['at']} in session `{payload['session']}`",
        f"- **Expires:** {payload['expires']}",
    ]
    steps = [name for name in actions if name in CLASSES]
    if steps:
        lines.append(f"- **Also named by the owner:** {named(steps)}")
    if WAIVE_REVIEW in actions:
        lines.append("- **Review:** the owner said not to wait for the requested review")
    if payload.get("quote"):
        lines.append(f'- **Their words:** "{payload["quote"]}"')
    lines += [
        "",
        "GitHub cannot see the chat, so this comment is only as strong as the account that posted it"
        + (" and the key that signed it." if payload.get("sig") else ".")
        + ' To stop it now, add the label `do-not-merge`; a later "hold" in chat takes it back on the local RIVET\'s next pass.',
        "",
        f"<!-- rivet-relayed-approval {_embed(payload)} -->",
    ]
    body = "\n".join(lines)
    if len(body) > MAX_BODY:
        raise ValueError(f"the scope lists {len(scope)} paths, too many for one comment")
    return body


def render_withdrawal(*, record: str, pr: int, why: str) -> str:
    payload = _embed({"record": record, "pr": pr})
    return f"{WITHDRAWN_TITLE}: {clean_quote(why)}\n\n<!-- rivet-relay-withdrawn {payload} -->"


def is_relay_comment(body: str) -> bool:
    return (body or "").startswith(TITLE)


def _payload(rule: re.Pattern[str], body: str) -> dict | None:
    found = rule.findall(body)
    if len(found) != 1:
        return None
    try:
        data = json.loads(found[0])
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def relay_payload(body: str) -> dict | None:
    return _payload(_MARKER, body)


def withdrawal_payload(body: str) -> dict | None:
    return _payload(_WITHDRAWN, body)


# --- the check ---------------------------------------------------------------------


@dataclass(frozen=True)
class Pull:
    """What the forge says about the pull request now."""

    repo: str
    number: int
    head: str
    title: str = ""
    head_ref: str = ""
    labels: tuple[str, ...] = ()
    #: Every changed path, old names of renamed files included. None when they could not be read.
    files: tuple[str, ...] | None = None
    patches: Mapping[str, str] = field(default_factory=dict)
    #: The branch's commits. A head not among them was rewritten away.
    commits: tuple[str, ...] = ()
    #: The forge's own answer to whether its review rules are met.
    review_decision: str = ""


@dataclass(frozen=True)
class Relay:
    ok: bool
    by: str = ""
    at: datetime | None = None
    why_not: str = ""
    record: str = ""
    session: str = ""
    quote: str = ""
    head: str = ""
    actions: tuple[str, ...] = ()
    signed: bool = False

    @property
    def sentence(self) -> str:
        """For the landing record and the pull request's note."""
        when = self.at.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC") if self.at else "unknown time"
        words = f': "{self.quote}"' if self.quote else ""
        signed = ", signed" if self.signed else ""
        return (
            f"relayed from session {self.session} at {when} by {self.by} "
            f"(record {self.record}, commit {self.head[:7]}{signed}){words}"
        )

    def remaining_reviewers(self, pending: Iterable[str]) -> tuple[str, ...]:
        """Review requests still open: the owner's own is answered, another person's only when
        the owner said not to wait for it."""
        if not self.ok:
            return tuple(pending)
        if WAIVE_REVIEW in self.actions:
            return ()
        return tuple(name for name in pending if name.lstrip("@").lower() != self.by.lower())


def _time(value: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _author(comment: Mapping[str, object]) -> str:
    raw = comment.get("author") or comment.get("user")
    return str((raw.get("login") if isinstance(raw, Mapping) else raw) or "")


def _signature(payload: Mapping[str, object], rules: Policy, verify) -> str:
    """Empty when the signature is right or none is asked for; otherwise what is wrong."""
    if not rules.keys:
        return ""
    key = rules.keys.get(str(payload.get("key_id") or ""))
    if not key or not payload.get("sig"):
        return "it is not signed by a key this repository lists"
    if verify is None:
        return "its signature could not be checked here"
    try:
        good = verify(
            base64.b64decode(key, validate=True),
            signed_bytes(payload),
            base64.b64decode(str(payload["sig"]), validate=True),
        )
    except (binascii.Error, ValueError):
        good = False
    return "" if good else "its signature is wrong"


def _judge(
    comment, comments, pull: Pull, rules: Policy, allowed: set[str], now: datetime, verify
) -> Relay:
    who = _author(comment)
    refuse = lambda why: Relay(False, by=who, why_not=why)  # noqa: E731
    if who.lower() not in allowed:
        return refuse(f"a relayed approval from {who or 'unknown'} does not count: not an approver")
    if comment.get("includesCreatedEdit"):
        return refuse("the relayed approval was edited after it was posted")
    data = _payload(_MARKER, str(comment.get("body") or ""))
    posted = _time(comment.get("createdAt") or comment.get("created_at"))
    if data is None or posted is None or data.get("v") != 1:
        return refuse("the relayed approval cannot be read")
    said, expires = _time(data.get("at")), _time(data.get("expires"))
    head, record = str(data.get("head") or ""), str(data.get("record") or "")
    scope, actions = data.get("scope"), data.get("actions")
    if not (
        said
        and expires
        and head
        and record
        and isinstance(scope, list)
        and isinstance(actions, list)
    ):
        return refuse("the relayed approval is missing a field")
    if str(data.get("repo") or "").lower() != pull.repo.lower() or data.get("pr") != pull.number:
        return refuse(
            f"the relayed approval is for {data.get('repo')}#{data.get('pr')}, not this pull request"
        )
    if said > posted + SKEW:
        return refuse("the relayed approval is dated after its own comment")
    limit = min(expires, said + timedelta(hours=rules.expires_hours))
    if now > limit:
        return refuse(f"the relayed approval expired at {limit.astimezone(UTC):%Y-%m-%d %H:%M UTC}")
    for other in comments:
        taken = _payload(_WITHDRAWN, str(other.get("body") or ""))
        if taken and taken.get("record") == record and _author(other).lower() in allowed:
            return refuse("the owner took the relayed approval back")
    wrong = _signature(data, rules, verify)
    if wrong:
        return refuse(f"the relayed approval does not count: {wrong}")
    if pull.review_decision.upper() == "CHANGES_REQUESTED":
        return refuse(
            "a reviewer asked for changes, and an approval from chat does not answer that"
        )
    if pull.review_decision.upper() == "REVIEW_REQUIRED":
        return refuse(
            "the branch's own rules require another person's review on GitHub, and an approval "
            "from chat cannot replace it"
        )
    if pull.head != head and head not in pull.commits:
        return refuse(f"the branch was rewritten: commit {head[:7]} the owner approved is gone")
    scope = [str(item) for item in scope]
    if is_blanket(scope):
        return refuse("the relayed approval names no specific scope")
    if not pull.files:
        return refuse("the changed files could not be read")
    outside = sorted(path for path in set(pull.files) if not covered(path, scope))
    if outside:
        more = f" and {len(outside) - 3} more" if len(outside) > 3 else ""
        return refuse(
            f"the change now reaches outside what the owner agreed to: {', '.join(outside[:3])}{more}"
        )
    needed = detect_classes(
        title=pull.title,
        head_ref=pull.head_ref,
        labels=pull.labels,
        files=pull.files,
        patches=pull.patches,
    )
    kept = [name for name in needed if name in rules.owner_only]
    if kept:
        return refuse(f"this repository wants the owner's own approval here for {named(kept)}")
    missing = [name for name in needed if name not in actions]
    if missing:
        return refuse(
            f"this change includes {named(missing)}, and the owner's yes did not name it; ask again "
            "in chat with that step named, or approve here"
        )
    return Relay(
        True, who, said, "", record, str(data.get("session") or ""),
        clean_quote(str(data.get("quote") or "")), head, tuple(map(str, actions)),
        bool(rules.keys),
    )  # fmt: skip


def check(
    comments: Iterable[Mapping[str, object]],
    pull: Pull,
    *,
    rules: Policy,
    approvers: Iterable[str],
    now: datetime | None = None,
    verify: Callable[[bytes, bytes, bytes], bool] | None = None,
) -> Relay:
    """The relayed approval that counts now, or why none does (empty when there is none).

    ``approvers`` are logins. ``verify`` is ``(public key, message, signature) -> bool``.
    """
    rows = [item for item in comments if isinstance(item, Mapping)]
    relays = [item for item in rows if is_relay_comment(str(item.get("body") or ""))]
    if not relays:
        return Relay(False)
    if rules.mode != "live":
        return Relay(
            False, why_not="approvals relayed from chat are not turned on in this repository"
        )
    allowed = {name.lstrip("@").lower() for name in approvers if name}
    moment = now or datetime.now(UTC)
    relays.sort(
        key=lambda item: str(item.get("createdAt") or item.get("created_at") or ""), reverse=True
    )
    judged = [_judge(item, rows, pull, rules, allowed, moment, verify) for item in relays]
    # The newest from an approver explains a refusal; a stranger's comment only when it is alone.
    good = next((item for item in judged if item.ok), None)
    return good or next((item for item in judged if item.by.lower() in allowed), judged[0])


def read_pull(
    repo: str, number: int, row: Mapping[str, object], files: Iterable[Mapping[str, object]] | None
) -> Pull:
    """A ``Pull`` from ``gh pr view --json`` fields (``VIEW_FIELDS``) and the REST file list."""
    names: list[str] | None = None
    patches: dict[str, str] = {}
    if files is not None:
        rows = [item for item in files if isinstance(item, Mapping)]
        total = row.get("changedFiles")
        # A short list would hide a file from the scope check.
        if not isinstance(total, int) or total == len(rows):
            names = []
            for item in rows:
                names.append(str(item.get("filename") or ""))
                if item.get("previous_filename"):
                    names.append(str(item["previous_filename"]))
                if item.get("patch"):
                    patches[str(item.get("filename"))] = str(item["patch"])
    return Pull(
        repo=repo,
        number=number,
        head=str(row.get("headRefOid") or ""),
        title=str(row.get("title") or ""),
        head_ref=str(row.get("headRefName") or ""),
        labels=tuple(
            str(item.get("name") if isinstance(item, Mapping) else item)
            for item in row.get("labels") or ()
        ),
        files=None if names is None else tuple(names),
        patches=patches,
        commits=tuple(
            str(item.get("oid") or "")
            for item in row.get("commits") or ()
            if isinstance(item, Mapping)
        ),
        review_decision=str(row.get("reviewDecision") or ""),
    )


VIEW_FIELDS = "labels,comments,commits,headRefOid,headRefName,title,reviewDecision,changedFiles"
