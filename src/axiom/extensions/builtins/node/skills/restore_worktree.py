# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``node.restore_worktree``: put back a worktree ``node.reap_worktrees`` removed."""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

from .. import reap
from .inventory import _state_dir


def run(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    path = params.get("path")
    if not path:
        return SkillResult(
            ok=False,
            value={"restored": False},
            errors=["path is required: the worktree reap removed"],
        )
    out = reap.restore(_state_dir(ctx), path)
    if not out["restored"]:
        return SkillResult(ok=False, value=out, errors=[out["reason"]])
    return SkillResult(
        ok=True,
        value=out,
        actions_taken=[
            f"restored {out['path']}" + (f" on {out['branch']}" if out.get("branch") else "")
        ],
    )


__all__ = ["run"]
