"""Are two sets of changed files unrelated? One rule for the whole landing queue.

A test result stands for a main that has moved since only when the movement cannot matter to
it. Files cannot prove that, so the rule is strict and every doubt counts as related:

* a file in common;
* a shared path on either side: what the package protects (migrations, dependency manifests
  and lockfiles, CI workflows, test setup, security, pricing), the config's ``[human_paths]``
  and ``batch_alone_paths``;
* the same part of the repository. A part is a top directory, or one below ``services/``,
  ``apps/`` and ``actions/``. Tests, libraries, dot directories and files at the top belong
  to every part, because code anywhere may use them. ``docs/`` and a top ``.md`` file belong
  to none;
* a list that could not be read whole.

Documents alone, on either side, matter to nothing, unless one is itself protected.

``parts=False`` (``[queue] land_unrelated = "files"``) leaves out the third point, and the
caller leaves ``batch_alone_paths`` out of the second.

What it cannot see: one service calling another, or a test that reads a document. Main's own
run on the landed commit, and the auto-revert behind it, catch those.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

_HOLDS_PARTS = {"services", "apps", "actions"}
_EVERYONES = re.compile(r"^(\..*|tests?|e2e|libs?|packages|shared|common)$", re.I)


def _part(path: str) -> str | None:
    """The part of the repository a file belongs to. Empty: every part. None: no part."""
    top, *rest = path.split("/")
    if not rest:
        return None if top.lower().endswith(".md") else ""
    if top == "docs":
        return None
    if _EVERYONES.match(top):
        return ""
    return f"{top}/{rest[0]}" if top in _HOLDS_PARTS and len(rest) > 1 else top


def _shared(paths: Iterable[str], extra: Iterable[re.Pattern[str]]) -> str:
    """The first shared path, in words. Empty when there is none."""
    try:
        from axiom.extensions.builtins.release.lander.dependabot import is_lockfile
        from axiom.extensions.builtins.release.lander.protect import (
            DEPENDENCY_PATTERNS,
            protected_categories,
        )
    except ImportError:  # an older package: no list, so no proof
        return "the installed package has no list of protected paths"
    for path in paths:
        if (any(p.search(path) for p in extra) or is_lockfile(path)
                or protected_categories([path], dependency_patterns=DEPENDENCY_PATTERNS)):
            return f"{path} is a shared path"
    return ""


def related(ours: Iterable[str] | None, theirs: Iterable[str] | None, extra: Iterable[re.Pattern[str]] = (),
            *, parts: bool = True) -> str:
    """Why the two may matter to each other. Empty when they are unrelated."""
    if ours is None or theirs is None:
        return "a list of changed files could not be read whole"
    one, two = set(ours), set(theirs)
    if one & two:
        return f"both change {min(one & two)}"
    extra = tuple(extra)
    if any(all(_part(p) is None for p in side) and not _shared(sorted(side), extra) for side in (one, two)):
        return ""
    why = _shared(sorted(one | two), extra)
    if why or not parts:
        return why
    mine, other = ({part: path for path in sorted(files, reverse=True) if (part := _part(path)) is not None}
                   for files in (one, two))
    if mine and other:
        if mine.keys() & other.keys() - {""}:
            return f"both change {min(mine.keys() & other.keys() - {''})}"
        if "" in mine or "" in other:
            return f"{mine.get('') or other['']} may matter to every part"
    return ""
