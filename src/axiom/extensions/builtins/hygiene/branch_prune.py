# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""KEEL's branch / remote-ref prune executor (ADR-046).

`git_signals.check_stale_branches` *detects* merged local branches but
never acts. Per ADR-046, KEEL owns the destructive git cleanup — and per
the M-O autonomy principle, detection alone is insufficient. This module
*executes*: it deletes merged local branches and merged remote refs,
under the ADR-045 D6 contract.

D6 wiring:
  - **Reversibility (D6.2):** every prune archives the ref under
    ``refs/tidy-archive/<kind>/<branch>`` *before* deleting, so each
    action is undoable via :func:`undo`. The action is declared
    ``reversible=True`` to the guard on that basis.
  - **Guarded volume (D6.3):** the batch runs through
    ``agent_action_guard.guarded_act`` at tier N. An over-limit batch
    downgrades to ``needs_confirmation`` (``volume_mode="confirm"``)
    rather than acting blindly; once the operator confirms, the caller
    re-runs with ``confirmed=True`` (``volume_mode="off"``).
  - **Merge confirmation (B1):** a branch is a candidate only when its work
    is on the default branch: ancestry, the same content after a squash, or
    a pull request merged at exactly the branch's tip. A merged pull request
    is not proof by itself: a commit made after the merge is work.
  - **Never proposed (B4):** protected branches, the default branch, any
    branch checked out in a worktree, and any branch an OPEN pull request
    uses as its head or its base (deleting a base closes the pull requests
    stacked on it). When the open pull requests cannot be read, no remote
    branch is proposed.

The full learned-baseline breaker, novelty envelope, and act-then-notify
digest are the graduation-engine follow-on; this module runs at tier N
with the static confirm-downgrade.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from axiom.policy.agent_action_guard import AgentAction, guarded_act

from .git_signals import (
    DEFAULT_STASH_DORMANCY_DAYS,
    PROTECTED_BRANCHES,
    _current_branch,
    _local_branches,
    _resolve_default_ref,
    _run,
    content_landed,
)
from .worktrees import (
    _is_ancestor_of_default,
    list_worktrees,
)

ARCHIVE_NS = "refs/tidy-archive"

OP_LOCAL = "git.branch.delete"
OP_REMOTE = "git.remote_ref.delete"
OP_STASH = "git.stash.archive"


@dataclass(frozen=True)
class PruneResult:
    """Outcome of a :func:`prune` run."""

    proceed: bool
    pruned: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    would_prune: list[str] = field(default_factory=list)
    reason: str = ""


# ---------------------------------------------------------------------------
# Default-branch resolution
# ---------------------------------------------------------------------------


def _remote_default(repo: Path, remote: str) -> tuple[str, str]:
    """Return ``(qualified_ref, branch_name)`` for the remote's default
    branch, e.g. ``("origin/main", "main")``. Falls back to ``<remote>/main``
    when ``<remote>/HEAD`` isn't set."""
    rc, out = _run(
        ["git", "symbolic-ref", "--short", "-q", f"refs/remotes/{remote}/HEAD"],
        cwd=repo,
    )
    qualified = out.strip() if rc == 0 and out.strip() else f"{remote}/main"
    name = qualified.split("/", 1)[1] if "/" in qualified else qualified
    return qualified, name


# ---------------------------------------------------------------------------
# Candidate listing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PullRequests:
    """What the host knows about a repo's pull requests, read once per run.

    ``merged_heads``: branch name -> the head commits its merged pull requests
    recorded. ``open_branches``: every branch an open pull request uses as its
    head or its base. ``known`` is False when the open pull requests could not
    be read, which is not the same as "there are none".
    """

    merged_heads: dict[str, frozenset[str]] = field(default_factory=dict)
    open_branches: frozenset[str] = frozenset()
    known: bool = True

    def merged_at(self, branch: str, tip: str) -> bool:
        return tip in self.merged_heads.get(branch, frozenset())


#: Enough for a busy repository's whole history; ``gh`` pages internally.
PR_LIST_LIMIT = 10000


def pull_requests(repo: Path, *, remote: str = "origin", run: Callable = _run) -> PullRequests:
    """Read merged heads and open heads and bases in two ``gh`` calls.

    A remote that is not on GitHub has no pull requests to read: known, empty.
    """
    if run is _run and not _github_slug(_remote_url(repo, remote)):
        return PullRequests()
    rc, out = run(
        ["gh", "pr", "list", "--state", "open", "--limit", str(PR_LIST_LIMIT),
         "--json", "headRefName,baseRefName"],
        cwd=repo, timeout=120,
    )  # fmt: skip
    try:
        open_rows = json.loads(out) if rc == 0 else None
    except ValueError:
        open_rows = None
    if not isinstance(open_rows, list):
        return PullRequests(known=False)
    open_branches = frozenset(
        str(r.get(k) or "") for r in open_rows for k in ("headRefName", "baseRefName")
    ) - {""}
    rc, out = run(
        ["gh", "pr", "list", "--state", "merged", "--limit", str(PR_LIST_LIMIT),
         "--json", "headRefName,headRefOid"],
        cwd=repo, timeout=300,
    )  # fmt: skip
    heads: dict[str, set[str]] = {}
    try:
        rows = json.loads(out) if rc == 0 else []
    except ValueError:
        rows = []
    for r in rows if isinstance(rows, list) else []:
        name, oid = str(r.get("headRefName") or ""), str(r.get("headRefOid") or "")
        if name and oid:
            heads.setdefault(name, set()).add(oid)
    return PullRequests(
        merged_heads={k: frozenset(v) for k, v in heads.items()},
        open_branches=open_branches,
    )


def _checked_out(repo: Path) -> set[str]:
    names = {wt.branch for wt in list_worktrees(repo) if wt.branch}
    current = _current_branch(repo)
    if current:
        names.add(current)
    return names


def list_merged_local(
    repo: Path,
    *,
    prs: PullRequests | None = None,
) -> list[tuple[str, str]]:
    """``(branch, tip_sha)`` for local branches whose work is on the default
    branch (B1), excluding every branch rule B4 protects.

    Squash-aware: content already on the default branch counts
    (``git_signals.content_landed``), and so does a pull request merged at
    exactly the branch's tip (the squash that review edited, whose tree is not
    subsumed). ``prs`` is read from the host when not given.
    """
    prs = pull_requests(repo) if prs is None else prs
    in_use = _checked_out(repo)
    default = _resolve_default_ref(repo)
    out: list[tuple[str, str]] = []
    for branch, sha in _local_branches(repo):
        if branch in PROTECTED_BRANCHES or branch in in_use or branch in prs.open_branches:
            continue
        if not (
            _is_ancestor_of_default(repo, sha)
            or prs.merged_at(branch, sha)
            or content_landed(repo, branch, default)
        ):
            continue
        out.append((branch, sha))
    return out


def propose_merged(repo: Path, *, prs: PullRequests | None = None) -> list[str]:
    """The merged local branch names a prune WOULD reclaim, with NOTHING
    deleted. The non-destructive half of the propose->approve loop: the
    heartbeat surfaces these for approval; the operator reclaims them with
    ``axi hygiene list branches --prune``. Same detection as
    :func:`list_merged_local` (ancestry / content / merged at this tip)."""
    return [b for b, _ in list_merged_local(repo, prs=prs)]


def list_merged_remote(
    repo: Path, remote: str = "origin", *, prs: PullRequests | None = None
) -> list[tuple[str, str]]:
    """``(branch, tip_sha)`` for remote branches whose work is on the remote's
    default branch (B1: ancestry, content, or merged at this tip), excluding
    every branch rule B4 protects. Empty when the open pull requests cannot be
    read: deleting a branch an open pull request uses would close it.

    Caller is responsible for a prior ``git fetch`` so the remote-tracking refs
    are current.
    """
    prs = pull_requests(repo, remote=remote) if prs is None else prs
    if not prs.known:
        return []
    qualified, default_name = _remote_default(repo, remote)
    rc, out = _run(
        ["git", "for-each-ref", "--format=%(refname:short) %(objectname)",
         f"refs/remotes/{remote}/"],
        cwd=repo,
    )  # fmt: skip
    if rc != 0:
        return []
    rc_m, merged_out = _run(["git", "branch", "-r", "--merged", qualified], cwd=repo, timeout=60)
    ancestors = {ln.strip() for ln in merged_out.splitlines()} if rc_m == 0 else set()
    in_use = _checked_out(repo)
    prefix = f"{remote}/"
    results: list[tuple[str, str]] = []
    for line in out.splitlines():
        name, _, sha = line.strip().partition(" ")
        if not name.startswith(prefix) or not sha:
            continue
        branch = name[len(prefix):]
        if branch in ("HEAD", default_name) or branch in PROTECTED_BRANCHES:
            continue
        if branch in in_use or branch in prs.open_branches:
            continue
        if not (
            name in ancestors
            or prs.merged_at(branch, sha)
            or content_landed(repo, name, qualified)
        ):
            continue
        results.append((branch, sha))
    return results


# ---------------------------------------------------------------------------
# Reversible delete primitives
# ---------------------------------------------------------------------------


def _archive_ref(repo: Path, kind: str, branch: str, sha: str) -> bool:
    """Point ``refs/tidy-archive/<kind>/<branch>`` at ``sha`` so the
    branch is recoverable after deletion. Reversibility per D6.2."""
    ref = f"{ARCHIVE_NS}/{kind}/{branch}"
    rc, _ = _run(["git", "update-ref", ref, sha], cwd=repo)
    return rc == 0


def _prune_one_local(repo: Path, branch: str, sha: str) -> bool:
    if not _archive_ref(repo, "local", branch, sha):
        return False
    rc, _ = _run(["git", "branch", "-D", branch], cwd=repo)
    return rc == 0


_GITHUB_RE = re.compile(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")


def _remote_url(repo: Path, remote: str) -> str:
    rc, out = _run(["git", "remote", "get-url", remote], cwd=repo)
    return out.strip() if rc == 0 else ""


def _github_slug(url: str) -> str | None:
    """Return ``owner/repo`` if ``url`` is a GitHub remote, else None."""
    m = _GITHUB_RE.search(url or "")
    return m.group(1) if m else None


def _gh_delete_ref(slug: str, branch: str) -> bool:
    """Delete a remote branch via ``gh api`` (uses gh's token directly, so
    it never blocks on a git credential prompt)."""
    import subprocess
    try:
        result = subprocess.run(
            ["gh", "api", "-X", "DELETE",
             f"repos/{slug}/git/refs/heads/{branch}"],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _prune_one_remote(repo: Path, branch: str, sha: str, remote: str) -> bool:
    # Archive first (locally) so a failed delete still leaves an undo anchor.
    if not _archive_ref(repo, "remote", branch, sha):
        return False
    # GitHub remotes: delete via `gh api` — `git push --delete` over HTTPS
    # can block on an interactive credential prompt (osxkeychain), which
    # `gh` sidesteps with its own scoped token. Non-GitHub remotes fall back
    # to `git push --delete` (prompts disabled via safe_git_env, so it fails
    # fast rather than hanging).
    slug = _github_slug(_remote_url(repo, remote))
    if slug:
        return _gh_delete_ref(slug, branch)
    rc, _ = _run(["git", "push", remote, "--delete", branch], cwd=repo, timeout=30)
    return rc == 0


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def prune(
    repo: Path,
    *,
    state_dir: Path,
    remote: bool = False,
    remote_name: str = "origin",
    dry_run: bool = False,
    confirmed: bool = False,
    prs: PullRequests | None = None,
    tidiness: Any = None,
) -> PruneResult:
    """Prune merged branches (local by default, remote when ``remote=True``)
    through the D6 guard at tier N.

    Returns a :class:`PruneResult`. When the batch exceeds the per-tick
    volume bound and ``confirmed`` is False, returns
    ``proceed=False, reason="needs_confirmation:..."`` with the candidate
    list in ``would_prune`` — the caller prompts and re-runs with
    ``confirmed=True``.
    """
    if remote:
        if tidiness is None:
            from . import tidiness as _tidiness

            tidiness = _tidiness.current()
        if not tidiness.prune_remote_branches:
            from .tidiness import SETTING

            return PruneResult(
                proceed=False,
                reason=f"tidiness {tidiness.level} keeps remote branches; set {SETTING} to "
                "balanced or tidy to prune them",
            )
    prs = pull_requests(repo, remote=remote_name) if prs is None else prs
    if remote and not prs.known:
        return PruneResult(
            proceed=False,
            reason="refused: the open pull requests could not be read, so no remote "
            "branch is safe to delete (one may be the head or base of an open pull request)",
        )
    pairs = (
        list_merged_remote(repo, remote_name, prs=prs) if remote
        else list_merged_local(repo, prs=prs)
    )
    sha_by = dict(pairs)
    candidates = [b for b, _ in pairs]
    op_class = OP_REMOTE if remote else OP_LOCAL

    def do_one(branch: str) -> bool:
        sha = sha_by[branch]
        if remote:
            return _prune_one_remote(repo, branch, sha, remote_name)
        return _prune_one_local(repo, branch, sha)

    action = AgentAction(
        agent="keel",
        op_class=op_class,
        name="prune_merged",
        candidates=candidates,
        reversible=True,
        metadata={"repo": str(repo), "remote": remote},
    )
    kind = "remote" if remote else "local"
    decision = guarded_act(
        action,
        do_one=do_one,
        state_dir=state_dir,
        dry_run=dry_run,
        volume_mode="off" if confirmed else "confirm",
        # Provenance undo handle (#665): the archive ref written before
        # deletion — the exact ref :func:`undo` consumes.
        undo_ref_for=lambda branch: f"{ARCHIVE_NS}/{kind}/{branch}",
    )
    return PruneResult(
        proceed=decision.proceed,
        pruned=list(decision.completed),
        failed=list(decision.refused),
        would_prune=list(decision.would_proceed),
        reason=decision.reason,
    )


def undo(repo: Path, branch: str, *, remote: bool = False,
         remote_name: str = "origin") -> bool:
    """Restore a pruned branch from its archive ref. Local restores the
    `refs/heads/<branch>`; remote pushes the archived sha back to the
    remote."""
    kind = "remote" if remote else "local"
    archive = f"{ARCHIVE_NS}/{kind}/{branch}"
    rc, sha = _run(["git", "rev-parse", "-q", "--verify", archive], cwd=repo)
    if rc != 0 or not sha.strip():
        return False
    sha = sha.strip()
    if remote:
        rc2, _ = _run(
            ["git", "push", remote_name, f"{sha}:refs/heads/{branch}"],
            cwd=repo, timeout=30,
        )
        return rc2 == 0
    rc2, _ = _run(["git", "update-ref", f"refs/heads/{branch}", sha], cwd=repo)
    return rc2 == 0


# ---------------------------------------------------------------------------
# Stash → archive-branch conversion (2026-07 stash policy)
# ---------------------------------------------------------------------------

_STASH_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _list_dormant_stashes(
    repo: Path, dormancy_days: int
) -> list[tuple[str, str, str]]:
    """``(sha, subject, date)`` for stashes at/over the dormancy
    threshold, dated by the stash commit's author time (same clock as
    ``git_signals.check_dormant_stashes``)."""
    from datetime import UTC, datetime

    rc, out = _run(["git", "stash", "list", "--format=%H %at %s"], cwd=repo)
    if rc != 0 or not out.strip():
        return []
    threshold = datetime.now(UTC).timestamp() - dormancy_days * 86400.0
    rows: list[tuple[str, str, str]] = []
    for line in out.splitlines():
        parts = line.split(" ", 2)
        if len(parts) < 3:
            continue
        sha, ts_str, subject = parts
        try:
            ts = float(ts_str)
        except ValueError:
            continue
        if ts > threshold:
            continue
        date = datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%d")
        rows.append((sha, subject, date))
    return rows


def _stash_branch_name(
    repo: Path, date: str, subject: str, *, taken: set[str]
) -> str:
    """``archive/stash-<date>-<sanitized-subject>``, deduped against both
    existing refs and names already claimed in this batch."""
    slug = _STASH_SLUG_RE.sub("-", subject.lower()).strip("-")[:48].strip("-")
    base = f"archive/stash-{date}-{slug or 'wip'}"
    name = base
    n = 2
    while (
        name in taken
        or _run(["git", "rev-parse", "--verify", "-q", name], cwd=repo)[0] == 0
    ):
        name = f"{base}-{n}"
        n += 1
    return name


def _drop_stash_by_sha(repo: Path, sha: str) -> bool:
    """Drop the stash entry whose commit is ``sha``. Stash refs renumber
    on every drop, so re-list and match by sha instead of trusting a
    captured ``stash@{N}`` index."""
    rc, out = _run(["git", "stash", "list", "--format=%gd %H"], cwd=repo)
    if rc != 0:
        return False
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == sha:
            rc2, _ = _run(["git", "stash", "drop", "-q", parts[0]], cwd=repo)
            return rc2 == 0
    return False


def _archive_one_stash(repo: Path, branch: str, sha: str) -> bool:
    # Branch first: a failed drop still leaves the content reachable.
    rc, _ = _run(["git", "branch", branch, sha], cwd=repo)
    if rc != 0:
        return False
    return _drop_stash_by_sha(repo, sha)


def archive_stashes(
    repo: Path,
    *,
    state_dir: Path,
    dormancy_days: int = DEFAULT_STASH_DORMANCY_DAYS,
    dry_run: bool = False,
    confirmed: bool = False,
    pr_merged: Any = None,
) -> PruneResult:
    """Convert dormant stashes to ``archive/stash-<date>-<subject>``
    branches, then drop the stash entries, through the D6 guard at
    tier N.

    Same executor contract as :func:`prune` — the archive branch IS the
    reversibility anchor (D6.2; inverse is :func:`undo_stash_archive`),
    and an over-limit batch downgrades to ``needs_confirmation`` (D6.3).
    An archive branch beats a stash on every axis that matters: it's
    visible in ``git branch``, pushable, and survives a reflog expiry.

    Returns a :class:`PruneResult` whose ``pruned`` holds the archive
    branch names created.
    """
    plan: dict[str, str] = {}  # archive branch name -> stash commit sha
    for sha, subject, date in _list_dormant_stashes(repo, dormancy_days):
        name = _stash_branch_name(repo, date, subject, taken=set(plan))
        plan[name] = sha

    action = AgentAction(
        agent="keel",
        op_class=OP_STASH,
        name="archive_stashes",
        candidates=list(plan),
        reversible=True,
        metadata={"repo": str(repo), "dormancy_days": dormancy_days},
    )
    decision = guarded_act(
        action,
        do_one=lambda branch: _archive_one_stash(repo, branch, plan[branch]),
        state_dir=state_dir,
        dry_run=dry_run,
        volume_mode="off" if confirmed else "confirm",
    )
    return PruneResult(
        proceed=decision.proceed,
        pruned=list(decision.completed),
        failed=list(decision.refused),
        would_prune=list(decision.would_proceed),
        reason=decision.reason,
    )


def undo_stash_archive(repo: Path, branch: str) -> bool:
    """Restore an archived stash: re-store the commit in the stash
    reflog, then delete the ``archive/stash-*`` branch. Inverse of one
    :func:`archive_stashes` item."""
    rc, sha = _run(["git", "rev-parse", "-q", "--verify", branch], cwd=repo)
    if rc != 0 or not sha.strip():
        return False
    sha = sha.strip()
    rc2, _ = _run(
        ["git", "stash", "store", "-m", f"restored from {branch}", sha],
        cwd=repo,
    )
    if rc2 != 0:
        return False
    rc3, _ = _run(["git", "branch", "-D", branch], cwd=repo)
    return rc3 == 0
