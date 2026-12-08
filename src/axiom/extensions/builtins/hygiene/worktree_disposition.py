# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What each worktree needs: remove it, preserve it, open its PR, or leave it.

:mod:`worktrees` answers one question, "is this worktree stale?", from evidence about
the branch (deleted on origin, ancestor of main, PR merged or closed). A workspace
that has piled up worktrees needs a different answer, because most of what piles up
is not "stale" in that sense, and the checks that do fire can be wrong:

* a squash-merged or rebased branch is not an ancestor of main, and has no merged PR
  when it landed by another route, so it looks like live work forever;
* a CLOSED pull request is not evidence the work landed (it may have been abandoned
  with unique commits), yet S4 treats it as stale;
* hundreds of tool-generated files (``.axi/``, ``runtime/``, ``node_modules``,
  ``.testmondata``, hooks a tool installed) make a finished worktree read as dirty;
* hundreds of unstaged deletions (a half-finished checkout or sparse cone) read as
  work, and are not;
* commits on no remote ref are the one thing removal would lose, and nothing said so;
* work that was pushed but never put in a pull request sits for weeks, unowned.

The rules, each citing its evidence (never "looks old" alone):

  W1  Landed by patch: every commit has a patch-equivalent on the default branch
      (``git cherry`` shows no ``+``). Squash and rebase merges land here.
  W2  Landed by content: the branch's whole diff reverse-applies cleanly to the
      default branch's tree, so main already contains it. Catches a squash that
      changed shape, and work redone by hand.
  W3  Closed or merged PR is not a landing. Only W1 and W2 prove one.
  W4  Tool-generated files are not work (:data:`TOOL_DIRT`); unstaged deletions with
      nothing else are not work either, and restoring them loses nothing.
  W5  Commits on no remote ref, or real uncommitted changes that main does not
      contain, are unpreserved work: the action is ``preserve`` (push), never remove.
  W6  Pushed, unique, no pull request, idle past the limit: ``open_pr``. A closed pull
      request with unique work is ``review``.
  W7  Modified within the activity window: ``active``. A sibling session may be using
      it; nothing touches it.
  W8  Detached, service, anchor or bound worktrees are ``keep``: they are not feature
      work and something imports from them.
  W9  A repo with more linked worktrees than its budget is a finding in itself.

Added after a walk of a real pile, where each of these had to be decided by hand:

  W3  (refined) A MERGED pull request whose recorded head is this exact tip is a
      landing: the branch cannot have moved since. A squash that main later rewrote
      defeats W1 and W2, and this still proves it.
  W2  (extended) An uncommitted edit is judged hunk by hunk: if each hunk
      reverse-applies to the default branch, main already has the edit, however much
      the rest of the file has moved.
  W4  (extended) A rebuild of committed build output (hashed bundles swapped in
      pairs, and the page that names them) is not work; nor is a scratch log at the
      root, nor test-selection data.
  W8  (amended) Detached is not a reason to keep. A detached worktree is assessed by
      its HEAD; only a service or anchor tree, a tree a virtualenv imports from, or a
      tree a process is running in is kept.
  W10 A merge stopped part-way, whose two sides are both in the default branch, holds
      derived content. Only a conflict someone resolved, or an edit outside the
      conflicted files, is work.

The default branch is fetched before anything is judged: a landing an hour old counts.

The deterministic rules decide. A local model may add one advisory line for a
``review`` or ``open_pr`` worktree (:func:`judge_worktrees`); it never turns a keep
into a removal, and with no model configured the deterministic result stands.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from .worktrees import (
    WorktreeInfo,
    _default_branch,
    editable_bindings,
    list_worktrees,
)

_log = logging.getLogger("axiom.hygiene.worktree_disposition")

REMOVE = "remove"
PRESERVE = "preserve"
OPEN_PR = "open_pr"
REVIEW = "review"
ACTIVE = "active"
KEEP = "keep"
ACTIONS = (REMOVE, PRESERVE, OPEN_PR, REVIEW, ACTIVE, KEEP)

#: A modification inside this window means a session may be working there (W7).
ACTIVE_HOURS = 3.0
#: Pushed unique work with no pull request this long becomes a finding (W6).
IDLE_DAYS = 14.0
#: Linked worktrees per repo before the count itself is a finding (W9).
BUDGET_PER_REPO = 12
# Kept work this many commits behind the default branch is told to catch up first.
BEHIND_LIMIT = 100
# Files every landing rewrites: a difference confined to these does not block "landed".
DRIFT_FILE_NAMES = frozenset({"CHANGELOG.md", "CHANGES.md", "uv.lock", "package-lock.json"})
_WAITING = re.compile(
    r"\b(?:for|awaiting|needs?|pending|waiting (?:on|for)) (?:the |an? )?"
    r"(?:owner|maintainer|reviewer|lead)(?:'s)? (?:review|decision|approval|call|sign-off)\b"
    r"|\bdecision needed\b|\bdo not merge\b",
    re.IGNORECASE,
)
_CLOSING_WHY = re.compile(
    r"\b(?:duplicate|supersede[sd]?|replaced by|obsolete|no longer needed|not needed|"
    r"fixed (?:by|in)|covered by|landed (?:in|via|through)|won't (?:fix|do)|abandon(?:ed|ing)?)\b",
    re.IGNORECASE,
)

#: Directory or file names a tool generates; never work (W4).
TOOL_DIRT_NAMES = frozenset(
    {
        ".axi",
        "runtime",
        "node_modules",
        ".dev",
        ".venv",
        ".direnv",
        ".DS_Store",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".coverage",
    }
)
TOOL_DIRT_GLOBS = ("scripts/hooks/post-*", "*.whl", "*.pyc", "preview.log", ".testmondata*")

#: Directory names a bundler writes into. The name alone proves nothing: the change
#: there must also have the bundler's shape (see :func:`_build_output_paths`).
BUILD_DIR_NAMES = frozenset({"dist", "build", "out"})
_HASHED_ASSET = re.compile(r"[-.]([A-Za-z0-9_]{8,})\.(?:js|mjs|css|map)\b")

_SERVICE_MARKS = ("service", "anchor")

Completer = Callable[..., Any]


@dataclass(frozen=True)
class Disposition:
    path: Path
    branch: str
    action: str
    rules: tuple[str, ...]
    reason: str
    idle_days: float | None = None
    advice: str = ""
    notes: tuple[str, ...] = ()  # things to fix that do not change the action
    behind: int | None = None  # commits the default branch has that this lacks
    net: str = ""  # what it holds against the default branch: "2 files, +3 -0"

    def line(self) -> str:
        tail = f" [{self.advice}]" if self.advice else ""
        size = ""
        if self.action != REMOVE and (self.net or self.behind):
            parts = [self.net] if self.net else []
            if self.behind:
                parts.append(f"behind {self.behind}")
            size = f" ({'; '.join(parts)})"
        notes = "".join(f"; {n}" for n in self.notes)
        return (
            f"{self.path.name} ({self.branch or 'detached'}): {self.action}: "
            f"{self.reason}{size}{notes}{tail}"
        )


@dataclass(frozen=True)
class Mention:
    """An instruction file that names a worktree which is gone or about to be."""

    file: Path
    line: int
    name: str
    why: str


@dataclass
class _Facts:
    real_changes: list[tuple[str, str]] = field(default_factory=list)  # (XY, path)
    newest_mtime: float = 0.0


def _git(
    wt: Path,
    *args: str,
    timeout: int = 30,
    env: dict[str, str] | None = None,
    stdin: str | None = None,
) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=wt,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, **(env or {})},
            input=stdin,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return 1, ""
    return proc.returncode, proc.stdout


def _state_dir_names() -> frozenset[str]:
    """Every node state directory name: ``.axi`` plus the registered product's own (its CLI name)."""
    from axiom.infra.branding import get_branding
    from axiom.infra.paths import project_dir_name

    names = {project_dir_name()}
    cli = (get_branding().cli_name or "").strip()
    if cli:
        names.add(f".{cli}")
    return frozenset(names)


def is_tool_dirt(path: str) -> bool:
    """True for a path a tool generated (W4)."""
    p = Path(path.strip().strip('"'))
    names = TOOL_DIRT_NAMES | _state_dir_names()
    if any(part in names for part in p.parts):
        return True
    posix = p.as_posix()
    return any(fnmatch.fnmatch(posix, g) or fnmatch.fnmatch(p.name, g) for g in TOOL_DIRT_GLOBS)


def _is_root_scratch(xy: str, path: str) -> bool:
    """An untracked ``*.log`` at the worktree root: a tool's or an agent's own output."""
    return xy == "??" and "/" not in path and path.endswith(".log")


def _looks_hashed(token: str) -> bool:
    """A content hash, not a word: it has a digit, or mixes upper and lower case."""
    return any(c.isdigit() for c in token) or (token != token.lower() and token != token.upper())


def _hashed_asset(text: str) -> bool:
    return any(_looks_hashed(m.group(1)) for m in _HASHED_ASSET.finditer(text))


def _build_root(path: str) -> str | None:
    parts = Path(path).parts
    for i, part in enumerate(parts[:-1]):
        if part in BUILD_DIR_NAMES:
            return "/".join(parts[: i + 1])
    return None


def _build_output_paths(wt: Path, changes: list[tuple[str, str]]) -> set[str]:
    """Paths that are a rebuild of committed build output (W4).

    Under one build directory: content-hashed files were deleted and others added, and
    every other change is a tracked file whose only changed lines name a hashed file.
    A hand edit in the same directory breaks the shape, and the whole directory then
    counts as work.
    """
    by_root: dict[str, list[tuple[str, str]]] = {}
    for xy, path in changes:
        root = _build_root(path)
        if root:
            by_root.setdefault(root, []).append((xy, path))
    out: set[str] = set()
    for items in by_root.values():
        gone = [p for xy, p in items if "D" in xy and _hashed_asset(p)]
        new = [p for xy, p in items if ("?" in xy or "A" in xy) and _hashed_asset(p)]
        if not gone or not new:
            continue
        rest = [(xy, p) for xy, p in items if p not in gone and p not in new]
        shaped = True
        for xy, path in rest:
            if "M" not in xy:
                shaped = False
                break
            rc, diff = _git(wt, "diff", "-U0", "HEAD", "--", path)
            lines = [
                ln
                for ln in diff.splitlines()
                if ln[:1] in "+-" and not ln.startswith(("+++", "---"))
            ]
            if rc != 0 or not lines or not all(_hashed_asset(ln) for ln in lines):
                shaped = False
                break
        if shaped:
            out.update(p for _, p in items)
    return out


def _facts(wt: Path) -> _Facts:
    facts = _Facts()
    rc, out = _git(wt, "status", "--porcelain")
    if rc != 0:
        return facts
    for line in out.splitlines():
        if len(line) < 4:
            continue
        xy, path = line[:2], line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip('"')
        if is_tool_dirt(path) or _is_root_scratch(xy, path):
            continue
        # git collapses a wholly untracked directory into one entry; look inside it
        # so a directory of generated files is not read as work.
        entries = [(xy, path)]
        if xy == "??" and path.endswith("/"):
            rc2, inner = _git(wt, "ls-files", "--others", "--exclude-standard", "--", path)
            files = [f for f in inner.splitlines() if f] if rc2 == 0 else []
            entries = [(xy, f) for f in files if not is_tool_dirt(f)]
        facts.real_changes.extend(entries)
    built = _build_output_paths(wt, facts.real_changes)
    facts.real_changes = [(xy, p) for xy, p in facts.real_changes if p not in built]
    for _, epath in facts.real_changes:
        try:
            facts.newest_mtime = max(facts.newest_mtime, (wt / epath).stat().st_mtime)
        except OSError:
            pass
    return facts


def _deletions_only(changes: list[tuple[str, str]]) -> bool:
    return bool(changes) and all("D" in xy and "?" not in xy for xy, _ in changes)


def _default_ref(repo: Path) -> str:
    name = _default_branch(repo)
    for cand in (f"origin/{name}", name):
        rc, _ = _git(repo, "rev-parse", "--verify", "-q", cand)
        if rc == 0:
            return cand
    return f"origin/{name}"


def landed_by_patch(wt: Path, default_ref: str) -> bool:
    """W1: no commit on HEAD lacks a patch-equivalent on ``default_ref``."""
    rc, out = _git(wt, "cherry", default_ref, "HEAD")
    return rc == 0 and not any(line.startswith("+") for line in out.splitlines())


def landed_by_content(wt: Path, default_ref: str) -> bool:
    """W2: the branch's whole diff reverse-applies to ``default_ref``'s tree.

    Uses a throwaway index, so neither the worktree nor its real index is touched.
    """
    rc, base = _git(wt, "merge-base", default_ref, "HEAD")
    if rc != 0 or not base.strip():
        return False
    rc, patch = _git(wt, "diff", "--binary", base.strip(), "HEAD", timeout=60)
    if rc != 0:
        return False
    if not patch.strip():
        return True
    with tempfile.TemporaryDirectory() as tmp:
        idx = str(Path(tmp) / "index")
        env = {"GIT_INDEX_FILE": idx}
        rc, _ = _git(wt, "read-tree", default_ref, env=env)
        if rc != 0:
            return False
        rc, _ = _git(wt, "apply", "--check", "-R", "--cached", env=env, stdin=patch, timeout=60)
        return rc == 0


def _edit_in_default(wt: Path, default_ref: str, path: str) -> bool:
    """W2 for one uncommitted edit: every hunk reverse-applies to ``default_ref``'s copy.

    One line of context, so that movement elsewhere in the file does not hide an edit
    main already has. A throwaway index; the worktree and its index are untouched.
    """
    rc, patch = _git(wt, "diff", "-U1", "HEAD", "--", path, timeout=60)
    if rc != 0 or not patch.strip():
        return False
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        rc, _ = _git(wt, "read-tree", default_ref, env=env)
        if rc != 0:
            return False
        rc, _ = _git(wt, "apply", "--check", "-R", "--cached", env=env, stdin=patch, timeout=60)
        return rc == 0


def _dirt_in_default(wt: Path, default_ref: str, changes: list[tuple[str, str]]) -> bool:
    """Every real uncommitted change is already on ``default_ref``.

    A file is landed when its content is identical there, or (for an edit to a tracked
    file) when each of its hunks is already there.
    """
    for xy, path in changes:
        if "D" in xy:
            rc, _ = _git(wt, "cat-file", "-e", f"{default_ref}:{path}")
            if rc == 0:
                return False  # main still has it; the deletion is not landed
            continue
        rc, theirs = _git(wt, "rev-parse", f"{default_ref}:{path}")
        if rc != 0:
            return False
        rc, mine = _git(wt, "hash-object", path)
        if rc == 0 and mine.strip() == theirs.strip():
            continue
        if "?" in xy or not _edit_in_default(wt, default_ref, path):
            return False
    return True


def _unpushed(wt: Path) -> int:
    rc, out = _git(wt, "rev-list", "--count", "HEAD", "--not", "--remotes")
    return int(out.strip()) if rc == 0 and out.strip().isdigit() else 0


def _remote_branch_exists(wt: Path, branch: str) -> bool:
    rc, out = _git(wt, "for-each-ref", "--format=%(refname)", f"refs/remotes/origin/{branch}")
    return rc == 0 and bool(out.strip())


def _commit_age_days(wt: Path, now: float) -> float | None:
    rc, out = _git(wt, "log", "-1", "--format=%ct")
    if rc != 0 or not out.strip().isdigit():
        return None
    return max(0.0, (now - int(out.strip())) / 86400.0)


def _range_landed(wt: Path, default_ref: str, base: str) -> tuple[bool, list[str]]:
    """W19: is the change ``base..HEAD`` already on ``default_ref``, file by file?

    Returns (landed, drifting): ``drifting`` names the files that differ only because
    every landing rewrites them (:data:`DRIFT_FILE_NAMES`); they do not block.
    """
    rc, out = _git(wt, "diff", "--name-only", base, "HEAD")
    files = [f for f in out.splitlines() if f]
    if rc != 0:
        return False, []
    if not files:
        return True, []
    missing: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
        rc, _ = _git(wt, "read-tree", default_ref, env=env)
        if rc != 0:
            return False, []
        for f in files:
            rc, patch = _git(wt, "diff", "--binary", base, "HEAD", "--", f, timeout=60)
            if rc != 0:
                return False, []
            rc, _ = _git(wt, "apply", "--check", "-R", "--cached", env=env, stdin=patch, timeout=60)
            if rc != 0:
                missing.append(f)
    drifting = [f for f in missing if Path(f).name in DRIFT_FILE_NAMES]
    landed = len(drifting) == len(missing) and len(missing) < len(files)
    return landed, drifting


def closing_reason(comments: list[str]) -> str | None:
    """The comment that says why a pull request was closed, or None.

    Only a comment that gives a reason counts (a duplicate, superseded, fixed elsewhere,
    no longer needed). "Will pick this up later" is not one.
    """
    for text in reversed(comments or []):
        if text and _CLOSING_WHY.search(text):
            return " ".join(text.split())
    return None


def pr_closed_reason_lookup(repo: Path) -> Callable[[str], str | None]:
    """Branch -> why its pull request was closed unmerged, via ``gh``; cached for a sweep."""
    cache: dict[str, str | None] = {}

    def lookup(branch: str) -> str | None:
        if branch not in cache:
            why: str | None = None
            try:
                proc = subprocess.run(
                    ["gh", "pr", "list", "--head", branch, "--state", "closed",
                     "--json", "comments", "--limit", "1"],
                    cwd=repo, capture_output=True, text=True, timeout=15, check=False,
                )  # fmt: skip
                rows = json.loads(proc.stdout or "[]") if proc.returncode == 0 else []
                if rows:
                    why = closing_reason(
                        [str(c.get("body") or "") for c in rows[0].get("comments") or []]
                    )
            except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError):
                why = None
            cache[branch] = why
        return cache[branch]

    return lookup


def _count(wt: Path, spec: str) -> int | None:
    rc, out = _git(wt, "rev-list", "--count", spec)
    return int(out.strip()) if rc == 0 and out.strip().isdigit() else None


def _net(wt: Path, default_ref: str) -> str:
    rc, out = _git(wt, "diff", "--shortstat", f"{default_ref}...HEAD")
    if rc != 0 or not out.strip():
        return ""
    files = re.search(r"(\d+) files? changed", out)
    plus = re.search(r"(\d+) insertions?", out)
    minus = re.search(r"(\d+) deletions?", out)
    n = int(files.group(1)) if files else 0
    return (
        f"{n} file{'' if n == 1 else 's'}, "
        f"+{plus.group(1) if plus else 0} -{minus.group(1) if minus else 0}"
    )


def _notes(wt: Path, d: Disposition, default_ref: str) -> tuple[str, ...]:
    """What to fix on work that stays: a wrong upstream, far behind, waiting on a person."""
    notes: list[str] = []
    default_name = default_ref.split("/", 1)[-1]
    # W13: the upstream names another branch, so a plain push goes to the wrong place.
    rc, up = _git(wt, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    up = up.strip()
    if rc == 0 and d.branch and "/" in up:
        remote, name = up.split("/", 1)
        if name != d.branch and (name != default_name or d.action == PRESERVE):
            notes.append(
                f"W13: upstream is {up}, not {remote}/{d.branch}: git push -u {remote} {d.branch}"
            )
    if d.behind is not None and d.behind > BEHIND_LIMIT and d.rules != ("W8",):
        notes.append(
            f"{d.behind} commits behind {default_ref}: rebase or merge it in before building here"
        )
    # W16: the work itself says it is waiting on a person.
    rc, log = _git(wt, "log", "--no-merges", "--format=%B", f"{default_ref}..HEAD")
    if rc == 0 and _WAITING.search(log):
        idle = f", idle {d.idle_days:.0f} days" if d.idle_days is not None else ""
        notes.append(f"W16: says it waits on a person's decision{idle}: ask for it")
    return tuple(notes)


def _patch_ids(wt: Path, default_ref: str) -> frozenset[str]:
    rc, log = _git(wt, "log", "-p", "--no-merges", f"{default_ref}..HEAD", timeout=60)
    if rc != 0 or not log.strip():
        return frozenset()
    rc, out = _git(wt, "patch-id", "--stable", stdin=log, timeout=60)
    return frozenset(line.split()[0] for line in out.splitlines() if line.split())


def _mark_duplicates(
    ds: list[Disposition], default_ref: str, in_use: Callable[[Path], bool]
) -> list[Disposition]:
    """W15: a worktree whose every commit is also in another worktree is a spare copy.

    The copy nearer the default branch stays. A copy with uncommitted work, a process
    in it, or recent activity is never the spare.
    """
    cand = [
        d
        for d in ds
        if d.action in (PRESERVE, OPEN_PR, REVIEW) or (d.action == KEEP and d.rules == ("W6",))
    ]
    ids = {d.path: _patch_ids(d.path, default_ref) for d in cand}
    spare: dict[Path, Disposition] = {}
    for a in cand:
        mine = ids[a.path]
        if not mine or "W10" in a.rules or _facts(a.path).real_changes or in_use(a.path):
            continue
        for b in cand:
            if b.path == a.path or b.path in spare or not mine <= ids[b.path]:
                continue
            if mine == ids[b.path] and (a.behind or 0) <= (b.behind or 0):
                continue  # equal copies: the one nearer the default branch stays
            spare[a.path] = replace(
                a,
                action=REMOVE,
                rules=("W15",),
                reason=f"the same change is in {b.path.name}, which holds it: remove this copy",
                notes=(),
            )
            break
    return [spare.get(d.path, d) for d in ds]


_NAME_TOKEN = re.compile(r"`([A-Za-z0-9][A-Za-z0-9_-]*-[A-Za-z0-9_-]+)`")


def _sentences_about_worktrees(lines: list[str]) -> set[int]:
    """Indexes of the lines that share a sentence with the word "worktree".

    A blank line or a new list item ends a sentence, so one bullet about a worktree
    does not make the next bullet's code names look like worktrees.
    """
    out: set[int] = set()
    current: list[int] = []
    about = False

    def close() -> None:
        nonlocal current, about
        if about:
            out.update(current)
        current, about = [], False

    for i, text in enumerate(lines):
        if not text.strip() or re.match(r"\s*(?:[-*+]|\d+[.)])\s", text):
            close()
        if not text.strip():
            continue
        parts = re.split(r"(?<=[.!?])\s+", text)
        for n, part in enumerate(parts):
            if n:  # a sentence ended on this line; the line belongs to both
                current.append(i)
                close()
            current.append(i)
            about = about or "worktree" in part.lower()
        if re.search(r"[.!?]\s*$", text):
            close()
    close()
    return out


def stale_worktree_mentions(files: list[Path], ds: list[Disposition]) -> list[Mention]:
    """W12: instruction files that name a worktree which is gone, or proposed for removal.

    A name counts when it is a worktree of this sweep, or when it shares a sentence
    with the word "worktree", is written as code, starts like the sweep's worktrees do,
    and no such directory exists beside them.
    """
    known = {d.path.name: d for d in ds}
    prefixes = {n.split("-", 1)[0] for n in known}
    parents = {d.path.parent for d in ds}
    found: list[Mention] = []
    for file in files:
        try:
            lines = file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        about = _sentences_about_worktrees(lines)
        for i, text in enumerate(lines):
            for name in dict.fromkeys(_NAME_TOKEN.findall(text)):
                d = known.get(name)
                if d is not None:
                    if d.action == REMOVE:
                        found.append(
                            Mention(file, i + 1, name, f"proposed for removal: {d.reason}")
                        )
                elif (
                    i in about
                    and name.split("-", 1)[0] in prefixes
                    and not any((p / name).exists() for p in parents)
                ):
                    found.append(Mention(file, i + 1, name, "no such worktree"))
    return found


KEEP_MARKER = "keep-worktree"


def keep_marker(wt: Path) -> str | None:
    """The reason in a worktree's keep marker, "" when it gives none, None when unmarked.

    A file named ``keep-worktree`` in the worktree's state directory says "something
    depends on this checkout; never propose it for removal". Its first line is the reason.
    """
    for state in sorted(_state_dir_names()):
        f = wt / state / KEEP_MARKER
        if f.is_file():
            try:
                lines = f.read_text(encoding="utf-8", errors="replace").strip().splitlines()
            except OSError:
                return ""
            return lines[0].strip()[:120] if lines else ""
    return None


def _is_ancestor(wt: Path, commit: str, ref: str) -> bool:
    rc, _ = _git(wt, "merge-base", "--is-ancestor", commit, ref)
    return rc == 0


def _operation_in_progress(wt: Path) -> tuple[str, Path] | None:
    """The operation git stopped in the middle of, with the worktree's git directory."""
    rc, out = _git(wt, "rev-parse", "--absolute-git-dir")
    if rc != 0 or not out.strip():
        return None
    gd = Path(out.strip())
    for marker, kind in (
        ("MERGE_HEAD", "merge"),
        ("rebase-merge", "rebase"),
        ("rebase-apply", "rebase"),
        ("CHERRY_PICK_HEAD", "cherry-pick"),
        ("REVERT_HEAD", "revert"),
    ):
        if (gd / marker).exists():
            return kind, gd
    return None


def _has_conflict_markers(path: Path) -> bool:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            return any(line.startswith("<<<<<<< ") for line in fh)
    except OSError:
        return True  # unreadable or gone: nobody resolved it


def _stopped_operation(
    wt: Path, branch: str, default_ref: str, kind: str, gd: Path, age: float | None
) -> Disposition:
    """W10: what a worktree stopped mid-operation holds that is not derived."""
    if kind != "merge":
        return Disposition(
            wt,
            branch,
            REVIEW,
            ("W10",),
            f"a {kind} is in progress: finish or abort it before anything else",
            age,
        )
    try:
        other = (gd / "MERGE_HEAD").read_text(encoding="utf-8").split()[0]
    except (OSError, IndexError):
        other = ""
    if not other or not (
        _is_ancestor(wt, "HEAD", default_ref) and _is_ancestor(wt, other, default_ref)
    ):
        return Disposition(
            wt,
            branch,
            REVIEW,
            ("W10",),
            f"a merge is in progress with commits {default_ref} lacks: finish or abort it",
            age,
        )
    _, out = _git(wt, "diff", "--name-only", "--diff-filter=U")
    unmerged = [f for f in out.splitlines() if f]
    resolved = [f for f in unmerged if not _has_conflict_markers(wt / f)]
    _, out = _git(wt, "diff", "--name-only")
    edited = [f for f in out.splitlines() if f and f not in unmerged and not is_tool_dirt(f)]
    _, out = _git(wt, "ls-files", "--others", "--exclude-standard")
    added = [
        f for f in out.splitlines() if f and not is_tool_dirt(f) and not _is_root_scratch("??", f)
    ]
    work = [*resolved, *edited, *added]
    if work:
        shown = ", ".join(work[:5]) + (f" (+{len(work) - 5} more)" if len(work) > 5 else "")
        return Disposition(
            wt,
            branch,
            PRESERVE,
            ("W10",),
            f"a stopped merge holds hand work: {shown}: commit it or copy it out",
            age,
        )
    return Disposition(
        wt,
        branch,
        REMOVE,
        ("W10",),
        f"a stopped merge of two commits already in {default_ref}, nothing resolved: "
        "abort the merge, then remove",
        age,
    )


def busy_dirs() -> Callable[[Path], bool]:
    """One look at the running processes; answers "is something running from here?"

    A process counts when its working directory is inside the worktree or its command
    line names a path inside it. Unknown (no ``lsof`` or ``ps``) reads as not in use.
    """
    seen: list[str] = []
    for cmd in (["lsof", "-a", "-d", "cwd", "-Fn"], ["ps", "-axo", "command="]):
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=20, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        for line in proc.stdout.splitlines():
            seen.append(line[1:] if cmd[0] == "lsof" and line.startswith("n") else line)

    def in_use(path: Path) -> bool:
        root = str(path.resolve())
        inside = root + os.sep
        return any(entry == root or inside in entry + os.sep for entry in seen)

    return in_use


def assess(
    wt: WorktreeInfo,
    repo: Path,
    *,
    default_ref: str,
    pr_state: Callable[[str], str | None] | None = None,
    pr_head: Callable[[str], str | None] | None = None,
    pr_closed_reason: Callable[[str], str | None] | None = None,
    in_use: Callable[[Path], bool] | None = None,
    now: float | None = None,
    venvs: list[Path] | None = None,
    active_hours: float | None = None,
    idle_days: float | None = None,
) -> Disposition:
    """The disposition of one linked worktree, with the rules that decided it."""
    d = _assess(
        wt,
        repo,
        default_ref=default_ref,
        pr_state=pr_state,
        pr_head=pr_head,
        pr_closed_reason=pr_closed_reason,
        now=now,
        venvs=venvs,
        active_hours=active_hours,
        idle_days=idle_days,
    )
    # W8: nothing is proposed for removal while a process is running from it.
    if d.action == REMOVE and d.rules != ("S1",):
        if in_use is None:
            in_use = busy_dirs()
        if in_use(wt.path):
            d = Disposition(
                wt.path, wt.branch, KEEP, ("W8",), "a process is running from here", d.idle_days
            )
    if d.rules != ("S1",):
        d = replace(
            d, behind=_count(wt.path, f"HEAD..{default_ref}"), net=_net(wt.path, default_ref)
        )
        if d.action != REMOVE:
            d = replace(d, notes=_notes(wt.path, d, default_ref))
    return d


def _assess(
    wt: WorktreeInfo,
    repo: Path,
    *,
    default_ref: str,
    pr_state: Callable[[str], str | None] | None,
    pr_head: Callable[[str], str | None] | None,
    pr_closed_reason: Callable[[str], str | None] | None,
    now: float | None,
    venvs: list[Path] | None,
    active_hours: float | None,
    idle_days: float | None,
) -> Disposition:
    now = time.time() if now is None else now
    active_hours = ACTIVE_HOURS if active_hours is None else active_hours
    idle_days = IDLE_DAYS if idle_days is None else idle_days
    name = wt.path.name
    branch = wt.branch

    if not wt.path.exists():
        return Disposition(
            wt.path, branch, REMOVE, ("S1",), "directory missing; git worktree prune"
        )

    # W8: a service or anchor tree, or one something imports from. Detached alone is
    # not a reason: a detached worktree is assessed by its HEAD like any other.
    if any(m in name.lower() for m in _SERVICE_MARKS):
        return Disposition(wt.path, branch, KEEP, ("W8",), "service or anchor worktree")
    marked = keep_marker(wt.path)
    if marked is not None:
        return Disposition(
            wt.path, branch, KEEP, ("W8",), f"marked to keep: {marked or 'no reason given'}"
        )
    bound = editable_bindings(wt.path, venvs)
    if bound:
        return Disposition(
            wt.path,
            branch,
            KEEP,
            ("W8",),
            f"a virtualenv imports {bound[0][1]} from here",
        )

    facts = _facts(wt.path)
    age = _commit_age_days(wt.path, now)

    # W7: a session may be using it.
    newest = max(facts.newest_mtime, (now - (age or 0) * 86400.0) if age is not None else 0.0)
    if newest and (now - newest) < active_hours * 3600:
        return Disposition(
            wt.path, branch, ACTIVE, ("W7",), f"modified within {active_hours:g} hours", age
        )

    # W10: stopped in the middle of a merge, rebase or pick.
    stopped = _operation_in_progress(wt.path)
    if stopped:
        return _stopped_operation(wt.path, branch, default_ref, stopped[0], stopped[1], age)

    patch = landed_by_patch(wt.path, default_ref)
    content = patch or landed_by_content(wt.path, default_ref)
    commits_landed = patch or content
    landing = "W1" if patch else "W2"
    where = f"every change is already in {default_ref}"

    # W3 (refined): a merged pull request whose head is this exact tip.
    state = pr_state(branch) if (pr_state and branch) else None
    if not commits_landed and state == "MERGED" and pr_head is not None:
        head = (pr_head(branch) or "").strip()
        rc, tip = _git(wt.path, "rev-parse", "HEAD")
        if head and rc == 0 and head == tip.strip():
            commits_landed, landing = True, "W3"
            where = "its pull request merged at this exact commit"

    # What a finished pull request's recorded head says about commits it does not hold.
    late = 0  # W19: commits made after the merged head
    reused = False  # W14: the name belonged to a finished pull request; this is other work
    if not commits_landed and state == "MERGED" and pr_head is not None:
        head = (pr_head(branch) or "").strip()
        if head and _is_ancestor(wt.path, head, "HEAD"):
            late = _count(wt.path, f"{head}..HEAD") or 0
            if late:
                ok, drifting = _range_landed(wt.path, default_ref, head)
                if ok:
                    commits_landed, landing = True, "W19"
                    where = "the commits after its merged pull request landed by another route"
                    if drifting:
                        where += f"; {', '.join(drifting)} differs, as it does after every landing"
        elif head:
            reused = True

    changes = facts.real_changes
    deletions = _deletions_only(changes)
    dirt_is_work = bool(changes) and not deletions
    dirt_landed = dirt_is_work and _dirt_in_default(wt.path, default_ref, changes)

    unpushed = _unpushed(wt.path)

    # Landed, and nothing uncommitted that main lacks: safe to remove.
    if commits_landed and (not dirt_is_work or dirt_landed):
        note = (
            "; only unstaged deletions and generated files remain"
            if (changes and deletions)
            else ""
        )
        return Disposition(wt.path, branch, REMOVE, (landing, "W4"), f"{where}{note}", age)

    # W5: the only thing removal would lose.
    if dirt_is_work and not dirt_landed:
        return Disposition(
            wt.path,
            branch,
            PRESERVE,
            ("W5",),
            f"{len(changes)} uncommitted file(s) that {default_ref} lacks: commit and push",
            age,
        )
    if not commits_landed and unpushed:
        how = (
            f"the name {branch} belonged to a finished pull request, so push as "
            f"{branch}-r2, never force"
            if reused
            else "push"
        )
        return Disposition(
            wt.path,
            branch,
            PRESERVE,
            ("W5", "W14") if reused else ("W5",),
            f"{unpushed} commit(s) on no remote branch and not in {default_ref}: {how}",
            age,
        )

    # Pushed, unique work from here on.
    if not branch:
        return Disposition(
            wt.path,
            branch,
            REVIEW,
            ("W8",),
            f"detached at commits {default_ref} lacks: put them on a branch, or drop them",
            age,
        )
    if state == "OPEN":
        return Disposition(wt.path, branch, KEEP, ("W6",), "pull request open", age)
    if state == "MERGED" and late:
        return Disposition(
            wt.path,
            branch,
            REVIEW,
            ("W19",),
            f"{late} commit(s) pushed after its pull request merged are not in {default_ref}: "
            "open a follow-up pull request",
            age,
        )
    if state == "MERGED" and reused:
        return Disposition(
            wt.path,
            branch,
            REVIEW,
            ("W14",),
            f"the name {branch} belonged to a finished pull request; this is other work "
            "with no pull request of its own: open one",
            age,
        )
    if state == "MERGED" and not commits_landed:
        return Disposition(
            wt.path,
            branch,
            REVIEW,
            ("W3",),
            "pull request merged but this branch has commits main lacks: late commits after the merge",
            age,
        )
    # W18: closed on purpose, with the reason written down, and the commits on the remote.
    if state == "CLOSED" and pr_closed_reason is not None:
        why = pr_closed_reason(branch)
        if why:
            shown = why if len(why) <= 90 else why[:87] + "..."
            return Disposition(
                wt.path,
                branch,
                REMOVE,
                ("W18",),
                f'pull request closed with a reason ("{shown}"); the commits stay on the remote',
                age,
            )
    if age is not None and age >= idle_days:
        if state == "CLOSED":
            return Disposition(
                wt.path,
                branch,
                REVIEW,
                ("W3", "W6"),
                f"pull request closed unmerged with unique work, idle {age:.0f} days: land, port or drop",
                age,
            )
        return Disposition(
            wt.path,
            branch,
            OPEN_PR,
            ("W6",),
            f"pushed, unique, no pull request, idle {age:.0f} days: open a PR or archive",
            age,
        )
    return Disposition(wt.path, branch, KEEP, ("W6",), "unique work, recent", age)


def fetch_default(repo: Path, timeout: int = 30) -> bool:
    """Bring the default branch's remote ref up to date. False when it could not (offline)."""
    rc, remotes = _git(repo, "remote")
    if rc != 0 or "origin" not in remotes.split():
        return False
    rc, _ = _git(repo, "fetch", "--quiet", "origin", _default_branch(repo), timeout=timeout)
    return rc == 0


def pr_head_lookup(repo: Path) -> Callable[[str], str | None]:
    """Branch -> the head commit of its MERGED pull request, via ``gh``; cached for a sweep."""
    cache: dict[str, str | None] = {}

    def lookup(branch: str) -> str | None:
        if branch not in cache:
            head: str | None = None
            try:
                proc = subprocess.run(
                    [
                        "gh",
                        "pr",
                        "list",
                        "--head",
                        branch,
                        "--state",
                        "merged",
                        "--json",
                        "headRefOid",
                        "--limit",
                        "1",
                    ],
                    cwd=repo,
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                rows = json.loads(proc.stdout or "[]") if proc.returncode == 0 else []
                head = (rows[0].get("headRefOid") or None) if rows else None
            except (OSError, subprocess.TimeoutExpired, ValueError, AttributeError, IndexError):
                head = None
            cache[branch] = head
        return cache[branch]

    return lookup


def assess_repo(
    repo: Path,
    *,
    pr_state: Callable[[str], str | None] | None = None,
    pr_head: Callable[[str], str | None] | None = None,
    pr_closed_reason: Callable[[str], str | None] | None = None,
    in_use: Callable[[Path], bool] | None = None,
    now: float | None = None,
    venvs: list[Path] | None = None,
    fetch: bool = True,
    tidiness: Any = None,
) -> list[Disposition]:
    """Dispositions for every linked worktree of ``repo``.

    The repository's own entry (the primary checkout, or a bare repository) is skipped.

    The default branch is fetched first (``fetch=False`` to judge from what is here).
    """
    if fetch:
        fetch_default(repo)
    default_ref = _default_ref(repo)
    default_name = _default_branch(repo)
    if in_use is None:
        in_use = busy_dirs()
    if tidiness is None:
        from . import tidiness as _tidiness

        tidiness = _tidiness.current()
    out: list[Disposition] = []
    for i, wt in enumerate(list_worktrees(repo)):
        # Git lists the repository's own entry first: the primary checkout, or in a
        # sibling-worktree layout the bare repository every worktree depends on (no
        # HEAD). Neither is a worktree to judge, whichever worktree ``repo`` names.
        if i == 0 or not wt.head_sha:
            continue
        if wt.branch and wt.branch == default_name:
            continue  # a base checkout, not feature work
        out.append(
            assess(
                wt,
                repo,
                default_ref=default_ref,
                pr_state=pr_state,
                pr_head=pr_head,
                pr_closed_reason=pr_closed_reason,
                in_use=in_use,
                now=now,
                venvs=venvs,
                idle_days=tidiness.idle_days,
            )
        )
    out = _mark_duplicates(out, default_ref, in_use)
    if not tidiness.remove_judgment_calls:
        out = [_ask_instead(d, tidiness.level) for d in out]
    return out


#: Removals that rest on a judgment (a reason someone wrote, a copy held elsewhere),
#: not on proof that the work landed. A cautious level asks a person about them.
_JUDGMENT_RULES = frozenset({"W15", "W18"})


def _ask_instead(d: Disposition, level: str) -> Disposition:
    if d.action != REMOVE or not _JUDGMENT_RULES & set(d.rules):
        return d
    return replace(d, action=REVIEW, reason=f"{d.reason} (tidiness {level}: a person decides)")


# --- the advisory model judge -------------------------------------------------

TASK = "hygiene_worktree"
SYSTEM = (
    "You advise KEEL on one git worktree whose unique work may be overcome by events. "
    "You are given its commit subjects, the files it changes, and how main changed "
    "those same files since. Reply with one JSON object: "
    '{"verdict": "overcome"|"port"|"keep", "why": "<one sentence>"}. '
    "overcome = main already does this another way; port = still wanted, redo it on "
    "current main; keep = unsure. Never mention credentials or secrets."
)
_VERDICTS = frozenset({"overcome", "port", "keep"})


def _evidence(d: Disposition, default_ref: str) -> dict[str, Any]:
    wt = d.path
    _, subjects = _git(wt, "log", "--format=%s", f"{default_ref}..HEAD", "-n", "15")
    _, files = _git(wt, "diff", "--name-only", f"{default_ref}...HEAD")
    names = [f for f in files.splitlines() if f][:40]
    _, moved = (
        _git(wt, "log", "--oneline", f"HEAD..{default_ref}", "--", *names[:40])
        if names
        else (0, "")
    )
    return {
        "branch": d.branch,
        "reason": d.reason,
        "subjects": subjects.splitlines()[:15],
        "files": names,
        "main_commits_touching_these_files": len(moved.splitlines()),
    }


def judge_worktrees(
    dispositions: list[Disposition],
    repo: Path,
    *,
    completer: Completer | None = None,
) -> list[Disposition]:
    """Add one advisory line to each ``review`` / ``open_pr`` worktree. Never changes an action."""
    todo = [d for d in dispositions if d.action in (REVIEW, OPEN_PR)]
    if not todo:
        return dispositions
    if completer is None:
        from .classify import default_completer

        completer = default_completer()
    if completer is None:
        return dispositions
    default_ref = _default_ref(repo)
    advice: dict[Path, str] = {}
    for d in todo:
        try:
            resp = completer.complete(
                json.dumps(_evidence(d, default_ref), default=str)[:6000],
                system=SYSTEM,
                task=TASK,
                max_tokens=200,
            )
        except Exception as exc:  # noqa: BLE001 - the deterministic result stands
            _log.info("worktree judge unavailable: %s", exc)
            return dispositions
        if not getattr(resp, "success", True):
            return dispositions
        text = (getattr(resp, "text", "") or "").strip()
        try:
            start, end = text.find("{"), text.rfind("}")
            obj = json.loads(text[start : end + 1])
        except (ValueError, json.JSONDecodeError):
            continue
        verdict = str(obj.get("verdict", "")).lower()
        if verdict in _VERDICTS:
            advice[d.path] = f"model: {verdict}: {str(obj.get('why', ''))[:160]}"
    return [replace(d, advice=advice.get(d.path, d.advice)) for d in dispositions]
