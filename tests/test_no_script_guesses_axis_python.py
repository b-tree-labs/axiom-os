# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""No shell script guesses which Python ``axi`` runs on from where ``axi`` is.

``$(dirname "$(command -v axi)")/python`` is right only when ``axi`` is a virtual
environment's console script. Where ``axi`` is the ``install-shim`` wrapper in
``~/.local/bin``, or a uv or pipx tool's link, the guessed file does not exist, and a
consumer's script reported that as a missing identity key. Ask instead: ``axi dr --python``.

Acceptance row: AXPY-11 (with a negative control proving the scan can fail).
"""

from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCANNED = ("scripts", ".github")
SUFFIXES = {".sh", ".bash", ".zsh", ".yml", ".yaml", ""}

#: ``dirname`` of a lookup of the axi command (``command -v``, ``which``, ``type -P``), with a
#: ``python`` named next to it: the shapes the guess has been written in.
_LOOKUP = r"(?:command\s+-v|which|type\s+-[pP])\s+[\"']?\$?\{?[A-Za-z_]*axi"
GUESS = re.compile(
    r"dirname\s+[\"']?\$\(\s*" + _LOOKUP + r".{0,80}?python",
    re.IGNORECASE,
)
#: The same guess split over two lines: a variable holding the lookup, then dirname + python.
_HOLDER = re.compile(r"^\s*(?:local\s+|export\s+)?([A-Za-z_]\w*)=[\"']?\$\(\s*" + _LOOKUP, re.M)


def _guesses(text: str) -> list[str]:
    found = [m.group(0) for m in GUESS.finditer(text)]
    for m in _HOLDER.finditer(text):
        var = re.escape(m.group(1))
        split = re.compile(r"dirname\s+[\"']?\$\{?" + var + r"\}?.{0,80}?python", re.IGNORECASE)
        found += [s.group(0) for s in split.finditer(text)]
    return found


def _is_shell(path: Path) -> bool:
    if path.suffix not in SUFFIXES:
        return False
    if path.suffix:
        return True
    try:
        head = path.open("rb").read(64)
    except OSError:
        return False
    return head.startswith(b"#!") and (b"sh" in head.split(b"\n", 1)[0])


def test_axpy_11_no_script_derives_python_from_the_axi_command():
    offenders = []
    for top in SCANNED:
        root = REPO / top
        if not root.is_dir():
            continue
        for path in sorted(p for p in root.rglob("*") if p.is_file() and _is_shell(p)):
            text = path.read_text(encoding="utf-8", errors="replace")
            for hit in _guesses(text):
                offenders.append(f"{path.relative_to(REPO)}: {hit}")
    assert not offenders, (
        "These scripts guess axi's Python from where the axi command lives. That is wrong "
        "whenever axi is the install-shim wrapper or a uv/pipx tool link. Ask axi instead: "
        "PY=\"$(axi dr --python)\".\n  " + "\n  ".join(offenders)
    )


def test_axpy_11_negative_control_the_scan_catches_each_known_shape():
    shapes = [
        'PY="$(dirname "$(command -v axi)")/python"',
        "py=$(dirname $(which axi))/python3",
        'PY="$(dirname "$(command -v "$AXI_BIN")")/python"',
        'AXI_PATH="$(command -v axi)"\nPY="$(dirname "$AXI_PATH")/python"',
    ]
    for shape in shapes:
        assert _guesses(shape), shape
    assert not _guesses('PY="$(axi dr --python)"')
    assert not _guesses('if command -v axi >/dev/null; then axi hygiene; fi')
