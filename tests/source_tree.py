# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The source tree, listed and read once per test process, and parsed only where it matters.

A dozen guards each walk ``src/axiom`` and parse every module (about 4,700 files):
the same work repeated per guard, 20 to 50 seconds each on a loaded runner. They
share these helpers instead, so the tree is listed and read once for the whole
session (and once per xdist worker). A guard keeps its own judgement; only the
reading is shared.

Parsed trees are not kept: every module at once is about 1 GB, and eight workers each
holding that ran a CI machine out of memory. A guard first asks :func:`mentions` for a
word its finding cannot be written without, and parses only those files.

The trees are shared, so a guard must only READ them (``ast.walk`` and friends):
never set attributes on a node and never transform one.
"""

from __future__ import annotations

import ast
from functools import cache, lru_cache
from pathlib import Path


@cache
def py_files(root: Path) -> tuple[Path, ...]:
    """Every ``*.py`` under ``root``, sorted, as ``sorted(root.rglob("*.py"))`` gives."""
    return tuple(sorted(root.rglob("*.py")))


@cache
def text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def mentions(path: Path, *words: str) -> bool:
    """Whether the file's text holds any of ``words``. Cheap: decides if a parse is needed.

    Pass only a word the finding cannot be spelled without, or the guard goes blind."""
    source = text(path)
    return any(word in source for word in words)


@lru_cache(maxsize=32)
def tree(path: Path) -> ast.Module:
    """The parsed module. Raises ``SyntaxError`` exactly as ``ast.parse`` would."""
    return ast.parse(text(path))
