#!/usr/bin/env python3
"""A recorded owner approval clears the protected-path hold, and a fixer outage never holds.

A protected path (``[human_paths]``) keeps a green pull request out of the auto-land path
until a person decides. The owner's decision is often given in chat; this module reads the
record of it on the pull request, so RIVET can land it after CI like any other:

* the label ``approved-by-owner``, counted only when the latest time it was added was by an
  approver (read from the events API: who applied it, not who could have);
* or a comment from an approver that starts ``Approved:`` (or ``/rivet approve``) and gives a
  reason.

An approval covers the commits it saw: a later commit, other than merging the base branch
in, makes it stale. Without a valid approval the hold stays, and the reason says how to
approve. Nothing here merges; the lander does, through the queue, on green.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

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


def approval_hint(label: str, approvers: Iterable[str]) -> str:
    """Exactly how to approve, for the hold's reason."""
    who = " or ".join(f"@{name}" for name in approvers if name) or "the owner"
    return (
        f"to land it, {who} adds the label {label} or comments `Approved: <reason>`; "
        "RIVET then lands it after CI like any other pull request"
    )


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


def fixer_outcome(status: str, reason: str, failing: Iterable[str]) -> tuple[str, str]:
    """A fixer outage is not a hold: the pull request is red and its author fixes it.

    The outage only means RIVET cannot repair it; it never stops anything else landing."""
    text = str(reason or "")
    if not text.startswith("fixer unavailable"):
        return status, text
    lowered = text.lower()
    if "key limit" in lowered or "limit exceeded" in lowered or "402" in lowered:
        cause = "key limit"
    elif "403" in lowered or "401" in lowered:
        cause = "provider refused the key"
    else:
        cause = "model call failed"
    names = ", ".join(sorted({name for name in failing if name})) or "its checks"
    return "waiting", f"red: {names}; auto-fix unavailable ({cause})"
