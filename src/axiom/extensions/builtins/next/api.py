# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``POST /api/v1/next`` — the web face of ``next.suggest``.

POST because the request carries the view context (a structure, not a query
string). The person is the gate session's; with no session the offers are the
generic ones and no history is read. A sync handler: providers read stores.

No ``from __future__ import annotations``: FastAPI resolves handler
annotations at registration and ``Request`` is imported inside
``register_routes``.
"""

import logging
from typing import Any


def _claims(request: Any) -> dict:
    try:
        from axiom.webauth import session_from_cookies

        return session_from_cookies(dict(request.cookies)) or {}
    except Exception:  # noqa: BLE001 - no session: generic offers, no history
        return {}


def register_routes(router: Any, *, subpath: str = "/next") -> None:
    from fastapi import Request
    from pydantic import BaseModel

    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.skill_dispatch import WEB_SURFACE, invoke_capability
    from axiom.infra.skills import SkillContext, SkillRegistry

    from .skills import bind

    class Body(BaseModel):
        view_context: dict | None = None
        limit: int = 5
        #: ``home``: the chat home's at most three cards (SC-H.1)
        surface: str | None = None

    class EventBody(BaseModel):
        card_id: str
        event: str
        source: str = ""

    def _ctx() -> SkillContext:
        registry = SkillRegistry()
        bind(registry)
        return SkillContext(
            registry=registry, state_dir=get_user_state_dir(), logger=logging.getLogger("axi.next")
        )

    def _who(claims: dict) -> dict:
        # Whose history may be read, and in which account: the session's, or nobody's (empty).
        return {"_principal": str(claims.get("sub") or ""), "_account": str(claims.get("site") or "")}

    @router.post(subpath, tags=["next"])
    def suggest(request: Request, body: Body) -> dict:
        claims = _claims(request)
        ctx = _ctx()
        registry = ctx.registry
        # Through the dispatch chokepoint, never around it: authority gate,
        # audit and telemetry apply to a browser exactly as to the CLI and MCP.
        result = invoke_capability(
            registry,
            "next.suggest",
            {
                "view_context": body.view_context,
                "limit": body.limit,
                "surface": body.surface,
                **_who(claims),
                "_roles": list(claims.get("roles") or []),
            },
            ctx,
            surface=WEB_SURFACE,
        )
        return result.value

    @router.post(f"{subpath}/events", tags=["next"])
    def card_event(request: Request, body: EventBody) -> dict:
        """What the reader did with a home card; recorded for this reader only (SC-H.6)."""
        ctx = _ctx()
        result = invoke_capability(
            ctx.registry, "next.card_event",
            {"card_id": body.card_id, "event": body.event, "source": body.source, **_who(_claims(request))},
            ctx, surface=WEB_SURFACE,
        )
        return result.value if result.ok else {"ok": False, "errors": list(result.errors)}
