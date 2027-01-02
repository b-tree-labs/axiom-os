# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``attest.remember``: ask the assistant to remember a signed entry (ADR-292 D5).

The memory holds a pointer, the entry's labels and the person's own one-line summary, never the
entry's content. Recall reads the entry through the log's door when it is asked for.
"""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillResult
from axiom.memory.references import ReferenceRefused

from .. import remember as memory
from ._common import fail


def run(params: dict[str, Any], ctx: Any = None) -> SkillResult:
    aid = str(params.get("attestation_id") or "").strip()
    summary = str(params.get("summary") or "").strip()
    if not aid:
        return fail("attestation_id is required: the entry to remember")
    if not summary:
        return fail("summary is required: one line in your own words, not the entry's text")
    if ctx is None or getattr(ctx, "principal", None) is None:
        return fail("remembering needs a signed-in person; nothing was written")
    via = str(params.get("via") or "person")
    try:
        if via == "action":
            frag = memory.acted_on(aid, what=summary, ctx=ctx)
            if frag is None:
                return fail("the action could not be remembered; nothing was written")
        else:
            frag = memory.remember(aid, summary, ctx=ctx)
    except ReferenceRefused as exc:
        return fail(str(exc))
    return SkillResult(ok=True, value={"fragment_id": frag.id, "pointer": frag.content["ref"],
                                       "summary": frag.content["summary"]},
                       actions_taken=["wrote a memory reference"])  # fmt: skip


__all__ = ["run"]
