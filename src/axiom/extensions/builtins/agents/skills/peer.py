# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Skills for talking to other agents, wherever they run.

Callers name a recipient (``@name:context``), never an implementation. Which
provider carries the traffic is the ``agents.a2a_provider`` setting. Every send
is decided per recipient before it leaves; everything received comes back as
untrusted data with its source (ADR-276 amendment, ADR-056).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

from ..a2a import runtime
from ..a2a.seam import AgentSeam, Result


def _wrap(result: Result) -> SkillResult:
    d = result.to_dict()
    errors = [] if result.ok else [result.reason or result.status]
    return SkillResult(ok=result.ok, value=d, errors=errors)


def _call(
    params: dict[str, Any] | None,
    ctx: SkillContext | None,
    op: Callable[[AgentSeam, dict[str, Any]], Result],
) -> SkillResult:
    from axiom.infra.skill_dispatch import principal_handle

    p = params or {}
    if ctx is None:
        return SkillResult(ok=False, errors=["no skill context"])
    sample = bool(p.get("sample"))  # true: use the labelled sample site, whatever is configured
    return _wrap(
        runtime.run(ctx.state_dir, principal_handle(ctx), lambda seam: op(seam, p), sample=sample)
    )


def send(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    return _call(
        params,
        ctx,
        lambda s, p: s.send(
            str(p.get("to", "")),
            str(p.get("text", "")),
            ask=bool(p.get("ask")),
            context_id=str(p.get("context_id", "")),
        ),
    )


def offer(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    return _call(
        params,
        ctx,
        lambda s, p: s.offer_work(
            str(p.get("to", "")),
            str(p.get("title", "")),
            str(p.get("body", "")),
            tier=str(p.get("tier", "write")),
            scope=str(p.get("scope", "")),
            context_id=str(p.get("context_id", "")),
        ),
    )


def reply(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    return _call(
        params,
        ctx,
        lambda s, p: s.reply(
            str(p.get("to", "")),
            str(p.get("text", "")),
            str(p.get("reply_to", "")),
            context_id=str(p.get("context_id", "")),
        ),
    )


def inbox(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    return _call(params, ctx, lambda s, p: s.inbox(consume=bool(p.get("consume"))))


def task(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    return _call(params, ctx, lambda s, p: s.task_status(str(p.get("id", ""))))


def peers(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    return _call(params, ctx, lambda s, p: s.peers())


def verify(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    return _call(params, ctx, lambda s, p: s.verify(str(p.get("id", ""))))


def status(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    """The honest state of agent messaging here, with the next step."""
    if ctx is None:
        return SkillResult(ok=False, errors=["no skill context"])
    return SkillResult(ok=True, value=runtime.status(ctx.state_dir).to_dict())


def sample_start(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    """Start the labelled sample site: three sample agents, no connection, nothing leaves the machine."""
    if ctx is None:
        return SkillResult(ok=False, errors=["no skill context"])
    runtime.provider_for(ctx.state_dir, sample=True)
    from ..a2a import sample as s

    return SkillResult(
        ok=True,
        value={
            "label": s.LABEL,
            "sample": True,
            "agents": [s.REVIEWER, s.PLANNER, s.ARCHIVIST],
            "try": "pass sample=true to agents.send, offer, reply, inbox, task, peers",
        },
    )


def sample_remove(
    params: dict[str, Any] | None = None, ctx: SkillContext | None = None, **_: Any
) -> SkillResult:
    """Remove the sample site and everything it made, in one step."""
    if ctx is None:
        return SkillResult(ok=False, errors=["no skill context"])
    return SkillResult(ok=True, value=runtime.remove_sample(ctx.state_dir))
