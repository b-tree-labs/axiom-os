# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Reviews that block a landing, read so the tier-1 fixer can repair what they found.

Which review blocks, and what answers it, are the shared action's rules
(``actions/rivet-land/scripts/rivet_findings.py``), which cannot import this package before a
release carries it; a test keeps the two the same. A formal changes-requested review holds a
landing whatever its words, so it is a finding too.

Off unless ``[fixer] review_findings = true`` and the ``llm`` fixer is on. On, a green, ready pull
request with an open finding is held (``changes_requested_by``) and carries the finding for the
fixer. The text is untrusted: only a review by someone who can write here is read, and it is only
ever data.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from axiom.extensions.builtins.release.lander.adapters import default_gh
from axiom.extensions.builtins.release.lander.config import LanderConfig
from axiom.extensions.builtins.release.lander.model import OpenPull, ReviewFinding

#: The diagnosis kind of a green pull request held by a review.
KIND = "review_finding"
_REVIEW_ID = re.compile(r"pullrequestreview-(\d+)$")

_WRITERS = {"OWNER", "MEMBER", "COLLABORATOR"}
_VERDICT = re.compile(r"\bverdict\b[^\w\n]*(?:is\b[^\w\n]*)?([^\n]{2,160})", re.I)
#: A verdict stands at the top of a review; the word further down is prose.
_TOP = 1500
_BLOCKS = re.compile(
    r"\bblock(?:s|ed|ing|er)?\b|\b(?:fix|change|changes|fixes)\b[^.;,]{0,30}\bbefore\b|\b(?:do not|don't|not ready to|cannot|can't) "
    r"(?:merge|land|ship)\b|\bneeds? (?:changes|fixes|work|a fix)\b|\b(?:request(?:ing)? changes|changes requested)\b", re.I)
_PASSES = re.compile(
    r"\bapproved?\b|\bwould merge\b|\b(?:good|ok|okay|ready|safe|fine) to (?:go|merge|land|ship)\b|\bfine\b|\blgtm\b|"
    r"\blooks good\b|\bclean\b|\b(?:nothing|no)\b[^.;,]{0,30}\b(?:block|fix|change)", re.I)
#: An opening line counts as a verdict only when it starts like one.
_OPENING = re.compile(r"(?:fix before merge|block(?:ed)?\b|do not merge|fine with nits|would merge|approved?\b|lgtm\b|clean\b)", re.I)
_MUST = re.compile(r"\((?:one|two|three|four|five|\d+) must-fix(?:es)?\b", re.I)
#: The code was passed; only the pull request's words were not.
_TEXT_ONLY = re.compile(r"\((?:description|title|wording) only\)", re.I)
_PATH = re.compile(r"[\w@.\-/\[\]()\\]*[\w\])]\.[A-Za-z][A-Za-z0-9]{0,5}\b")
_HUNK = re.compile(r"^@@ [^@]*@@.*$", re.M)


@dataclass(frozen=True)
class Finding:
    by: str
    verdict: str
    url: str
    commit: str
    body: str


def _said(body: str) -> str:
    """The words of the verdict: after "verdict", or the opening line when it is one."""
    top = (body or "")[:_TOP]
    found = _VERDICT.search(top)
    if found:
        return found.group(1)
    opening = next((line for line in top.splitlines() if line.strip(" #*_>")), "")
    opening = re.sub(r"^[\s#*_>]*(?:review\s*:\s*)?[\s*_]*", "", opening, flags=re.I)
    return opening if _OPENING.match(opening) else ""


def verdict(body: str) -> str:
    """``block``, ``pass``, or empty when the review states no verdict that can be read."""
    said = re.sub(r"[*_`]+", "", _said(body))
    if not said or _TEXT_ONLY.search(said):
        return "pass" if said else ""
    # The first clause is the verdict and the rest explains it: "fine with nits (one gap before ...)".
    first = re.split(r"[(.;]|\s[\u2014\u2013-]\s", said, maxsplit=1)[0]
    if _MUST.search(said):
        return "block"
    if re.search(r"\b(?:nothing|no)\b[^,]{0,30}\b(?:block|fix|change)", first, re.I):
        return "pass"
    return "block" if _BLOCKS.search(first) else "pass" if _PASSES.search(first) else ""


def _links(body: str, url: str) -> bool:
    return bool(url) and re.search(re.escape(url) + r"(?!\w)", body) is not None


def newest(reviews: Iterable[Mapping], writes: Callable[[str], bool] = lambda login: False) -> list[Finding]:
    """The blocking reviews that are their author's newest word. ``writes`` is asked about a
    person GitHub does not show as a writer: it hides a private membership from an app."""
    latest: dict[str, Finding | None] = {}
    for review in sorted(reviews, key=lambda r: str(r.get("submitted_at") or "")):
        who = str((review.get("user") or {}).get("login") or "")
        body, state = str(review.get("body") or ""), str(review.get("state") or "").upper()
        said = "pass" if state == "APPROVED" else verdict(body)
        if not who or not said:
            continue
        if str(review.get("author_association") or "").upper() not in _WRITERS and not writes(who):
            continue
        if said == "pass":
            latest[who] = None
            latest = {by: None if found and _links(body, found.url) else found for by, found in latest.items()}
        elif said == "block":
            words = _said(body)
            latest[who] = Finding(who, re.sub(r"[*_`]+", "", words).strip(" .:-")[:80], str(review.get("html_url") or ""),
                                  str(review.get("commit_id") or ""), body)
    return [finding for finding in latest.values() if finding]


def named(body: str, files: Iterable[str]) -> set[str]:
    """The files of a pull request that a review names, by path or by name."""
    words = {word.replace("\\", "").strip("()./") for word in _PATH.findall(body)}
    return {path for path in files if any(path == w or path.endswith("/" + w) for w in words)}


def _patches(files: object) -> dict[str, str] | None:
    """Each file's patch without line numbers, which move when the base does."""
    if not isinstance(files, list):
        return None
    return {str(f.get("filename")): _HUNK.sub("@@", str(f.get("patch") or f.get("sha") or "")) for f in files}


def answered(finding: Finding, before: Mapping[str, str], now: Mapping[str, str]) -> bool:
    changed = {path for path in before.keys() | now.keys() if before.get(path) != now.get(path)}
    about = named(finding.body, before.keys() | now.keys())
    return bool(changed & about) if about else bool(changed)


def writer(read: Callable[[str], object], repo: str) -> Callable[[str], bool]:
    """Whether a person can write to the repository, asked once each."""
    known: dict[str, bool] = {}

    def writes(login: str) -> bool:
        if login not in known:
            seen = None if login.endswith("[bot]") else read(f"repos/{repo}/collaborators/{login}/permission")
            known[login] = isinstance(seen, Mapping) and seen.get("permission") in {"admin", "write"}
        return known[login]

    return writes


def outstanding(read: Callable[[str], object], repo: str, number: int, base: str, head: str) -> tuple[list[Finding], bool]:
    """Findings nothing has answered yet, and whether everything could be read."""
    reviews = read(f"repos/{repo}/pulls/{number}/reviews?per_page=100")
    if not isinstance(reviews, list):
        return [], False
    left: list[Finding] = []
    now: dict[str, str] | None = None
    for finding in newest(reviews, writer(read, repo)):
        if finding.commit == head or not finding.commit:
            left.append(finding)
            continue
        if now is None:
            now = _patches(read(f"repos/{repo}/pulls/{number}/files?per_page=100"))
        seen = read(f"repos/{repo}/compare/{base}...{finding.commit}")
        before = _patches(seen.get("files")) if isinstance(seen, Mapping) else None
        # What cannot be compared (a commit that is gone) is not called fixed.
        if now is None or before is None or not answered(finding, before, now):
            left.append(finding)
    return left, True


def enabled(config: LanderConfig) -> bool:
    """The key is on, and so is the fixer that would do the work."""
    from axiom.extensions.builtins.release.llm_fixer import load_settings

    if config.fix_provider != "llm":
        return False
    settings = load_settings(config.source or None)
    return settings.enabled and settings.review_findings


def _places(comments: object, finding: Finding) -> tuple[tuple[str, int, str], ...]:
    """The review's own inline comments: file, line and words."""
    found = _REVIEW_ID.search(finding.url)
    if not found or not isinstance(comments, list):
        return ()
    return tuple(
        (str(c.get("path") or ""), int(c.get("line") or c.get("original_line") or 0), str(c.get("body") or ""))
        for c in comments
        if str(c.get("pull_request_review_id")) == found.group(1)
        and str((c.get("user") or {}).get("login") or "") == finding.by
    )


def attach(pulls: list[OpenPull], config: LanderConfig, repo: str, run: Callable[[list[str]], str] | None = None) -> list[OpenPull]:
    """The same pulls; a green, ready one with open findings carries them and is held by them.

    Reviews that cannot be read hold the landing too: unread is never "no finding".
    """
    if not enabled(config):
        return pulls
    run = run or default_gh
    formal = "Verdict: changes requested\n\n"

    def read(path: str) -> object:
        try:
            data = json.loads(run(["api", path]) or "null")
        except Exception:  # noqa: BLE001 - None is "could not be read", and that holds
            return None
        if "/reviews?" in path and isinstance(data, list):
            return [
                {**row, "body": formal + str(row.get("body") or "")}
                if str(row.get("state") or "").upper() == "CHANGES_REQUESTED"
                else row
                for row in data
            ]
        return data

    out = []
    for pull in pulls:
        if not pull.draft and pull.checks == "passing":
            left, known = outstanding(read, repo, pull.number, pull.base_ref, pull.head_sha)
            if not known:
                pull = replace(pull, reviews_unread=True)
            elif left:
                comments = read(f"repos/{repo}/pulls/{pull.number}/comments?per_page=100")
                found = tuple(
                    ReviewFinding(f.by, f.url, f.commit, f.body.removeprefix(formal), _places(comments, f)) for f in left
                )
                by = dict.fromkeys((*pull.changes_requested_by, *(f.by for f in found)))
                pull = replace(pull, review_findings=found, changes_requested_by=tuple(by))
        out.append(pull)
    return out
