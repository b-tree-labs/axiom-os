# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The timeline imports only the standard library, because a slim package carries it (ADR-270).

A control-zone machine has no dependencies installed: nothing in the timeline may
import another Axiom module or a third-party package.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import axiom.extensions.builtins.data_platform.daq.timeline as timeline

ROOT = Path(timeline.__file__).parent


def _imports(path: Path):
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                yield 0, a.name
        elif isinstance(node, ast.ImportFrom):
            yield node.level, node.module or ""


def test_every_import_in_every_module_is_standard_library_or_a_sibling():
    modules = sorted(ROOT.glob("*.py"))
    assert len(modules) >= 5
    offenders = []
    for path in modules:
        for level, name in _imports(path):
            if level == 1:
                continue  # a sibling inside the timeline package
            top = name.partition(".")[0]
            if level > 1 or top not in sys.stdlib_module_names:
                offenders.append(f"{path.name}: {'.' * level}{name}")
    assert offenders == []


def test_the_check_would_catch_an_import_outside_the_standard_library(tmp_path):
    bad = tmp_path / "bad.py"
    bad.write_text("import yaml\nfrom axiom import x\nfrom .. import y\nimport json\n")
    found = [(lvl, n) for lvl, n in _imports(bad)]
    outside = [
        (lvl, n)
        for lvl, n in found
        if lvl > 1 or (lvl == 0 and n.partition(".")[0] not in sys.stdlib_module_names)
    ]
    assert outside == [(0, "yaml"), (0, "axiom"), (2, "")]
