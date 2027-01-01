# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``next.suggest`` — the one capability the chat home, the slide-out, ``axi next``
and the MCP tool all call."""

from __future__ import annotations

import json
from typing import Any

from axiom.infra.skills import SkillContext, SkillRegistry, SkillResult, SkillSpec, default_registry

from .. import engine


def _view(raw: Any) -> dict[str, Any] | None:
    """The view context from any transport: a dict, or JSON text (MCP strings)."""
    if raw in (None, ""):
        return None
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return {"label": str(raw)}
    return parsed if isinstance(parsed, dict) else None


def _principal(params: dict[str, Any]) -> str:
    """Whose history may be read.

    A caller that STATES the principal (the web route, from its session) is
    taken at its word — including an empty one, which means nobody: no
    history is read. Falling back to this machine's operator there would hand
    an anonymous browser the node owner's recent work. Only a caller that
    states nothing (the CLI, MCP on the operator's own machine) is the open
    principal.
    """
    if "_principal" in params:
        return str(params.get("_principal") or "")
    try:
        from axiom.infra.principal import open_principal

        return str(open_principal() or "")
    except Exception:  # noqa: BLE001 - no principal: history is not read, offers still come
        return ""


def run(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    try:
        limit = int(params.get("limit") or engine.MAX_CARDS)
    except (TypeError, ValueError):
        limit = engine.MAX_CARDS
    roles = params.get("_roles") or []
    if str(params.get("surface") or "") == "home":
        return SkillResult(value=_home(params, limit))
    asker = engine.Asker(
        principal=_principal(params),
        roles=frozenset(str(r) for r in roles),
        view=_view(params.get("view_context") or params.get("view")),
    )
    return SkillResult(value=engine.suggest(asker, limit=limit))


def _reader(params: dict[str, Any]) -> Any:
    from .. import home

    return home.Reader(account=str(params.get("_account") or ""), principal=_principal(params))


def _now(params: dict[str, Any]) -> Any:
    from datetime import UTC, datetime

    raw = params.get("_now")
    return datetime.fromisoformat(str(raw)) if raw else datetime.now(UTC)


def _home(params: dict[str, Any], limit: int) -> dict[str, Any]:
    """The chat home's cards: at most three, from the reader's gold row (SC-H.1 to SC-H.7)."""
    from .. import home

    reader = _reader(params)
    if not reader.principal:
        # Nobody: no history is read; the one generic card stands alone.
        return {"cards": [c.to_dict() for c in engine.default_first(engine.Asker())], "home": True,
                "greeting": None, "stale": False, "skipped": {}}
    gold, events, collect, steps = home.resolve()
    return home.cards(reader, gold=gold, events=events, collect=collect, steps=steps, now=_now(params),
                      limit=min(limit, home.HOME_MAX))


def run_event(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """Record one card event for the reader (shown, picked, edited_sent, sent_unchanged, dismissed)."""
    from .. import home

    reader = _reader(params)
    event = str(params.get("event") or "")
    if not reader.principal:
        return SkillResult(ok=False, errors=["card events are recorded per reader; no reader is signed in"])
    if event not in home.EVENTS:
        return SkillResult(ok=False, errors=[f"unknown card event {event!r}; one of {', '.join(home.EVENTS)}"])
    home.record(home.CardEvent(
        account=reader.account, principal=reader.principal, card_id=str(params.get("card_id") or "")[:200],
        source=str(params.get("source") or "")[:40], event=event, at=_now(params),
    ))
    return SkillResult(value={"ok": True, "event": event})


def run_onboarding_restart(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """The reader asked to be shown around: the onboarding cards return."""
    return run_event({**params, "event": "onboarding_requested", "card_id": "onboarding", "source": "onboarding"}, ctx)


def run_refresh(params: dict[str, Any], ctx: SkillContext) -> SkillResult:
    """The PULSE job (``next_cards_refresh``): re-project every reader active in the last 28 days."""
    from .. import home

    return SkillResult(value=home.refresh(now=_now(params)))


def bind(registry: SkillRegistry) -> list[str]:
    names = [_bind_suggest(registry)]
    extra = (
        ("next.card_event", run_event, True, "reversible-write",
         "Record what a reader did with a chat home card: shown, picked, edited_sent, sent_unchanged or "
         "dismissed. Per reader; feeds which cards are withheld and when onboarding retires.",
         {"card_id": "the card's id", "event": "shown | picked | edited_sent | sent_unchanged | dismissed",
          "source": "the card's source (last_session, new_since, onboarding, default)"}),
        ("next.onboarding_restart", run_onboarding_restart, True, "reversible-write",
         "Bring the getting-started cards back to the chat home for the person asking (\"show me around\").",
         {}),
        ("next.cards_refresh", run_refresh, True, "reversible-write",
         "Rebuild the chat home's context (gold.reader_home_context) for every reader active in the last "
         "28 days. The PULSE job next_cards_refresh runs it every 15 minutes under the scheduler's lease.",
         {}),
    )
    for name, fn, mutating, risk, description, inputs in extra:
        if not registry.has(name):
            registry.register_skill(
                SkillSpec(name=name, fn=fn, description=description, inputs=inputs, side_effects=mutating, requires=(),
                          idempotent=name != "next.card_event", risk=risk, cost_class="lookup",
                          surfaces=("cli", "mcp", "agent_tool", "skill_md")),
                mutating=mutating,
            )
        names.append(name)
    return names


def _bind_suggest(registry: SkillRegistry) -> str:
    name = "next.suggest"
    if not registry.has(name):
        registry.register_skill(
            SkillSpec(
                name=name,
                fn=run,
                description=(
                    "What the person would plausibly do next: up to five ranked offers from what they "
                    "are looking at, who they are, and their recent work — card 1 the most "
                    "forward-looking question. Each has a kind (prompt or action), a label, and why. "
                    "Read-only; offers only what exists here."
                ),
                inputs={
                    "view_context": "optional: what the person is looking at ({surface, label, focused, …})",
                    "limit": "max offers (default and ceiling 5; 3 on the home)",
                    "surface": "optional: `home` for the chat home's at most three cards",
                },
                side_effects=False,
                idempotent=True,
                risk="read",
                cost_class="lookup",
                surfaces=("cli", "mcp", "agent_tool", "skill_md"),
            ),
            mutating=False,
        )
    return name


register = bind


def bind_default() -> SkillRegistry:
    registry = default_registry()
    bind(registry)
    return registry


__all__ = ["bind", "bind_default", "register", "run", "run_event", "run_onboarding_restart", "run_refresh"]
