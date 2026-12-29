# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Dependabot patch bumps that touch only lockfiles (RIVET R9, #2398).

A dependency change is a protected path: a person decides it. A repository may turn on one
narrow exception, ``[dependabot] land_patch_lockfile = true`` (off unless set). With it on, a
pull request held only as ``protected:dependency`` lands like any other green pull request when
all of these hold:

- its author is Dependabot and its branch is a ``dependabot/`` branch;
- every commit on the branch was authored by Dependabot (a commit a person pushed holds it);
- every changed file is a known lockfile (``LOCKFILE_PATTERNS``), and no other protected
  category matches;
- every dependency in Dependabot's own commit metadata (the ``updated-dependencies`` block)
  says ``update-type: version-update:semver-patch``. A grouped pull request is held if any
  one dependency is not a patch, and missing or unread metadata holds it. The title is never
  read.

The required checks, a conflict, a draft, a hold label, ``land = false`` and the kill switch
decide afterwards exactly as for any other pull request. Anything Dependabot opens that misses
a rule keeps its ``protected:`` hold, with a reason code naming the rule it missed.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from axiom.extensions.builtins.release.lander.grouping import is_dependabot
from axiom.extensions.builtins.release.lander.model import OpenPull, PullCommit
from axiom.extensions.builtins.release.lander.protect import config_categories

#: The landing's reason code; the hold codes follow.
LANDED = "dependabot-patch-lockfile"
NOT_DEPENDABOT = "dependabot-not-dependabot"
FOREIGN_COMMIT = "dependabot-foreign-commit"
NOT_LOCKFILE_ONLY = "dependabot-not-lockfile-only"
PROTECTED_PATH = "dependabot-protected-path"
METADATA_MISSING = "dependabot-metadata-missing"
UPDATE_TYPE_UNKNOWN = "dependabot-update-type-unknown"
NOT_PATCH = "dependabot-not-patch"

HOLD_CODES = (
    NOT_DEPENDABOT,
    FOREIGN_COMMIT,
    NOT_LOCKFILE_ONLY,
    PROTECTED_PATH,
    METADATA_MISSING,
    UPDATE_TYPE_UNKNOWN,
    NOT_PATCH,
)

#: Logins Dependabot appears under: the pull request author as ``gh`` reports it, and the
#: commit author.
DEPENDABOT_LOGINS = frozenset({"app/dependabot", "dependabot[bot]", "dependabot"})

#: Lockfiles: generated files that pin resolved versions. A manifest (``pyproject.toml``,
#: ``package.json``, ``requirements*.txt``, ``go.mod``, ``Cargo.toml``...) is not one.
LOCKFILE_PATTERNS = (
    r"(^|/)uv\.lock$",
    r"(^|/)poetry\.lock$",
    r"(^|/)Pipfile\.lock$",
    r"(^|/)pdm\.lock$",
    r"(^|/)package-lock\.json$",
    r"(^|/)npm-shrinkwrap\.json$",
    r"(^|/)pnpm-lock\.yaml$",
    r"(^|/)yarn\.lock$",
    r"(^|/)bun\.lockb?$",
    r"(^|/)Cargo\.lock$",
    r"(^|/)go\.sum$",
    r"(^|/)Gemfile\.lock$",
    r"(^|/)composer\.lock$",
    r"(^|/)mix\.lock$",
    r"(^|/)pubspec\.lock$",
    r"(^|/)packages\.lock\.json$",
    r"(^|/)gradle\.lockfile$",
    r"(^|/)Package\.resolved$",
)
_LOCKFILES = tuple(re.compile(pattern) for pattern in LOCKFILE_PATTERNS)

_PATCH = "version-update:semver-patch"
_BLOCK = re.compile(r"^updated-dependencies:\s*$(.*?)^\.\.\.\s*$", re.MULTILINE | re.DOTALL)
_ENTRY = re.compile(r"^- dependency-name:\s*(\S+)\s*$", re.MULTILINE)
_UPDATE_TYPE = re.compile(r"^\s+update-type:\s*(\S+)\s*$", re.MULTILINE)


@dataclass(frozen=True)
class Verdict:
    """Whether the exception admits a pull request, the reason code, and why in words."""

    eligible: bool
    code: str
    detail: str

    def hold(self, protected: str) -> str:
        """The hold text: the ``protected:`` reason first, so every reader of it still works."""
        return f"{protected} ({self.code}: {self.detail})"


def is_lockfile(path: str) -> bool:
    return any(pattern.search(path) for pattern in _LOCKFILES)


def _is_bot(login: str) -> bool:
    return login.strip().lower() in DEPENDABOT_LOGINS


def updates_from(message: str) -> tuple[tuple[str, str], ...] | None:
    """``(dependency, update-type)`` pairs from one commit message; None when it has no block.

    An entry with no ``update-type`` line has an empty type.
    """
    found = _BLOCK.search(message)
    if found is None:
        return None
    block = found.group(1)
    starts = list(_ENTRY.finditer(block))
    pairs: list[tuple[str, str]] = []
    for index, start in enumerate(starts):
        end = starts[index + 1].start() if index + 1 < len(starts) else len(block)
        kind = _UPDATE_TYPE.search(block, start.end(), end)
        pairs.append((start.group(1), kind.group(1) if kind else ""))
    return tuple(pairs)


def _metadata(commits: Sequence[PullCommit]) -> Verdict | None:
    """The hold for missing, unknown or non-patch metadata; None when every bump is a patch."""
    if not commits:
        return Verdict(False, METADATA_MISSING, "the branch's commits were not read")
    updates: list[tuple[str, str]] = []
    for commit in commits:
        pairs = updates_from(commit.message)
        if not pairs:
            return Verdict(False, METADATA_MISSING, "a commit has no updated-dependencies metadata")
        updates.extend(pairs)
    unknown = sorted({name for name, kind in updates if not kind})
    if unknown:
        return Verdict(False, UPDATE_TYPE_UNKNOWN, f"no update-type for {', '.join(unknown)}")
    larger = sorted({f"{name} is {kind}" for name, kind in updates if kind != _PATCH})
    if larger:
        return Verdict(
            False, NOT_PATCH, f"{'; '.join(larger)}; only patch bumps land without a person"
        )
    return None


def patch_lockfile_verdict(pull: OpenPull, config: object) -> Verdict | None:
    """The verdict for a Dependabot pull request, or None when the rule does not apply.

    It does not apply when the switch is off, or when nothing about the pull request says
    Dependabot (neither its branch nor its author).
    """
    if not getattr(config, "dependabot_land_patch_lockfile", False):
        return None
    branch = is_dependabot(pull)
    author = _is_bot(pull.author)
    if not (branch or author):
        return None
    if not (branch and author):
        return Verdict(
            False,
            NOT_DEPENDABOT,
            f"author {pull.author or 'unknown'} on branch {pull.head_ref}; both must be Dependabot's",
        )
    foreign = sorted(
        {
            ", ".join(commit.authors) or "unknown"
            for commit in pull.commits
            if not commit.authors or not all(_is_bot(login) for login in commit.authors)
        }
    )
    if foreign:
        return Verdict(False, FOREIGN_COMMIT, f"a commit by {'; '.join(foreign)} is on the branch")
    others = sorted(path for path in pull.files if not is_lockfile(path))
    if not pull.files or others:
        named = ", ".join(others[:5]) if others else "no changed files were read"
        return Verdict(False, NOT_LOCKFILE_ONLY, f"{named}; only lockfiles land without a person")
    categories = [category for category in config_categories(pull.files, config) if category != "dependency"]
    if categories:
        return Verdict(False, PROTECTED_PATH, f"a lockfile under {', '.join(categories)}")
    held = _metadata(pull.commits)
    if held is not None:
        return held
    names = sorted({name for commit in pull.commits for name, _ in updates_from(commit.message) or ()})
    return Verdict(True, LANDED, f"patch bump of {', '.join(names)}, lockfiles only")


def admits(pull: OpenPull, config: object) -> bool:
    """True when the exception lets this pull request past its dependency hold."""
    verdict = patch_lockfile_verdict(pull, config)
    return verdict is not None and verdict.eligible


def relax(pull: OpenPull, config: object, protected: str) -> str:
    """The live hold for a ``protected:`` reason: empty when the exception admits it.

    Off, or not a Dependabot pull request: the reason comes back unchanged.
    """
    verdict = patch_lockfile_verdict(pull, config)
    if verdict is None:
        return protected
    if verdict.eligible:
        return ""
    return verdict.hold(protected)


__all__ = [
    "DEPENDABOT_LOGINS",
    "HOLD_CODES",
    "LANDED",
    "LOCKFILE_PATTERNS",
    "Verdict",
    "admits",
    "is_lockfile",
    "patch_lockfile_verdict",
    "relax",
    "updates_from",
]
