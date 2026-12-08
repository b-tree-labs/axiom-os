# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Delegate to a subject-matter-expert agent and return what it said.

This extension declared ``# mcp: not-applicable … no agent-invocable
capabilities``, which was true while the only verbs were start/stop/status.
Delegation falsified it: handing a request to the expert that holds the context
is precisely what a consuming harness should be able to do, and until now a
persona could only be reached from inside an interactive chat session.
"""

from __future__ import annotations

from typing import Any

from axiom.infra.skills import SkillContext, SkillResult

#: Surfaces whose ``ask`` request is Axiom's own: an agent harness over MCP, or an in-process call
#: (no surface). The CLI is a person typing, so it is not here; nor is any surface added later
#: until someone decides it belongs.
_SYSTEM_SURFACES = frozenset({"", "mcp"})


def ask(
    params: dict[str, Any] | None = None,
    ctx: SkillContext | None = None,
    **extra: Any,
) -> SkillResult:
    """Ask ``agent`` to do ``request``; return its answer.

    Called as ``ask(params, ctx)`` by the registry. Keyword ``agent`` and
    ``request`` still work for a direct call.

    The expert answers under its OWN persona with its OWN namespaced tools, so
    delegating to `rivet` gets RIVET's judgement rather than the caller's
    reasoning wearing RIVET's name. Both are read from the resolved agent and
    never supplied by the caller, so a delegation cannot borrow a name while
    keeping its own authority.

    Neither failure path runs anything: refusing after running is worse than
    not running, and an empty request burns a turn to say nothing.

    Called over MCP or in-process, the request is marked ``origin="system"``:
    an internal agent answering an internal question (CI, repositories, node
    state), so the export-control model classifier is skipped (local-only
    declarations and the keyword stage still apply). Do not pass a person's
    message through ``ask``: a person's words go through ``address``, verbatim,
    and are classified. On the CLI (``axi agents ask``) a person typed the
    request, so it stays ``person`` and is classified.
    """
    from axiom.agents.delegation import DelegationError, delegate

    surface = getattr(ctx, "surface", None) or ""
    del ctx
    if isinstance(params, dict):
        agent = str(params.get("agent") or "")
        request = str(params.get("request") or "")
    else:
        agent = str(extra.get("agent") or "")
        request = str(extra.get("request") or "")

    try:
        # The explicit, audited marker the router reads (see above). Only the surfaces where no
        # person typed the request are system; any other surface is a person.
        origin = "system" if surface in _SYSTEM_SURFACES else "person"
        out = delegate(agent, request, origin=origin)
    except DelegationError as exc:
        body = {"ok": False, "error": str(exc), "did_you_mean": exc.did_you_mean}
        return SkillResult(ok=False, value=body, errors=[str(exc)])
    return SkillResult(ok=True, value={"ok": True, "agent": out.display, "answer": out.answer})


__all__ = ["ask"]
