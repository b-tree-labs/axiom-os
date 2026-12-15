# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Work across many repositories, rolled up to program items as evidence.

A program's home tracker holds one issue per program item. The work itself
happens elsewhere: issues and pull requests in the deployment's work
repositories (``program.work_repos``). This module is the domain-free
judgement that joins the two, plus the cross-link to a second, read-only
tracker. Nothing here performs I/O; the sources hand it observations.

**Explicit links first.** A work issue or pull request rolls up to a program
item when it names it, one of four ways:

- ``<tracker-name>#N`` or ``<owner>/<tracker-name>#N`` (the tracker repo);
- the tracker issue's full URL (``https://<host>/<owner>/<name>/issues/N``);
- a ``Program: <url>`` line, whose URL is a tracker issue or a status-page
  anchor (``…#item-<id>``);
- a closing reference to a tracker issue (``WorkItem.closes``).

**Then inferred links** (:mod:`._infer`): the rest is scored against every item
from deterministic cues and, when the program declares one, a model-backed
matcher. A link with high confidence and a specific cue is applied under
``program.evidence_updates = "apply"`` and marked ``linked_by: "inferred"``
with its confidence and reasons; anything weaker is a ``link_proposed``
finding. Recent work left with neither is an ``unlinked_work`` finding.

**Progress is evidence, cited.** Per item the evidence is the linked open and
closed issues and the open and merged pull requests, each with its URL. From
it :func:`assess` derives a percent and a delivery state (``not_started`` |
``in_progress`` | ``done``), and :func:`apply_evidence` applies them under the
program's update policy, always recording the basis and the evidence links.
**``done`` is a person's word:** it comes only from ``delivery_confirmed``
(a person said the Done-when is met), never from merges or a closed issue
alone, which are proposed instead. ``evidence_state`` keeps "nothing linked"
(``no_evidence``) apart from "linked but not started", and marks an item no
code can show (``owner_word``). A change the policy will not apply (a
decrease, a step backward, or any change under ``propose``) becomes a
``progress_proposal`` finding. **Dates are never applied:** a date the
evidence disagrees with is a ``date_proposal`` finding for the item's owner.

**The cross-link to a second tracker.** A program item's issue may end with a
line like ``GitLab tracker: <url>``. Only the URL is read
(:func:`parse_tracker_crosslink`); it is resolved against the declared
``program.tracker_sources`` and the linked item's *state* is carried. Its
title and body are not copied — the second tracker may hold text the home
tracker must not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from ..model import DELIVERY_VALUES, EVIDENCE_MODES
from . import _infer as infer

#: Findings the work-repository pass owns and recomputes each cycle.
WORK_FINDING_KINDS = (
    "unlinked_work",
    "org_not_installed",
    "work_repo_unreadable",
    "crosslink_unresolved",
    "progress_proposal",
    "date_proposal",
    "repo_excluded_as_mirror",
    "repo_lineage_ambiguous",
    "link_proposed",
    "owner_ask",
)

#: The delivery vocabulary evidence can set (``status`` stays the owner's
#: proposed/committed date commitment and is never written from evidence).
_DELIVERY_RANK = {value: rank for rank, value in enumerate(DELIVERY_VALUES)}

#: How many evidence links a basis cites before it says "and N more".
_MAX_CITES = 20


# ---------------------------------------------------------------------------
# Observations
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WorkItem:
    """One issue or pull request in a work repository, normalized.

    ``text`` (title + body) is held only so links can be found; it never
    reaches the data file. ``done_at`` is the merge time of a pull request or
    the close time of an issue.
    """

    repo: str
    kind: str  # "issue" | "pr"
    number: int | str
    state: str  # issue: open|closed; pr: open|closed|merged
    url: str = ""
    text: str = ""
    updated_at: str | None = None
    done_at: str | None = None
    #: Label names and milestone title, read only to propose a link for
    #: unlinked work; like ``text`` they never reach the data file.
    labels: tuple[str, ...] = ()
    milestone: str | None = None
    #: The author's account on the work host, the pull request's head branch,
    #: and the issues it closes (``owner/repo#n``): read only to link the
    #: work, never stored.
    author: str | None = None
    branch: str | None = None
    closes: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.repo}#{self.number}"

    @property
    def is_evidence(self) -> bool:
        """Issues (open or closed) and open or merged pull requests are
        evidence; an abandoned (closed, unmerged) pull request is not."""
        return self.kind == "issue" or self.state in ("merged", "open")

    def evidence_entry(self) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "repo": self.repo,
            "kind": self.kind,
            "number": self.number,
            "state": self.state,
            "url": self.url,
        }
        if self.done_at:
            entry["at"] = self.done_at
        return entry


# ---------------------------------------------------------------------------
# The cross-link line on a program item
# ---------------------------------------------------------------------------

_CROSSLINK_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?P<label>[A-Za-z][\w .-]{0,40}?)\s+tracker\s*:\s*<?(?P<url>https?://[^\s>]+)>?\s*$",
    re.IGNORECASE,
)


_WORK_URL_RE = re.compile(r"https?://[^/\s]+/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)\b")


def parse_work_links(body: Any, *, tracker_repo: str) -> tuple[str, ...]:
    """The work a program item's body names, as ``owner/repo#n`` keys.

    Only issue and pull-request URLs count, and links into the tracker itself
    (a parent, a sibling item) are not work. Nothing else of the body is kept.
    """
    if not isinstance(body, str):
        return ()
    tracker = tracker_repo.lower()
    keys: list[str] = []
    for repo, num in _WORK_URL_RE.findall(body):
        if repo.lower() == tracker:
            continue
        key = f"{repo}#{num}".lower()
        if key not in keys:
            keys.append(key)
    return tuple(keys)


_REPO_URL_RE = re.compile(
    r"https?://[^/\s]+/([\w.-]+/[\w.-]+?)(?:\.git)?(?:/(?:tree|blob|wiki)(?:/[^\s)>\]]*)?)?/?(?=[\s)>\],;]|\.(?:\s|$)|$)"
)


def parse_repo_links(body: Any, *, tracker_repo: str) -> tuple[str, ...]:
    """The repositories a program item's body links to as a whole (a
    repository's root, tree, blob or wiki URL, not one of its issues), as
    ``owner/name``. The tracker itself is left out. Nothing else is kept."""
    if not isinstance(body, str):
        return ()
    tracker = tracker_repo.lower()
    out: list[str] = []
    for repo in _REPO_URL_RE.findall(body):
        key = repo.lower()
        if key != tracker and key not in out:
            out.append(key)
    return tuple(out)


def parse_tracker_crosslink(body: Any) -> str | None:
    """The URL on the body's last non-empty line when that line reads
    ``<Label> tracker: <url>`` (e.g. ``GitLab tracker: https://…``), else
    ``None``. Nothing else of the body is returned."""
    if not isinstance(body, str):
        return None
    lines = [line for line in body.splitlines() if line.strip()]
    if not lines:
        return None
    match = _CROSSLINK_RE.match(lines[-1])
    return match.group("url") if match else None


#: Values that leave an ``Owner:`` / ``Done when:`` line unfilled.
_UNFILLED = frozenset(
    {"", "tbd", "tbc", "?", "??", "-", "--", "none", "n/a", "na", "todo", "unknown", "unassigned", "nobody", "open"}
)


def is_unfilled(value: str) -> bool:
    """A placeholder rather than a value: ``TBD``, ``unassigned``, ``to be decided ...``."""
    norm = " ".join(value.lower().strip(" .:;").split())
    return norm in _UNFILLED or norm.startswith(("to be ", "tbd ", "tbc ", "not yet "))
_FIELD_LINE = re.compile(r"^\s*(?:-\s*)?(?P<name>owner|done when|parent|epic)\s*:\s*(?P<value>.*?)\s*$", re.IGNORECASE)
_TASK_LINE = re.compile(r"^\s*[-*]\s*\[[ xX]\]\s*(?P<rest>.*)$")


def _tracker_refs(text: str, tracker_repo: str) -> list[str]:
    """Issue numbers in ``text`` that point into the tracker: ``#N``,
    ``owner/name#N`` for the tracker repo, or its issue URL."""
    refs: list[str] = []
    repo = tracker_repo.lower()
    for owner_repo, num in re.findall(r"https?://[^/\s]+/([\w.-]+/[\w.-]+)/(?:-/)?issues/(\d+)\b", text):
        if not repo or owner_repo.lower() == repo:
            refs.append(num)
    for owner_repo, num in re.findall(r"(?<![\w./-])([\w.-]+/[\w.-]+)#(\d+)\b", text):
        if repo and owner_repo.lower() == repo:
            refs.append(num)
    refs.extend(re.findall(r"(?<![\w/#])#(\d+)\b", text))
    out: list[str] = []
    for ref in refs:
        if ref not in out:
            out.append(ref)
    return out


def parse_body_structure(
    body: Any, *, tracker_repo: str = ""
) -> tuple[tuple[str, ...] | None, str | None, tuple[str, ...], str | None]:
    """What a program item's body says about its place in the program, and nothing else.

    Returns ``(fields, parent, children, owner)``: which of ``owner`` /
    ``done_when`` are filled lines (``Owner: <someone>``, ``Done when:
    <condition>``); the tracker issue a ``Parent:`` or ``Epic:`` line names;
    the tracker issues the body's task list names (an epic's children); and the
    value of the first filled ``Owner:`` line (a name to resolve against the
    program's people, never trusted as a principal by itself). ``fields`` is ``None`` when
    there is no body at all, so a check never reads "no body" as "missing line".
    The body text itself is not kept.
    """
    if not isinstance(body, str):
        return None, None, (), None
    fields: list[str] = []
    owner: str | None = None
    owner_seen = False
    parent: str | None = None
    children: list[str] = []
    for raw_line in body.splitlines():
        line = raw_line.replace("*", "").replace("__", "")
        task = _TASK_LINE.match(raw_line)
        if task:
            for ref in _tracker_refs(task.group("rest"), tracker_repo):
                if ref not in children:
                    children.append(ref)
            continue
        match = _FIELD_LINE.match(line)
        if not match:
            continue
        name = match.group("name").lower()
        value = match.group("value").strip()
        if name in ("parent", "epic"):
            refs = _tracker_refs(value, tracker_repo)
            if refs and parent is None:
                parent = refs[0]
        else:
            key = "done_when" if name == "done when" else "owner"
            if key == "owner" and not owner_seen:
                owner_seen = True  # only the first Owner: line counts
                owner = None if is_unfilled(value) else value[:120]
            if not is_unfilled(value) and key not in fields:
                fields.append(key)
    return tuple(fields), parent, tuple(children), owner


_KIND_LINE = re.compile(r"^\s*(?:-\s*)?kind\s*:\s*(?P<kind>[a-z][\w-]*)", re.IGNORECASE)


def parse_body_kind(body: Any) -> str | None:
    """The first word of the body's first ``Kind:`` line, lowercased
    (``Kind: lane (a label on items)`` -> ``lane``), or ``None``."""
    if not isinstance(body, str):
        return None
    for raw_line in body.splitlines():
        match = _KIND_LINE.match(raw_line.replace("*", "").replace("__", ""))
        if match:
            return match.group("kind").lower()
    return None


#: How much of a Done-when line is kept: enough to ask about it and match work to it.
DONE_WHEN_CHARS = 300


def parse_done_when(body: Any) -> str | None:
    """The text of the body's first filled ``Done when:`` line, trimmed to
    :data:`DONE_WHEN_CHARS`, or ``None``. It is the item's own acceptance
    line, kept so an owner can be asked whether it is met and so work can be
    matched to it; nothing else of the body is kept."""
    if not isinstance(body, str):
        return None
    for raw_line in body.splitlines():
        match = _FIELD_LINE.match(raw_line.replace("*", "").replace("__", ""))
        if match and match.group("name").lower() == "done when":
            value = match.group("value").strip()
            if not is_unfilled(value):
                return value[:DONE_WHEN_CHARS]
    return None


def body_structure_fields(body: Any, tracker_repo: str = "") -> dict[str, Any]:
    """:func:`parse_body_structure` as the keyword arguments a ``TrackerIssue`` takes."""
    fields, parent, children, owner = parse_body_structure(body, tracker_repo=tracker_repo)
    return {
        "body_fields": fields,
        "parent": parent,
        "children": children,
        "body_owner": owner,
        "body_kind": parse_body_kind(body),
        "done_when": parse_done_when(body),
        "repos": parse_repo_links(body, tracker_repo=tracker_repo),
    }


def declared_tracker_sources(program: dict[str, Any]) -> list[dict[str, Any]]:
    raw = program.get("tracker_sources")
    if not isinstance(raw, list):
        return []
    return [s for s in raw if isinstance(s, dict) and isinstance(s.get("host"), str)]


#: An issue path on a tracker. GitLab hands out ``/-/work_items/N`` as well as
#: ``/-/issues/N`` for the same item, so both name it.
_ISSUE_PATH = re.compile(r"^/(?P<project>.+?)/(?:-/)?(?:issues|work_items)/(?P<ref>\d+)/?$")


def resolve_crosslink(url: str, sources: list[dict[str, Any]]) -> tuple[dict[str, Any], int] | None:
    """Which declared source a cross-link URL points into, and the issue ref.

    Matches on host and project path (``project`` in the source config,
    compared case-insensitively). ``None`` when no declared source covers the
    URL — reported as ``crosslink_unresolved``, never guessed."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    match = _ISSUE_PATH.match(parts.path or "")
    if not match:
        return None
    host = (parts.hostname or "").lower()
    project = match.group("project").strip("/").lower()
    for source in sources:
        if str(source.get("host", "")).lower() != host:
            continue
        declared = source.get("project")
        if isinstance(declared, str) and declared.strip("/").lower() == project:
            return source, int(match.group("ref"))
    return None


# ---------------------------------------------------------------------------
# Finding program links in work
# ---------------------------------------------------------------------------


def find_program_refs(text: str, tracker_repo: str, tracker_host: str = "github.com") -> set[tuple[str, str]]:
    """Every program link in ``text``: ``("issue", "<n>")`` for a tracker
    issue, ``("item", "<id>")`` for a status-page anchor on a ``Program:``
    line. Empty when the text names nothing — the caller reports that, it
    does not guess."""
    if not text or "/" not in tracker_repo:
        return set()
    owner, name = tracker_repo.split("/", 1)
    refs: set[tuple[str, str]] = set()

    short = re.compile(
        rf"(?<![\w./-])(?:{re.escape(owner)}/)?{re.escape(name)}#(\d+)\b", re.IGNORECASE
    )
    refs.update(("issue", n) for n in short.findall(text))

    full = re.compile(
        rf"https?://{re.escape(tracker_host)}/{re.escape(owner)}/{re.escape(name)}/issues/(\d+)\b",
        re.IGNORECASE,
    )
    refs.update(("issue", n) for n in full.findall(text))

    for line in text.splitlines():
        match = re.match(r"^\s*Program\s*:\s*<?(\S+?)>?\s*$", line, re.IGNORECASE)
        if match:
            anchor = re.search(r"#item-([\w.-]+)$", match.group(1))
            if anchor:
                refs.add(("item", anchor.group(1)))
    return refs


def _item_index(raw: dict[str, Any]) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    by_id: dict[str, dict[str, Any]] = {}
    by_issue: dict[str, dict[str, Any]] = {}
    for item in raw.get("schedule", []):
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        by_id[item["id"]] = item
        if item.get("issue") is not None:
            by_issue[str(item["issue"])] = item
    return by_id, by_issue


def _parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _recent(item: WorkItem | dict[str, Any], now: datetime, window_days: int) -> bool:
    stamp = item.updated_at if isinstance(item, WorkItem) else item.get("updated_at")
    when = _parse_ts(stamp)
    return when is not None and now - when <= timedelta(days=window_days)


def _closing_refs(w: WorkItem, tracker_repo: str) -> set[tuple[str, str]]:
    """Tracker issues the work closes (``WorkItem.closes``), as program refs."""
    repo = tracker_repo.lower()
    refs: set[tuple[str, str]] = set()
    for key in w.closes or ():
        owner_repo, _, num = str(key).rpartition("#")
        if owner_repo.lower() == repo and num.isdigit():
            refs.add(("issue", num))
    return refs


def _attach(target: dict[str, Any], entry: dict[str, Any]) -> None:
    evidence = target.setdefault("evidence", {})
    entries = evidence.setdefault("work", [])
    entries.append(entry)
    entries.sort(key=lambda e: (str(e.get("repo")), str(e.get("kind")), str(e.get("number"))))


def _link_finding(c: infer.Candidate, w: WorkItem, item: dict[str, Any], tracker_repo: str) -> dict[str, Any]:
    issue = item.get("issue")
    reasons = [dict(r) for r in c.reasons]
    return {
        "kind": "link_proposed",
        "subject": w.key,
        "item": c.item,
        "confidence": c.confidence,
        "level": c.level,
        "source": c.source,
        "reasons": reasons,
        "evidence": reasons,  # the older name for the same list
        "detail": f"{w.key} most likely belongs to {c.item} ({c.level} confidence, "
        + ", ".join(r["cue"] for r in c.reasons)
        + "); proposed only, nothing is linked until someone agrees",
        "url": w.url,
        "suggested_ref": f"{tracker_repo}#{issue}" if issue is not None else None,
        "owner": item.get("owner"),
    }


def roll_up(
    raw: dict[str, Any],
    work: list[WorkItem],
    *,
    tracker_repo: str,
    tracker_host: str = "github.com",
    now: datetime,
    window_days: int = 14,
    prior_findings: list[dict[str, Any]] | None = None,
    mode: str = "propose",
    matcher: infer.ModelLinkMatcher | None = None,
) -> list[dict[str, Any]]:
    """Attach linked work to program items as evidence (mutating ``raw``)
    and return the ``unlinked_work`` and ``link_proposed`` findings.

    Evidence accumulates across cursor deltas: an observed work item first
    leaves every item's evidence (its links may have changed), then joins
    the item(s) it names now, or the item it is inferred to belong to. An
    inferred link is written only under ``mode="apply"`` and only when
    :func:`._infer.appliable` allows it; it carries ``linked_by``,
    ``confidence`` and ``reasons``. A prior ``unlinked_work`` finding stands
    until its work is observed linked, or ages out of the window.
    """
    by_id, by_issue = _item_index(raw)
    observed = {w.key for w in work}
    # A link can run either way: work names the item, or the item names the work.
    named_by: dict[str, list[dict[str, Any]]] = {}
    for item in by_id.values():
        tracker = item.get("tracker") if isinstance(item.get("tracker"), dict) else {}
        for key in tracker.get("work_links") or []:
            if isinstance(key, str) and item not in named_by.setdefault(key.lower(), []):
                named_by[key.lower()].append(item)

    for item in by_id.values():
        evidence = item.get("evidence")
        if isinstance(evidence, dict) and isinstance(evidence.get("work"), list):
            kept = [e for e in evidence["work"] if f"{e.get('repo')}#{e.get('number')}" not in observed]
            if len(kept) != len(evidence["work"]):
                evidence["work"] = kept

    unlinked: list[tuple[WorkItem, list[str]]] = []
    for w in work:
        if w.kind == "pr" and w.state == "closed":
            continue  # abandoned — neither evidence nor unlinked work
        targets: list[dict[str, Any]] = list(named_by.get(w.key.lower(), []))
        unbound: list[str] = []
        refs = find_program_refs(w.text, tracker_repo, tracker_host) | _closing_refs(w, tracker_repo)
        for kind, value in sorted(refs):
            target = by_issue.get(value) if kind == "issue" else by_id.get(value)
            if target is None:
                unbound.append(f"{kind} {value}")
            elif target not in targets:
                targets.append(target)
        if targets:
            if w.is_evidence:
                for target in targets:
                    _attach(target, w.evidence_entry())
            continue
        unlinked.append((w, unbound))

    # Inference over what is left: applied when strong enough, else proposed.
    ctx = infer.context(raw)
    findings: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    for w, unbound in unlinked:
        cands = infer.score(raw, w, tracker_repo=tracker_repo, ctx=ctx)
        if matcher is not None and infer.appliable(cands) is None:
            cands = infer.combine(cands, matcher.match(w, raw, ctx=ctx))
        best = infer.appliable(cands) if mode == "apply" and w.is_evidence else None
        if best is not None:
            entry = w.evidence_entry()
            entry.update(linked_by="inferred", confidence=best.confidence, source=best.source,
                         reasons=[dict(r) for r in best.reasons])
            _attach(by_id[best.item], entry)
            continue
        if not _recent(w, now, window_days):
            continue
        detail = (
            f"{'pull request' if w.kind == 'pr' else 'issue'} {w.key} names "
            + (f"{', '.join(unbound)}, which no program item tracks" if unbound else "no program item")
        )
        findings.append(
            {"kind": "unlinked_work", "subject": w.key, "detail": detail, "url": w.url, "updated_at": w.updated_at}
        )
        best = infer.proposable(cands)
        if best is not None:
            proposals.append(_link_finding(best, w, by_id[best.item], tracker_repo))

    fresh = {f["subject"] for f in findings}
    for prior in prior_findings or []:
        if not isinstance(prior, dict) or prior.get("kind") != "unlinked_work":
            continue
        subject = str(prior.get("subject"))
        if subject in fresh or subject in observed:
            continue  # recomputed this cycle (still unlinked, or now linked)
        if _recent(prior, now, window_days):
            findings.append(prior)

    standing = {str(f["subject"]) for f in findings}
    proposed = {p["subject"] for p in proposals}
    for prior in prior_findings or []:
        # A proposal for work not re-read this cycle stands while that work
        # stays unlinked; its text is not held, so it cannot be recomputed.
        if not isinstance(prior, dict) or prior.get("kind") != "link_proposed":
            continue
        subject = str(prior.get("subject"))
        if subject in standing and subject not in observed and subject not in proposed:
            proposals.append(prior)
    return findings + proposals


# ---------------------------------------------------------------------------
# Proposing a link for unlinked work (the scoring lives in ._infer)
# ---------------------------------------------------------------------------

#: Kept for callers of the older names; the values live in :mod:`._infer`.
TITLE_OVERLAP_THRESHOLD = infer.TERM_SHARE_THRESHOLD
MIN_PROPOSAL_CONFIDENCE = infer.PROPOSE_CONFIDENCE


def propose_links(
    raw: dict[str, Any], unlinked: list[WorkItem], *, tracker_repo: str,
    matcher: infer.ModelLinkMatcher | None = None,
) -> list[dict[str, Any]]:
    """A ``link_proposed`` finding per unlinked work item whose evidence
    points at one program item more than any other (see :mod:`._infer` for
    the cues and their weights). Nothing is written."""
    by_id, _ = _item_index(raw)
    if not unlinked or not by_id:
        return []
    ctx = infer.context(raw)
    out: list[dict[str, Any]] = []
    for w in unlinked:
        cands = infer.score(raw, w, tracker_repo=tracker_repo, ctx=ctx)
        if matcher is not None:
            cands = infer.combine(cands, matcher.match(w, raw, ctx=ctx))
        best = infer.proposable(cands)
        if best is not None:
            out.append(_link_finding(best, w, by_id[best.item], tracker_repo))
    return out


# ---------------------------------------------------------------------------
# Progress from evidence, and the update policy
# ---------------------------------------------------------------------------

#: ``evidence_state``: what kind of evidence an item has. ``evidence`` — work
#: is linked; ``no_evidence`` — nothing is linked (which is not the same as
#: "not started"); ``owner_word`` — no code can show this item's progress, so
#: only its owner can say.
EVIDENCE_STATES = ("evidence", "no_evidence", "owner_word")

#: Tracker labels that mark an item no code can show (``program.non_code_labels`` adds to it).
DEFAULT_NON_CODE_LABELS = ("non-code",)


def non_code_labels(program: dict[str, Any] | None) -> set[str]:
    extra = (program or {}).get("non_code_labels")
    labels = set(DEFAULT_NON_CODE_LABELS)
    if isinstance(extra, list):
        labels |= {str(x).lower() for x in extra if isinstance(x, str)}
    return labels


def is_non_code(item: dict[str, Any], labels: set[str]) -> bool:
    tracker = item.get("tracker") if isinstance(item.get("tracker"), dict) else {}
    return bool({str(x).lower() for x in tracker.get("labels") or []} & labels)


def _cites(entries: list[dict[str, Any]]) -> list[str]:
    return [e["url"] for e in entries if isinstance(e.get("url"), str) and e["url"]][:_MAX_CITES]


def confirmed(item: dict[str, Any]) -> dict[str, Any] | None:
    """The person's recorded word on delivery (``delivery_confirmed``), or ``None``."""
    word = item.get("delivery_confirmed")
    if isinstance(word, dict) and word.get("value") in DELIVERY_VALUES and isinstance(word.get("by"), str):
        return word
    return None


def assess(item: dict[str, Any], *, non_code: set[str] | None = None) -> dict[str, Any]:
    """What the evidence says about one item: a ``pct`` and a ``delivery``
    (each ``None`` when the evidence says nothing), the ``basis`` sentence,
    the ``evidence`` URLs it rests on, ``done_at`` when a person confirmed it
    done, the ``evidence_state``, and ``done_proposed`` when the evidence
    suggests done but no person has said so."""
    evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
    work = [e for e in (evidence.get("work") or []) if isinstance(e, dict)]
    issues = [e for e in work if e.get("kind") == "issue"]
    closed = [e for e in issues if e.get("state") == "closed"]
    merged = [e for e in work if e.get("kind") == "pr" and e.get("state") == "merged"]
    open_prs = [e for e in work if e.get("kind") == "pr" and e.get("state") == "open"]
    tracker = item.get("tracker") if isinstance(item.get("tracker"), dict) else {}
    own_closed = tracker.get("state") == "closed"
    inferred = [e for e in work if e.get("linked_by") == "inferred"]

    if work:
        state = "evidence"
    elif is_non_code(item, non_code if non_code is not None else set(DEFAULT_NON_CODE_LABELS)):
        state = "owner_word"
    else:
        state = "no_evidence"

    parts: list[str] = []
    if issues:
        parts.append(f"{len(closed)} of {len(issues)} linked issues closed")
    if merged:
        parts.append(f"{len(merged)} merged pull request{'s' if len(merged) != 1 else ''}")
    if open_prs:
        parts.append(f"{len(open_prs)} open pull request{'s' if len(open_prs) != 1 else ''}")
    if inferred:
        parts.append(f"{len(inferred)} of them linked by inference")
    cites = _cites(closed + merged + open_prs + [e for e in issues if e not in closed])

    word = confirmed(item)
    if word is not None and word["value"] == "done":
        sentence = f"confirmed by {word['by']}" + (f" on {str(word['at'])[:10]}" if word.get("at") else "")
        if word.get("note"):
            sentence += f": {word['note']}"
        return {
            "pct": 100, "delivery": "done", "basis": "; ".join([sentence, *parts]), "evidence": cites,
            "done_at": word.get("at"), "evidence_state": state, "done_proposed": False,
        }

    pct = None
    if issues:
        # Never 100 without a person's word: that is the owner's call.
        pct = min(95, (100 * len(closed)) // len(issues))
    if closed or merged or open_prs:
        delivery: str | None = "in_progress"
    elif issues:
        delivery = "not_started"
    else:
        delivery = None
    return {
        "pct": pct,
        "delivery": delivery,
        "basis": "; ".join(parts),
        "evidence": cites,
        "done_at": None,
        "evidence_state": state,
        "done_proposed": own_closed,
    }


def _proposal(kind: str, item: dict[str, Any], field: str, current: Any, proposed: Any, basis: str, cites: list[str], why: str) -> dict[str, Any]:
    return {
        "kind": kind,
        "subject": f"{item.get('id')}:{field}",
        "detail": f"{item.get('id')} {field}: evidence suggests {proposed!r} (now {current!r}); {why}",
        "item": item.get("id"),
        "field": field,
        "current": current,
        "proposed": proposed,
        "basis": basis,
        "evidence": cites,
        "owner": item.get("owner"),
    }


def apply_evidence(raw: dict[str, Any], *, mode: str, ts: str) -> list[dict[str, Any]]:
    """Apply (or propose) evidence-derived percent and delivery, and propose
    dates, for every schedule item. Mutates ``raw``; returns the proposal
    findings.

    Under ``apply`` a percent only rises and delivery only steps forward;
    anything else is proposed. Under ``propose`` everything is proposed. An
    applied change records ``progress_basis[field]`` = the basis sentence,
    the evidence URLs and the time — the citation every write carries.
    ``evidence_state`` is derived every pass (it is a reading, not a
    commitment). ``done`` is applied only from a person's
    ``delivery_confirmed``; a closed program issue proposes it and asks.
    Dates (``date`` / ``end``) are only ever proposed, for the owner.
    """
    mode = mode if mode in EVIDENCE_MODES else "propose"
    non_code = non_code_labels(raw.get("program") if isinstance(raw.get("program"), dict) else None)
    findings: list[dict[str, Any]] = []
    for item in raw.get("schedule", []):
        if not isinstance(item, dict):
            continue
        verdict = assess(item, non_code=non_code)
        basis, cites = verdict["basis"], verdict["evidence"]
        item["evidence_state"] = verdict["evidence_state"]

        for field, rank in (("pct", lambda v: v), ("delivery", lambda v: _DELIVERY_RANK.get(v, -1))):
            proposed = verdict[field]
            current = item.get(field)
            if proposed is None or proposed == current:
                continue
            forward = current is None or rank(proposed) > rank(current)
            if mode == "apply" and forward:
                item[field] = proposed
                item.setdefault("progress_basis", {})[field] = {
                    "value": proposed,
                    "basis": basis,
                    "evidence": cites,
                    "at": ts,
                }
            else:
                why = "the policy proposes only" if mode == "propose" else "a step backward is never applied"
                findings.append(_proposal("progress_proposal", item, field, current, proposed, basis, cites, why))

        if verdict["done_proposed"] and item.get("delivery") != "done":
            closed_basis = "; ".join(x for x in (f"program issue #{item.get('issue')} is closed", basis) if x)
            done = _proposal(
                "progress_proposal", item, "delivery", item.get("delivery"), "done", closed_basis, cites,
                "done needs a person to confirm the Done-when is met; asked of the owner",
            )
            done["subject"] = f"{item.get('id')}:delivery:done"
            findings.append(done)

        done_at = verdict.get("done_at")
        if verdict["delivery"] == "done" and done_at:
            field = "end" if "end" in item else "date" if "date" in item else None
            committed = item.get(field) if field else None
            finished = str(done_at)[:10]
            if committed and committed != finished:
                findings.append(
                    _proposal(
                        "date_proposal", item, field, committed, finished, basis, cites,
                        "dates are the owner's to change; proposed only",
                    )
                )
    return findings


__all__ = [
    "WORK_FINDING_KINDS",
    "DELIVERY_VALUES",
    "EVIDENCE_MODES",
    "WorkItem",
    "parse_tracker_crosslink",
    "declared_tracker_sources",
    "resolve_crosslink",
    "find_program_refs",
    "roll_up",
    "propose_links",
    "parse_work_links",
    "parse_repo_links",
    "parse_done_when",
    "parse_body_structure",
    "body_structure_fields",
    "is_unfilled",
    "TITLE_OVERLAP_THRESHOLD",
    "MIN_PROPOSAL_CONFIDENCE",
    "assess",
    "apply_evidence",
    "confirmed",
    "EVIDENCE_STATES",
    "non_code_labels",
]
