# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""An owner's recorded approval clears the protected-path hold (#2927).

The note on a held pull request tells its owner to comment ``Approved: <reason>`` or add the
label ``approved-by-owner``. This reads that record, so the pull request then lands on green
like any other. An approval counts only from a configured approver, only with a reason, and
only for the commits it saw: a later commit, other than merging the base in, makes it stale.

The rules are the shared action's (``actions/rivet-land/scripts/rivet_approval.py``), which
cannot import this package before a release carries it; a test keeps the two the same.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime

from axiom.extensions.builtins.release.agreement import relay_rules
from axiom.extensions.builtins.release.lander.adapters import default_gh
from axiom.extensions.builtins.release.lander.protect import config_categories

DEFAULT_LABEL = "approved-by-owner"

_COMMENT = re.compile(r"^\s*(?:approved:|/rivet\s+approve(?![\w-]))(.*)", re.IGNORECASE | re.DOTALL)
#: A commit that only merged the base branch in (the update-branch button or API).
_BASE_MERGE = re.compile(r"^Merge (?:remote-tracking )?branch '[^']+' into ", re.IGNORECASE)


@dataclass(frozen=True)
class Approval:
    ok: bool
    by: str = ""
    at: datetime | None = None
    how: str = ""  # label, comment or relayed
    why_not: str = ""
    #: The relay behind a ``relayed`` approval (``rivet_relay.Relay``).
    relay: object = None

    @property
    def sentence(self) -> str:
        """For the landing record. A relayed approval never reads as one typed here."""
        if self.relay is not None:
            return str(getattr(self.relay, "sentence", ""))
        return f"typed by {self.by} ({self.how})"


def with_relay(typed: Approval, relay: object) -> Approval:
    """The typed approval when there is one, else the relayed one, else why neither counts."""
    if typed.ok:
        return typed
    if relay.ok:
        return Approval(True, relay.by, relay.at, "relayed", relay=relay)
    return Approval(
        False, typed.by, typed.at, typed.how,
        "; ".join(why for why in (typed.why_not, relay.why_not) if why),
    )


def _time(value: object) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _login(raw: object) -> str:
    if isinstance(raw, Mapping):
        return str(raw.get("login") or "")
    return str(raw or "")


def is_approval_comment(body: str) -> bool:
    """A comment that approves and says why. Who wrote it is the caller's question."""
    match = _COMMENT.match(body or "")
    return bool(match and match.group(1).strip())


def approval(
    *,
    labels: Iterable[str],
    events: list[Mapping[str, object]] | None,
    comments: list[Mapping[str, object]],
    commits: list[Mapping[str, object]],
    approvers: Iterable[str],
    label: str = DEFAULT_LABEL,
) -> Approval:
    """The approval that counts now, or why none does."""
    allowed = {name.lower() for name in approvers if name}
    found: list[Approval] = []
    refused: list[str] = []
    if label.lower() in {name.lower() for name in labels}:
        if events is None:
            refused.append(f"could not read who added the label {label}")
        else:
            adds = [
                event for event in events
                if isinstance(event, Mapping)
                and event.get("event") == "labeled"
                and str((event.get("label") or {}).get("name") or "").lower() == label.lower()
            ]
            adds.sort(key=lambda event: str(event.get("created_at") or ""))
            if not adds:
                refused.append(f"could not find who added the label {label}")
            else:
                last = adds[-1]
                who = _login(last.get("actor"))
                if who.lower() in allowed:
                    found.append(Approval(True, who, _time(last.get("created_at")), "label"))
                else:
                    refused.append(f"the label {label} was added by {who or 'unknown'}, who cannot approve")
    for item in comments:
        if not isinstance(item, Mapping):
            continue
        match = _COMMENT.match(str(item.get("body") or ""))
        if not match:
            continue
        who = _login(item.get("author"))
        if who.lower() not in allowed:
            refused.append(f"an approval comment from {who or 'unknown'} does not count")
            continue
        if not match.group(1).strip():
            refused.append(f"{who}'s approval comment gives no reason")
            continue
        if item.get("includesCreatedEdit"):
            # Someone else may have edited it, and the forge still shows the first author.
            refused.append(f"{who}'s approval comment was edited: approve again in a new comment")
            continue
        found.append(Approval(True, who, _time(item.get("createdAt") or item.get("created_at")), "comment"))
    if not found:
        return Approval(False, why_not="; ".join(refused))
    best = max(found, key=lambda item: item.at or datetime.min.replace(tzinfo=UTC))
    later = [
        commit for commit in commits
        if isinstance(commit, Mapping)
        and not _BASE_MERGE.match(str(commit.get("messageHeadline") or ""))
        and (_time(commit.get("committedDate")) or datetime.min.replace(tzinfo=UTC))
        > (best.at or datetime.max.replace(tzinfo=UTC))
    ]
    if later:
        return Approval(
            False,
            best.by,
            best.at,
            best.how,
            f"new commits since {best.by}'s approval ({str(later[-1].get('oid') or '')[:7]}): approve again",
        )
    return best


def _verify(public: bytes, message: bytes, signature: bytes) -> bool:
    from axiom.vega.identity.keypair import verify

    return verify(public, message, signature)


def read(
    repo: str,
    number: int,
    approvers: Iterable[str],
    run: Callable[[list[str]], str],
    rules: relay_rules.Policy = relay_rules.Policy(),  # noqa: B008 - frozen, and off
) -> Approval:
    """The approval on one pull request, read from the forge: typed there, or relayed from chat."""
    row = json.loads(run(["pr", "view", str(number), "--repo", repo, "--json", relay_rules.VIEW_FIELDS]) or "{}")
    labels = [str(item.get("name") or "") for item in row.get("labels") or []]
    comments = list(row.get("comments") or [])
    events: list[Mapping[str, object]] = []
    if DEFAULT_LABEL in {name.lower() for name in labels}:
        events = _rows(run, f"repos/{repo}/issues/{number}/events")
    typed = approval(
        labels=labels,
        events=events,
        comments=comments,
        commits=list(row.get("commits") or []),
        approvers=approvers,
    )
    if typed.ok or not any(relay_rules.is_relay_comment(str(item.get("body") or "")) for item in comments):
        return typed
    # The diff is read only when a relay is there to be checked and the switch is on.
    files = _rows(run, f"repos/{repo}/pulls/{number}/files?per_page=100") if rules.mode == "live" else None
    pull = relay_rules.read_pull(repo, number, row, files)
    return with_relay(typed, relay_rules.check(comments, pull, rules=rules, approvers=approvers, verify=_verify))


def _rows(run: Callable[[list[str]], str], path: str) -> list[Mapping[str, object]]:
    out = run(["api", path, "--paginate", "--jq", ".[]"])
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def clear(pulls: list, config, repo: str, run: Callable[[list[str]], str] | None = None) -> list:
    """The same pulls; a protected one its owner approved goes on without its paths, so only
    the protected hold is lifted. An approval that cannot be read lifts nothing.

    With ``[chat_approval] mode = "live"`` a relayed approval also answers a review RIVET is
    waiting on from the owner themself. Another person's stays, unless the owner said in chat
    not to wait for it and the branch's own rules do not require it."""
    run = run or default_gh
    # The config names a person as ``@login:github``.
    approvers = tuple(name.removeprefix("@").partition(":")[0] for name in config.approvers)
    rules = config.chat_approval
    out = []
    for pull in pulls:
        protected = bool(config_categories(pull.files, config))
        asked = rules.mode == "live" and bool(pull.pending_human_reviewers)
        if not pull.draft and (protected or asked):
            try:
                seen = read(repo, pull.number, approvers, run, rules)
            except Exception as exc:  # noqa: BLE001 - the hold is the safe answer to any failure
                seen = Approval(False, why_not=f"the approval could not be read: {exc}")
            if seen.ok and (protected or seen.relay is not None):
                print(f"#{pull.number}: approved: {seen.sentence}", file=sys.stderr)
                pull = replace(pull, files=(), approval=seen.sentence)
                if seen.relay is not None:
                    pull = replace(
                        pull,
                        pending_human_reviewers=seen.relay.remaining_reviewers(pull.pending_human_reviewers),
                        approval_note=f"Approval {seen.sentence}.",
                    )
            elif seen.why_not:
                print(f"#{pull.number}: {seen.why_not}", file=sys.stderr)
                pull = replace(pull, approval_note=f"An approval does not count: {seen.why_not}.")
        out.append(pull)
    return out
