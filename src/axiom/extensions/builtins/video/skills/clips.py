# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``video.clips``: the clips kept on the node, one per event, from their JSON files. Reads only.

A source's clips outlive its declaration, as its events do, so a name nothing
declares is answered with its clips (often none), never refused (VID-045).
"""

from __future__ import annotations

from typing import Any

from axiom.extensions.builtins.instrument.shared.state import InvalidInstrumentName
from axiom.infra.skills import SkillContext, SkillResult

from .. import clips
from ._common import refuse, source_name, state_dir


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Params: ``name`` (optional, one source), ``since`` (optional ISO-8601 time)."""
    since = str(params.get("since") or "").strip() or None
    try:
        rows = clips.read_clips(state_dir(ctx), stream=source_name(params) or None, since=since)
    except InvalidInstrumentName as exc:
        return refuse(str(exc))
    except ValueError as exc:
        return refuse(f"since: {exc}")
    return SkillResult(value={"clips": rows})


__all__ = ["run"]
