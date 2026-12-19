# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``doctor.python``: the interpreter ``axi`` runs on. What ``axi dr --python`` prints.

Scripts used to guess it as a ``python`` beside the ``axi`` command, which is wrong whenever
``axi`` is the ``install-shim`` wrapper or a uv or pipx tool's link. Asking is always right.

The path is absolute but not symlink-resolved: a virtual environment's ``bin/python`` links
to the base interpreter, and following the link leaves the environment and its packages.
"""

from __future__ import annotations

import os
import sys
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult


def interpreter_path() -> str:
    """The absolute path of the running interpreter, or ``""`` when Python cannot say."""
    return os.path.abspath(sys.executable) if sys.executable else ""


def run(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    path = interpreter_path()
    if not path:
        return SkillResult(
            ok=False,
            errors=["this interpreter does not report its own path (sys.executable is empty)"],
        )
    return SkillResult(ok=True, value={"python": path, "text": path})


__all__ = ["interpreter_path", "run"]
