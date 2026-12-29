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

from axiom.extensions.builtins.release.lander.adapters import default_gh
from axiom.extensions.builtins.release.lander.protect import config_categories

DEFAULT_LABEL = "approved-by-owner"

_COMMENT = re.compile(r"^\s*(?:approved:|/rivet\s+approve\b)(.*)", re.IGNORECASE | re.DOTALL)
#: A commit that only merged the base branch in (the update-branch button or API).
_BASE_MERGE = re.compile(r"^Merge (?:remote-tracking )?branch '[^']+' into ", re.IGNORECASE)


@dataclass(frozen=True)
class Approval:
    ok: bool
    by: str = ""
    at: datetime | None = None
    how: str = ""  # label or comment
    why_not: str = ""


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


def read(repo: str, number: int, approvers: Iterable[str], run: Callable[[list[str]], str]) -> Approval:
    """The approval on one pull request, read from the forge."""
    row = json.loads(run(["pr", "view", str(number), "--repo", repo, "--json", "labels,comments,commits"]) or "{}")
    labels = [str(item.get("name") or "") for item in row.get("labels") or []]
    events: list[Mapping[str, object]] = []
    if DEFAULT_LABEL in {name.lower() for name in labels}:
        out = run(["api", f"repos/{repo}/issues/{number}/events", "--paginate", "--jq", ".[]"])
        events = [json.loads(line) for line in out.splitlines() if line.strip()]
    return approval(
        labels=labels,
        events=events,
        comments=list(row.get("comments") or []),
        commits=list(row.get("commits") or []),
        approvers=approvers,
    )


def clear(pulls: list, config, repo: str, run: Callable[[list[str]], str] | None = None) -> list:
    """The same pulls; a protected one its owner approved goes on without its paths, so only
    the protected hold is lifted. An approval that cannot be read lifts nothing."""
    run = run or default_gh
    # The config names a person as ``@login:github``.
    approvers = tuple(name.removeprefix("@").partition(":")[0] for name in config.approvers)
    out = []
    for pull in pulls:
        if not pull.draft and config_categories(pull.files, config):
            try:
                seen = read(repo, pull.number, approvers, run)
            except Exception as exc:  # noqa: BLE001 - the hold is the safe answer to any failure
                seen = Approval(False, why_not=f"the approval could not be read: {exc}")
            if seen.ok:
                print(f"#{pull.number}: protected paths approved by {seen.by} ({seen.how})", file=sys.stderr)
                pull = replace(pull, files=())
            elif seen.why_not:
                print(f"#{pull.number}: {seen.why_not}", file=sys.stderr)
        out.append(pull)
    return out
