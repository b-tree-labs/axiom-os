# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Answer a question about a chart, through the platform's own model.

A site's chart lane answered "ask" by forwarding the question to a model address configured
for that site, beside the platform's chat. That gave the same person two models with two
sets of rules depending on which page they asked from. This answers it the way the browser's
chat does: the process gateway, one headless turn with that turn's authorization, audit and
deadline, on a session that belongs to the chart's site.

What the person was looking at travels WITH the question rather than being fetched here:
the panel showed them exactly that, and an answer grounded in anything else would rest on
something nobody agreed to. The route checks the site is in the caller's scope before any of
it is sent, the same check every other catalog route makes.
"""

from __future__ import annotations

from typing import Any

#: The longest description of the visible chart sent with a question.
MAX_CONTEXT_CHARS = 6000


def _brand_cli() -> str:
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name or "axi"
    except Exception:  # noqa: BLE001
        return "axi"


def model_ready() -> tuple[bool, str]:
    """Whether this process can answer, and if not the sentence that says why and what to do."""
    from axiom.extensions.builtins.chat import api as chat_api

    gateway = chat_api._process_gateway()
    problem = getattr(gateway, "config_problem", None)
    if problem:
        return False, str(problem)
    if gateway.available():
        return True, ""
    return False, _no_model()


def _no_model() -> str:
    cli = _brand_cli()
    return (f"No model is configured on this node, so the chart question was not asked. "
            f"Run `{cli} connect list` to see the presets, then `{cli} connect <preset>`.")


def compose(site: str, question: str, *, channels: list[str], window: dict[str, str],
            context: str) -> str:
    """The prompt: the site's chart, what the person saw, then their question."""
    lines = [
        f"You are answering a question about a chart from site {site}. Answer only from this "
        "site's chart data shown below and the site's own records. If that does not answer the "
        "question, say so rather than answering from elsewhere.",
        "",
        f"Site: {site}",
    ]
    if channels:
        lines.append("Channels: " + ", ".join(channels))
    if window.get("t_from") or window.get("t_to"):
        lines.append(f"Window: {window.get('t_from') or 'start'} to {window.get('t_to') or 'now'}")
    if context:
        lines += ["", "What the person sees on the chart:", context[:MAX_CONTEXT_CHARS]]
    lines += ["", "Question:", question]
    return "\n".join(lines)


def answer(site: str, question: str, *, channels: list[str] | None = None,
           window: dict[str, str] | None = None, context: str = "", principal: str = "") -> dict:
    """One answer. Never raises: a fault is an answer about the fault."""
    from axiom.extensions.builtins.chat import api as chat_api
    from axiom.extensions.builtins.chat.providers.null_render import NullRenderProvider
    from axiom.infra.orchestrator.session import Session

    channels = [str(c) for c in (channels or []) if str(c).strip()]
    window = {k: str(v) for k, v in (window or {}).items() if v}
    cited: dict[str, Any] = {"site": site, "channels": channels, "window": window}

    ready, why = model_ready()
    if not ready:
        return {"ok": False, "answer": why or _no_model(), "site": site, "cited": cited}

    session = Session()
    session.site_id = site
    session.principal_id = principal or ""
    prompt = compose(site, question, channels=channels, window=window, context=context)
    try:
        # Read at call time, so the chat's own test seam (set_turn_runner) reaches this too.
        text = chat_api._turn_runner(session, prompt, NullRenderProvider())
    except Exception as exc:  # noqa: BLE001 - the person gets a sentence, never a 500
        return {"ok": False, "answer": f"The model could not answer: {exc}", "site": site,
                "cited": cited}
    return {"ok": True, "answer": str(text or ""), "site": site, "cited": cited}


__all__ = ["MAX_CONTEXT_CHARS", "answer", "compose", "model_ready"]
