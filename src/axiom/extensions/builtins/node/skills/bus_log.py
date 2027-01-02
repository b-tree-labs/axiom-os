# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``node.bus_log``: the node's bus log against its disk limits. Reads only.

The bus log (``<state dir>/bus``, :mod:`axiom.infra.bus.durable_log`) is bounded by a total
cap, a per-file cap, an age and a free-space floor, each derived from the node or overridden.
This reports the effective value of each and where it came from, the bytes on disk against the
cap, every file, the oldest event still kept, what the caps removed, and whether the low-disk
guard holds the log.
"""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillContext, SkillResult


def run(params: dict[str, Any], ctx: SkillContext | None = None) -> SkillResult:
    from axiom.infra.bus import durable_log

    state_dir = getattr(ctx, "state_dir", None) if ctx is not None else None
    value = durable_log.status(state_dir)
    usage = value["usage"]
    return SkillResult(
        ok=True,
        value=value,
        actions_taken=[
            f"read the bus log: {usage['total_bytes']} of {usage['max_bytes']} bytes in "
            f"{usage['files']} file(s)"
        ],
    )


__all__ = ["run"]
