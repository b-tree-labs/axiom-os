# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Which program item a piece of unlinked work belongs to, with its reasons.

Work that names a program item is linked explicitly by :mod:`._work`. For the
rest, this module scores every item and returns the candidates, each with a
``confidence`` (0..1) and the ``reasons`` it rests on: one entry per cue,
``{cue, weight, detail}``, so a person can see why.

**Deterministic cues first.** All of them come from what the cycle already
holds; nothing is read.

========================  ======  ==================================================
cue                    weight  what it is
========================  ======  ==================================================
``item_number``           0.6     prose names the tracker issue: "program item 42",
                                  "tracker issue 42", "item #42"
``cross_reference``       0.6     the work names the item's id, or work already linked
                                  to the item
``branch``                0.6     the branch names the item id or ``item-42`` /
                                  ``tracker-42`` / ``program-42``
``title_terms``           ≤0.5    weighted share of the work title's terms that the
                                  item's title shares (rare terms count for more)
``done_when_terms``       ≤0.3    the same, against the item's Done-when line
``milestone``             0.3     the same milestone
``same_repo``             0.2     the repository already has work linked to the item
``item_repo``             ≤0.2    the item's body links to the repository, or to issues
                                  in it; split between the items that do
``lane_repo``             0.15    the repository is declared for the item's lane
                                  (``lanes[].repos``)
``owner``                 0.15    the author is the item's owner (their account on the
                                  tracker system)
``labels``                ≤0.2    shared labels other than generic ones
========================  ======  ==================================================

``item_number``, ``cross_reference``, ``branch``, ``title_terms`` and
``done_when_terms`` are **specific**: they say something about this item and
no other. The rest are **context**. A candidate's confidence is the sum of
its weights, capped at 1.

**Apply or propose.** A link is *appliable* (written as evidence under
``program.evidence_updates = "apply"``) only when the best candidate reaches
:data:`APPLY_CONFIDENCE`, beats the runner-up by :data:`APPLY_MARGIN`, and
rests on a specific cue: context alone never writes a link however much of
it there is. Otherwise the best candidate at :data:`PROPOSE_CONFIDENCE` or
above, strictly ahead of the next, is a ``link_proposed`` finding.

**The model-backed matcher** (:class:`ModelLinkMatcher`) takes only work the
cues left with no proposal. It sees the work's title and branch and the
candidate items' titles and Done-when lines, never a body, and answers one
item (or none) with a confidence and a reason. Its answer alone is capped at
:data:`MODEL_ONLY_CAP`, below the apply threshold, so a model guess is always
a proposal for a person. It runs through the platform's model gateway, local
only when the program or the workspace says so (ADR-293), within a per-cycle
call budget, and remembers each answer per work item and update time.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

#: A link at or above this, with a specific cue and a clear margin, is applied.
APPLY_CONFIDENCE = 0.8
#: How far the best candidate must lead the next for a link to be applied.
APPLY_MARGIN = 0.2
#: The least confidence a proposal needs.
PROPOSE_CONFIDENCE = 0.3
#: A model's answer with no deterministic cue behind it never exceeds this.
MODEL_ONLY_CAP = 0.7

W_ITEM_NUMBER = 0.6
W_CROSS_REF = 0.6
W_BRANCH = 0.6
W_TITLE = 0.5
W_DONE_WHEN = 0.3
W_MILESTONE = 0.3
W_SAME_REPO = 0.2
W_ITEM_REPO = 0.2
W_LANE_REPO = 0.15
W_OWNER = 0.15
W_LABEL = 0.1
W_LABELS_MAX = 0.2
#: A title or Done-when match below this share is no evidence.
TERM_SHARE_THRESHOLD = 0.34

SPECIFIC_CUES = frozenset(
    {"item_number", "cross_reference", "branch", "title_terms", "done_when_terms"}
)

#: Labels too common to say which item a piece of work belongs to.
GENERIC_LABELS = frozenset(
    {
        "bug",
        "enhancement",
        "documentation",
        "docs",
        "question",
        "duplicate",
        "invalid",
        "wontfix",
        "help wanted",
        "good first issue",
        "dependencies",
        "chore",
        "feature",
        "epic",
    }
)
_STOPWORDS = frozenset(
    {
        "with",
        "from",
        "into",
        "that",
        "this",
        "when",
        "then",
        "than",
        "them",
        "they",
        "have",
        "will",
        "should",
        "would",
        "could",
        "about",
        "after",
        "before",
        "over",
        "under",
        "make",
        "more",
        "most",
        "some",
        "only",
        "also",
        "each",
        "every",
        "what",
        "which",
        "where",
        "while",
        "their",
        "there",
        "these",
        "those",
        "does",
        "done",
        "both",
        "used",
        "uses",
        "using",
        "via",
        "and",
        "the",
        "for",
        "add",
        "adds",
        "new",
        "fix",
        "fixes",
        "its",
        "not",
        "one",
        "two",
        "lane",
        "epic",
        "work",
        "program",
        "item",
    }
)
_TERM = re.compile(r"[a-z][a-z0-9]+")


def terms(text: str) -> set[str]:
    """Content terms of ``text``: lowercase words of three letters or more,
    stopwords out, a trailing plural ``s`` folded."""
    out: set[str] = set()
    for t in _TERM.findall(text.lower()):
        if len(t) < 3 or t in _STOPWORDS:
            continue
        if len(t) > 4 and t.endswith("s") and not t.endswith("ss"):
            t = t[:-1]
        out.add(t)
    return out


@dataclass(frozen=True)
class Candidate:
    """One program item a piece of work may belong to."""

    work: str
    item: str
    confidence: float
    reasons: tuple[dict[str, Any], ...]
    source: str = "deterministic"  # "deterministic" | "model" | "both"

    @property
    def specific(self) -> bool:
        return any(r.get("cue") in SPECIFIC_CUES for r in self.reasons)

    @property
    def level(self) -> str:
        return "high" if self.confidence >= 0.6 else "medium" if self.confidence >= 0.4 else "low"


# ---------------------------------------------------------------------------
# What the program knows about each item
# ---------------------------------------------------------------------------


@dataclass
class _Profile:
    item_id: str
    issue: str | None
    title_terms: set[str]
    done_when_terms: set[str]
    lane: str | None
    milestone: str | None
    labels: set[str]
    owner_accounts: set[str]
    rejected: set[str]
    repos: set[str] = field(default_factory=set)
    title: str = ""
    done_when: str = ""


@dataclass
class _Context:
    profiles: dict[str, _Profile]
    by_issue: dict[str, str]
    lane_repos: dict[str, set[str]]
    linked_work: dict[str, set[str]] = field(default_factory=dict)
    linked_repos: dict[str, set[str]] = field(default_factory=dict)
    repo_items: dict[str, set[str]] = field(default_factory=dict)
    idf: dict[str, float] = field(default_factory=dict)


def _tracker(item: dict[str, Any]) -> dict[str, Any]:
    tracker = item.get("tracker")
    return tracker if isinstance(tracker, dict) else {}


def context(raw: dict[str, Any]) -> _Context:
    """Profiles of every schedule item plus the program-wide lookups the
    cues need. Built once per cycle."""
    people = {
        p.get("principal"): p
        for p in raw.get("people") or []
        if isinstance(p, dict) and p.get("principal")
    }
    profiles: dict[str, _Profile] = {}
    by_issue: dict[str, str] = {}
    for item in raw.get("schedule") or []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        tracker = _tracker(item)
        title = " ".join(
            str(p)
            for p in (item.get("label"), item.get("name"), tracker.get("title"))
            if isinstance(p, str)
        )
        done_when = tracker.get("done_when") if isinstance(tracker.get("done_when"), str) else ""
        accounts = (people.get(item.get("owner")) or {}).get("accounts") or {}
        profile = _Profile(
            item_id=item["id"],
            issue=str(item["issue"]) if item.get("issue") is not None else None,
            title_terms=terms(title),
            done_when_terms=terms(done_when),
            lane=item.get("lane") if isinstance(item.get("lane"), str) else None,
            milestone=tracker.get("milestone")
            if isinstance(tracker.get("milestone"), str)
            else None,
            labels={str(label).lower() for label in tracker.get("labels") or []} - GENERIC_LABELS,
            owner_accounts={str(v).lower() for v in accounts.values() if isinstance(v, str) and v}
            if isinstance(accounts, dict)
            else set(),
            rejected={
                str(k).lower() for k in item.get("rejected_links") or [] if isinstance(k, str)
            },
            repos={str(r).lower() for r in tracker.get("repos") or [] if isinstance(r, str)}
            | {
                str(k).lower().rsplit("#", 1)[0]
                for k in tracker.get("work_links") or []
                if isinstance(k, str)
            },
            title=str(tracker.get("title") or item.get("label") or ""),
            done_when=done_when,
        )
        profiles[item["id"]] = profile
        if profile.issue is not None:
            by_issue[profile.issue] = item["id"]
    lane_repos: dict[str, set[str]] = {}
    for lane in raw.get("lanes") or []:
        if isinstance(lane, dict) and isinstance(lane.get("id"), str):
            lane_repos[lane["id"]] = {
                str(r).lower() for r in lane.get("repos") or [] if isinstance(r, str)
            }
    ctx = _Context(profiles=profiles, by_issue=by_issue, lane_repos=lane_repos)
    for p in profiles.values():
        for repo in p.repos:
            ctx.repo_items.setdefault(repo, set()).add(p.item_id)
    for item in raw.get("schedule") or []:
        if not isinstance(item, dict) or item.get("id") not in profiles:
            continue
        evidence = item.get("evidence") if isinstance(item.get("evidence"), dict) else {}
        for entry in evidence.get("work") or []:
            if isinstance(entry, dict):
                ctx.linked_work.setdefault(
                    f"{entry.get('repo')}#{entry.get('number')}".lower(), set()
                ).add(item["id"])
                ctx.linked_repos.setdefault(str(entry.get("repo")).lower(), set()).add(item["id"])
    # Rare terms say more: weight each by its inverse document frequency over
    # the items' titles and Done-when lines.
    n = max(1, len(profiles))
    df: dict[str, int] = {}
    for p in profiles.values():
        for t in p.title_terms | p.done_when_terms:
            df[t] = df.get(t, 0) + 1
    ctx.idf = {t: math.log(1 + n / c) for t, c in df.items()}
    return ctx


# ---------------------------------------------------------------------------
# Cues
# ---------------------------------------------------------------------------

_ITEM_NUMBER = re.compile(
    r"\b(?:program|tracker)\s+(?:item|issue|epic)?\s*#?(\d+)\b|\bitem\s+#(\d+)\b", re.IGNORECASE
)
_BRANCH_NUMBER = re.compile(
    r"(?:^|[/_-])(?:item|tracker|program)[-_]?(\d+)(?:$|[/_-])", re.IGNORECASE
)


def _work_refs(w: Any) -> set[str]:
    refs: set[str] = set()
    text = w.text or ""
    for owner_repo, num in re.findall(r"(?<![\w.-])([\w.-]+/[\w.-]+)#(\d+)\b", text):
        refs.add(f"{owner_repo}#{num}".lower())
    for num in re.findall(r"(?<![\w/#])#(\d+)\b", text):
        refs.add(f"{w.repo}#{num}".lower())
    for owner_repo, num in re.findall(
        r"https?://[^/\s]+/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)\b", text
    ):
        refs.add(f"{owner_repo}#{num}".lower())
    for key in getattr(w, "closes", ()) or ():
        refs.add(str(key).lower())
    refs.discard(w.key.lower())
    return refs


def _share(
    work_terms: set[str], item_terms: set[str], idf: dict[str, float]
) -> tuple[float, list[str]]:
    """The IDF-weighted share of the work's terms the item also has."""
    common = work_terms & item_terms
    if not common or not work_terms:
        return 0.0, []
    default = max(idf.values(), default=1.0)
    total = sum(idf.get(t, default) for t in work_terms)
    shared = sum(idf.get(t, default) for t in common)
    return (shared / total if total else 0.0), sorted(common)


def _id_mentioned(item_id: str, haystack: str) -> bool:
    return (
        len(item_id) >= 4
        and any(ch in item_id for ch in "-_0123456789")
        and re.search(rf"(?<![\w-]){re.escape(item_id.lower())}(?![\w])", haystack) is not None
    )


def _cues(
    w: Any,
    p: _Profile,
    ctx: _Context,
    *,
    title_terms: set[str],
    numbers: set[str],
    refs: set[str],
    branch: str,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if p.issue is not None and p.issue in numbers:
        out.append(
            {
                "cue": "item_number",
                "weight": W_ITEM_NUMBER,
                "detail": f"names program item {p.issue}",
            }
        )
    via = sorted(r for r in refs if p.item_id in ctx.linked_work.get(r, ()))
    if via or _id_mentioned(p.item_id, (w.text or "").lower()):
        detail = (
            f"references {', '.join(via)}, already evidence for {p.item_id}"
            if via
            else f"names {p.item_id}"
        )
        out.append({"cue": "cross_reference", "weight": W_CROSS_REF, "detail": detail})
    if branch and (
        _id_mentioned(p.item_id, branch)
        or (p.issue is not None and p.issue in set(_BRANCH_NUMBER.findall(branch)))
    ):
        out.append(
            {"cue": "branch", "weight": W_BRANCH, "detail": f"branch {branch} names {p.item_id}"}
        )
    share, common = _share(title_terms, p.title_terms, ctx.idf)
    if share >= TERM_SHARE_THRESHOLD:
        out.append(
            {
                "cue": "title_terms",
                "weight": round(W_TITLE * share, 2),
                "terms": common,
                "detail": f"title shares {', '.join(common)} ({share:.2f} of its weight)",
            }
        )
    share, common = _share(title_terms, p.done_when_terms, ctx.idf)
    if share >= TERM_SHARE_THRESHOLD:
        out.append(
            {
                "cue": "done_when_terms",
                "weight": round(W_DONE_WHEN * share, 2),
                "terms": common,
                "detail": f"title shares {', '.join(common)} with the Done-when line ({share:.2f})",
            }
        )
    if w.milestone and p.milestone and w.milestone.lower() == p.milestone.lower():
        out.append(
            {
                "cue": "milestone",
                "weight": W_MILESTONE,
                "detail": f"same milestone {p.milestone!r}",
            }
        )
    if p.item_id in ctx.linked_repos.get(w.repo.lower(), ()):
        out.append(
            {
                "cue": "same_repo",
                "weight": W_SAME_REPO,
                "detail": f"{w.repo} already has work linked to {p.item_id}",
            }
        )
    naming = ctx.repo_items.get(w.repo.lower(), set())
    if p.item_id in naming:
        out.append(
            {
                "cue": "item_repo",
                "weight": round(W_ITEM_REPO / len(naming), 2),
                "detail": f"{p.item_id} links to {w.repo}"
                + (f" (one of {len(naming)} items that do)" if len(naming) > 1 else ""),
            }
        )
    if p.lane and w.repo.lower() in ctx.lane_repos.get(p.lane, ()):
        out.append(
            {
                "cue": "lane_repo",
                "weight": W_LANE_REPO,
                "detail": f"{w.repo} is declared for lane {p.lane}",
            }
        )
    author = (getattr(w, "author", None) or "").lower()
    if author and author in p.owner_accounts:
        out.append(
            {
                "cue": "owner",
                "weight": W_OWNER,
                "detail": f"authored by the item's owner ({author})",
            }
        )
    shared = sorted({label.lower() for label in w.labels} - GENERIC_LABELS & p.labels)
    if shared:
        out.append(
            {
                "cue": "labels",
                "weight": min(W_LABELS_MAX, W_LABEL * len(shared)),
                "shared": shared,
                "detail": f"shared labels {', '.join(shared)}",
            }
        )
    return out


def score(
    raw: dict[str, Any], w: Any, *, tracker_repo: str = "", ctx: _Context | None = None
) -> list[Candidate]:
    """Every item the deterministic cues connect ``w`` to, best first.
    ``tracker_repo`` is unused today and kept for symmetry with the link finders."""
    ctx = ctx or context(raw)
    text = w.text or ""
    title = text.split("\n", 1)[0]
    branch = (getattr(w, "branch", None) or "").lower()
    title_terms = terms(title) | terms(branch.replace("/", " ").replace("-", " ").replace("_", " "))
    numbers = {a or b for a, b in _ITEM_NUMBER.findall(text)}
    refs = _work_refs(w)
    key = w.key.lower()
    out: list[Candidate] = []
    for p in ctx.profiles.values():
        if key in p.rejected:
            continue
        reasons = _cues(
            w, p, ctx, title_terms=title_terms, numbers=numbers, refs=refs, branch=branch
        )
        if reasons:
            confidence = round(min(1.0, sum(r["weight"] for r in reasons)), 2)
            out.append(
                Candidate(work=w.key, item=p.item_id, confidence=confidence, reasons=tuple(reasons))
            )
    out.sort(key=lambda c: (-c.confidence, c.item))
    return out


def appliable(cands: list[Candidate]) -> Candidate | None:
    """The best candidate when it may be written as a link, else ``None``."""
    if not cands:
        return None
    best = cands[0]
    runner = cands[1].confidence if len(cands) > 1 else 0.0
    if (
        best.confidence >= APPLY_CONFIDENCE
        and best.confidence - runner >= APPLY_MARGIN
        and best.specific
    ):
        return best
    return None


def proposable(cands: list[Candidate]) -> Candidate | None:
    """The best candidate when it is worth a proposal, else ``None`` (too weak, or tied)."""
    if not cands or cands[0].confidence < PROPOSE_CONFIDENCE:
        return None
    if len(cands) > 1 and cands[1].confidence >= cands[0].confidence:
        return None
    return cands[0]


# ---------------------------------------------------------------------------
# The model-backed matcher
# ---------------------------------------------------------------------------

_SYSTEM = (
    "You match one piece of software work (a pull request or issue) to the program item it advances. "
    'Answer with JSON only: {"item": "<id>" or null, "confidence": 0..1, "reason": "<one sentence>"}. '
    "Pick an item only when the work clearly advances it; when none fits, answer null. "
    "Use only the ids listed."
)
#: How many candidate items the model is shown for one piece of work.
MODEL_CANDIDATES = 12
#: How many model calls one cycle may make, by default.
DEFAULT_MAX_CALLS = 25
#: How many answers the cache keeps.
CACHE_LIMIT = 2000


def _shortlist(w: Any, ctx: _Context, limit: int) -> list[_Profile]:
    """The items most worth showing the model: any term overlap, the lane's
    declared repositories, rare terms first."""
    title = (w.text or "").split("\n", 1)[0]
    branch = (getattr(w, "branch", None) or "").lower()
    wt = terms(title) | terms(branch.replace("/", " ").replace("-", " ").replace("_", " "))
    scored: list[tuple[float, str, _Profile]] = []
    for p in ctx.profiles.values():
        overlap = sum(ctx.idf.get(t, 0.0) for t in wt & (p.title_terms | p.done_when_terms))
        lane = (
            0.5
            if (p.lane and w.repo.lower() in ctx.lane_repos.get(p.lane, ()))
            or w.repo.lower() in p.repos
            else 0.0
        )
        if overlap or lane:
            scored.append((overlap + lane, p.item_id, p))
    scored.sort(key=lambda row: (-row[0], row[1]))
    return [p for _, _, p in scored[:limit]]


class ModelLinkMatcher:
    """Asks a model which item a piece of work belongs to.

    ``complete(system, prompt) -> str`` is the model call; production builds it
    over the gateway (:func:`build_matcher`), tests pass a fake. ``cache`` maps
    a work key to its last answer and the work's ``updated_at`` so unchanged
    work is never asked twice. ``max_calls`` bounds one cycle. A failure, an
    unreadable answer or an unknown id links nothing and never raises.
    """

    def __init__(
        self,
        complete: Callable[[str, str], str],
        *,
        max_calls: int = DEFAULT_MAX_CALLS,
        cache: dict[str, Any] | None = None,
    ) -> None:
        self._complete = complete
        self.max_calls = max_calls
        self.calls = 0
        self.failures = 0
        self.cache = cache if cache is not None else {}

    def _prompt(self, w: Any, shortlist: list[_Profile]) -> str:
        title = (w.text or "").split("\n", 1)[0][:300]
        lines = [
            f"Work: {w.repo} {('pull request' if w.kind == 'pr' else 'issue')} #{w.number}: {title}"
        ]
        branch = getattr(w, "branch", None)
        if branch:
            lines.append(f"Branch: {branch}")
        lines.append("Program items:")
        for p in shortlist:
            row = f"- {p.item_id}: {p.title[:200]}"
            if p.done_when:
                row += f" (Done when: {p.done_when[:200]})"
            lines.append(row)
        return "\n".join(lines)

    def match(
        self, w: Any, raw: dict[str, Any], *, ctx: _Context | None = None
    ) -> Candidate | None:
        ctx = ctx or context(raw)
        cached = self.cache.get(w.key)
        if isinstance(cached, dict) and cached.get("updated_at") == w.updated_at:
            return self._candidate(w, cached, ctx)
        shortlist = _shortlist(w, ctx, MODEL_CANDIDATES)
        if not shortlist or self.calls >= self.max_calls:
            return None
        self.calls += 1
        try:
            reply = self._complete(_SYSTEM, self._prompt(w, shortlist))
            answer = _parse(reply)
        except Exception:  # noqa: BLE001 - a failed model call links nothing
            self.failures += 1
            return None
        if answer is None:
            self.failures += 1
            return None
        answer["updated_at"] = w.updated_at
        if len(self.cache) >= CACHE_LIMIT:
            self.cache.pop(next(iter(self.cache)))
        self.cache[w.key] = answer
        return self._candidate(w, answer, ctx)

    @staticmethod
    def _candidate(w: Any, answer: dict[str, Any], ctx: _Context) -> Candidate | None:
        item = answer.get("item")
        if not isinstance(item, str) or item not in ctx.profiles:
            return None
        if w.key.lower() in ctx.profiles[item].rejected:
            return None
        try:
            confidence = max(0.0, min(1.0, float(answer.get("confidence") or 0.0)))
        except (TypeError, ValueError):
            return None
        reason = str(answer.get("reason") or "").strip()[:300] or "the model matched the titles"
        return Candidate(
            work=w.key,
            item=item,
            confidence=round(min(MODEL_ONLY_CAP, confidence), 2),
            reasons=(
                {"cue": "model", "weight": round(confidence, 2), "detail": f"model: {reason}"},
            ),
            source="model",
        )


def _parse(reply: Any) -> dict[str, Any] | None:
    if not isinstance(reply, str):
        return None
    match = re.search(r"\{.*\}", reply, re.DOTALL)
    if not match:
        return None
    try:
        answer = json.loads(match.group(0))
    except ValueError:
        return None
    return answer if isinstance(answer, dict) and "item" in answer else None


def combine(det: list[Candidate], model: Candidate | None) -> list[Candidate]:
    """Fold a model answer into the deterministic candidates. Agreement with a
    deterministic candidate adds the model's reason and a third of its weight;
    a model-only answer stays capped (it is a proposal, never a write)."""
    if model is None:
        return det
    out: list[Candidate] = []
    merged = False
    for c in det:
        if c.item == model.item:
            bonus = round(model.reasons[0]["weight"] / 3, 2)
            out.append(
                Candidate(
                    work=c.work,
                    item=c.item,
                    confidence=round(min(1.0, c.confidence + bonus), 2),
                    reasons=c.reasons + model.reasons,
                    source="both",
                )
            )
            merged = True
        else:
            out.append(c)
    if not merged:
        out.append(model)
    out.sort(key=lambda c: (-c.confidence, c.item))
    return out


# ---------------------------------------------------------------------------
# Building the matcher from the program's declaration
# ---------------------------------------------------------------------------

#: ``program.link_inference.model``: ``off`` (default), ``local`` (a local
#: placement only), or ``any`` (whatever the gateway routes to; still local
#: when the workspace is local-only).
MODEL_MODES = ("off", "local", "any")


def _workspace_local_only() -> bool:
    from axiom.llm.router import _workspace_local_only as declared

    return declared()


def _gateway() -> Any:
    from axiom.llm.gateway import Gateway

    return Gateway()


def build_matcher(
    program: dict[str, Any], *, cache: dict[str, Any] | None = None
) -> ModelLinkMatcher | None:
    """The matcher the program declares, or ``None``.

    Off unless ``program.link_inference.model`` says ``local`` or ``any``. A
    local-only workspace (``routing.local_only``, ADR-293) forces the local
    route whatever the program says; the gateway refuses a hosted provider for
    it before anything is sent."""
    conf = program.get("link_inference") if isinstance(program.get("link_inference"), dict) else {}
    mode = conf.get("model", "off")
    if mode not in ("local", "any"):
        return None
    local = mode == "local" or _workspace_local_only()
    tier = "export_controlled" if local else "any"
    budget = conf.get("max_calls")
    budget = budget if isinstance(budget, int) and budget >= 0 else DEFAULT_MAX_CALLS
    gateway_box: list[Any] = []

    def complete(system: str, prompt: str) -> str:
        if not gateway_box:
            gateway_box.append(_gateway())
        resp = gateway_box[0].complete_with_tools(
            [{"role": "user", "content": prompt}],
            system=system,
            task="classification",
            routing_tier=tier,
            max_tokens=200,
        )
        if getattr(resp, "success", True) is False:
            raise RuntimeError(getattr(resp, "error", None) or "the model call failed")
        return getattr(resp, "text", "") or ""

    return ModelLinkMatcher(complete, max_calls=budget, cache=cache)


# ---------------------------------------------------------------------------
# Measuring against a labelled set
# ---------------------------------------------------------------------------


def _prf(predicted: set[tuple[str, str]], gold: set[tuple[str, str]]) -> dict[str, Any]:
    hit = len(predicted & gold)
    precision = hit / len(predicted) if predicted else 0.0
    recall = hit / len(gold) if gold else 0.0
    return {
        "predicted": len(predicted),
        "correct": hit,
        "gold": len(gold),
        "precision": round(precision, 3),
        "recall": round(recall, 3),
    }


def evaluate(
    raw: dict[str, Any], work: Iterable[Any], gold: set[tuple[str, str]], *, tracker_repo: str = ""
) -> dict[str, Any]:
    """Precision and recall of the deterministic part against labelled
    ``(work key, item id)`` pairs: once for links it would apply, once for
    everything it would at least propose."""
    ctx = context(raw)
    applied: set[tuple[str, str]] = set()
    proposed: set[tuple[str, str]] = set()
    for w in work:
        cands = score(raw, w, tracker_repo=tracker_repo, ctx=ctx)
        best = appliable(cands)
        if best is not None:
            applied.add((w.key, best.item))
        best = proposable(cands)
        if best is not None:
            proposed.add((w.key, best.item))
    return {"applied": _prf(applied, gold), "proposed": _prf(proposed | applied, gold)}


__all__ = [
    "APPLY_CONFIDENCE",
    "APPLY_MARGIN",
    "PROPOSE_CONFIDENCE",
    "MODEL_ONLY_CAP",
    "MODEL_MODES",
    "SPECIFIC_CUES",
    "Candidate",
    "ModelLinkMatcher",
    "appliable",
    "build_matcher",
    "combine",
    "context",
    "evaluate",
    "proposable",
    "score",
    "terms",
]
