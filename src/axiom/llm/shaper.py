# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The call shaper, first slice (routing plan P1.2; spec-routing-strategies C2).

One place builds an OpenAI-format request from a provider's declared facts: the model, the
messages, the token-limit field the provider takes, its reasoning fields, tools, and for a stream
the flags that make the server report usage. The gateway's request builders call
:func:`shape_openai` and set no request field themselves; a static test holds them to that.

A refusal that states the output limit is answered once with the request lowered to that limit
(:func:`lower_after_refusal`); the lowering is recorded as an :class:`Adjustment` (``shaper_adjusted``
in the receipt). A second refusal is the provider's failure.

Effort is mapped, not passed (C2 rule 2). When the turn carries an effort decision
(``effort_seat.EffortDecision``), :func:`shape_effort` maps its level onto this provider's own
control (``effort.map_effort``), for this model: a fallback to another model is shaped, and so
mapped, again. A thinking model gets room (rule 3): the output limit grows by the model's declared
multiplier, never above the provider's declared maximum, and a reasoning budget stays strictly
below it. What was asked and what the model was given are returned as the plan's
:class:`~axiom.llm.route_plan.EffortAxis`. With no decision the request is shaped exactly as it
was before the effort seat existed.

The Anthropic-format builders take only their effort fields from here (:func:`anthropic_effort`);
the rest of that request joins in a later slice. The helpers that choose the field names stay in
:mod:`axiom.llm.gateway` for now, where tests import them; this module calls them at run time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

from axiom.llm.effort import SYSTEM_LINE, capability_for, map_effort, to_level
from axiom.llm.route_plan import EffortAxis

#: The effort styles each wire format can carry. A style the format in use cannot carry sends nothing.
WIRE_STYLES: dict[str, tuple[str, ...]] = {
    "openai": ("reasoning_effort", "chat_template_kwargs", "thinking_toggle", "think", "openrouter", "system_line"),
    # ``anthropic_budget`` is mapped but not sent: enabled thinking returns thinking blocks that a tool
    # loop must send back unchanged, and the gateway's message conversion does not carry them yet.
    "anthropic": ("anthropic_effort", "system_line"),
}

#: The payload fields that hold the output limit, by the name a provider takes.
_LIMIT_FIELDS = ("max_tokens", "max_completion_tokens")

#: A refusal that is about the output limit mentions one of these.
_ABOUT_THE_LIMIT = re.compile(
    r"max_tokens|max_completion_tokens|completion tokens|output tokens|max tokens", re.I
)

#: The number a refusal gives as the most the model accepts.
_STATED_LIMIT = re.compile(
    r"(?:less than or equal to|<=|at most|no more than|up to|maximum(?: value| allowed| output)?(?: of| is)?)"
    r"\D{0,12}(\d[\d,]*)",
    re.I,
)


@dataclass(frozen=True)
class Adjustment:
    """One field the shaper lowered after a refusal, for the receipt."""

    field: str
    was: Any
    now: Any
    cause: str


@dataclass(frozen=True)
class ShapedRequest:
    """A request ready to send: its JSON body, its time limit in seconds, and what was lowered."""

    payload: dict[str, Any]
    timeout: float
    adjustments: tuple[Adjustment, ...] = ()
    #: The effort axis for this call: what was decided and what this model was given; None when nothing was set.
    effort: EffortAxis | None = None


def shape_effort(
    provider: Any,
    max_tokens: int,
    effort: Any = None,
    *,
    reasoning_effort: str | None = None,
    wire: str = "openai",
) -> tuple[dict[str, Any], str, int, EffortAxis | None]:
    """The effort part of a request to ``provider``: ``(fields, system_line, max_tokens, axis)``.

    ``effort`` is the turn's decision or None. ``fields`` are request fields in the provider's own
    form, ``system_line`` is text to add to the system prompt ("" for none), ``max_tokens`` is the
    output limit with room for reasoning, and ``axis`` records it all for the plan.
    """
    from axiom.llm import gateway as g

    level = str(getattr(effort, "level", "") or "")
    if effort is None or not level:
        # No decision: the caller's word, else the provider's static setting, sent as it always was.
        word = (reasoning_effort or getattr(provider, "reasoning_effort", "") or "").strip()
        fields = g._reasoning_fields(provider, reasoning_effort) if wire == "openai" else {}
        if effort is None and not word:
            return fields, "", max_tokens, None
        rule = getattr(effort, "rule", "") or ("request" if reasoning_effort else "provider_default")
        asked = to_level(word)
        return fields, "", max_tokens, EffortAxis(
            level=asked,
            rule=rule if word else "none",
            kind=str(getattr(effort, "kind", "") or ""),
            applied=asked if fields else "",
            note="" if fields or not word else "nothing sent: no effort control is declared for this model",
            strategy=str(getattr(effort, "strategy", "") or ""),
            strategy_version=str(getattr(effort, "version", "") or ""),
            model=str(provider.model or ""),
            model_class=str(getattr(effort, "model_class", "") or ""),
        )

    cap = capability_for(provider)
    budget = int(getattr(effort, "max_reasoning_tokens", None) or 0)
    word = str(getattr(effort, "word", "") or "")
    notes: list[str] = []
    fields: dict[str, Any] = {}
    applied = ""
    if cap.style != "none" and cap.style not in WIRE_STYLES.get(wire, ()):
        notes.append(f"nothing sent: the {wire} wire format does not carry the {cap.style} style")
    else:
        fields, applied, note = map_effort(level, cap, word=word, max_tokens=max_tokens, max_reasoning_tokens=budget)
        # A thinking model gets room (C2 rule 3), then the mapping is done again against the limit it will have.
        if applied not in ("", "none") and cap.spends_output and cap.output_multiplier > 1:
            maximum = int(getattr(provider, "max_output_tokens", 0) or 0)
            if maximum <= 0:
                notes.append("output limit not raised: the provider declares no maximum output")
            else:
                roomy = min(int(max_tokens * cap.output_multiplier), maximum)
                if roomy > max_tokens:
                    max_tokens = roomy
                    fields, applied, note = map_effort(
                        level, cap, word=word, max_tokens=max_tokens, max_reasoning_tokens=budget
                    )
        notes.insert(0, note)
    fields = dict(fields)
    system_line = str(fields.pop(SYSTEM_LINE, "") or "")
    sent_budget = next(
        (v for v in (
            fields.get("thinking_token_budget"),
            (fields.get("thinking") or {}).get("budget_tokens") if isinstance(fields.get("thinking"), dict) else None,
            (fields.get("reasoning") or {}).get("max_tokens") if isinstance(fields.get("reasoning"), dict) else None,
            (fields.get("thinkingConfig") or {}).get("thinkingBudget"),
        ) if isinstance(v, int) and v > 0),
        None,
    )
    axis = EffortAxis(
        level=level,
        rule=str(getattr(effort, "rule", "") or "none"),
        kind=str(getattr(effort, "kind", "") or ""),
        applied=applied,
        note="; ".join(n for n in notes if n),
        strategy=str(getattr(effort, "strategy", "") or ""),
        strategy_version=str(getattr(effort, "version", "") or ""),
        model=str(provider.model or ""),
        model_class=str(getattr(effort, "model_class", "") or ""),
        lowered_by=str(getattr(effort, "lowered_by", "") or ""),
        max_reasoning_tokens=sent_budget if sent_budget is not None else (budget or None),
    )
    return fields, system_line, max_tokens, axis


def anthropic_effort(provider: Any, max_tokens: int, effort: Any = None) -> tuple[dict[str, Any], int, EffortAxis | None]:
    """The effort fields of an Anthropic-format request: ``(fields, max_tokens, axis)``.

    A system-prompt style is not carried on this path yet (its system prompt is built by the gateway
    with cache markers), so such a line is dropped and the axis says nothing was sent.
    """
    fields, line, max_tokens, axis = shape_effort(provider, max_tokens, effort, wire="anthropic")
    if line and axis is not None:
        axis = replace(axis, applied="", note="nothing sent: a system-prompt line is not carried on the anthropic path")
    return fields, max_tokens, axis


def shape_openai(
    provider: Any,
    messages: list[dict[str, Any]],
    system: str,
    tools: list[dict[str, Any]] | None,
    max_tokens: int,
    *,
    reasoning_effort: str | None = None,
    stream: bool = False,
    default_timeout: float = 180,
    effort: Any = None,
) -> ShapedRequest:
    """The OpenAI-format (chat/completions) request for this provider and call.

    ``effort`` is the turn's effort decision (``effort_seat.EffortDecision``) or None; see
    :func:`shape_effort`.
    """
    from axiom.llm import gateway as g

    effort_fields, system_line, max_tokens, axis = shape_effort(
        provider, max_tokens, effort, reasoning_effort=reasoning_effort, wire="openai"
    )
    if system_line and _stable_layout():
        # The line changes with the turn's effort. In the stable layout nothing that varies per turn
        # sits above the conversation, so it rides the newest person's message, after the history.
        messages = _with_turn_line(messages, system_line)
    elif system_line:
        system = f"{system}\n\n{system_line}" if system else system_line
    payload: dict[str, Any] = {
        "model": provider.model,
        "messages": g._openai_messages(system, messages),
        **g._openai_token_limit(provider, max_tokens),
        **effort_fields,
    }
    if stream:
        payload["stream"] = True
        # Without this an OpenAI-format stream reports no usage at all (P0.6-A2).
        payload["stream_options"] = {"include_usage": True}
    if tools:
        payload["tools"] = tools
    return ShapedRequest(payload=payload, timeout=g._request_timeout(provider, default_timeout), effort=axis)


def _stable_layout() -> bool:
    """``chat.prompt.stable_layout``; any settings trouble reads as off, today's layout."""
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        value = SettingsStore().get("chat.prompt.stable_layout", False)
    except Exception:  # noqa: BLE001 - the layout never costs a call
        return False
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return value is True


def _with_turn_line(messages: list[dict[str, Any]], line: str) -> list[dict[str, Any]]:
    """``messages`` with ``line`` after the words of the newest person's message; the input is not changed."""
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            changed: Any = f"{content}\n\n{line}" if content else line
        elif isinstance(content, list):
            changed = [*content, {"type": "text", "text": line}]
        else:
            break
        return [*messages[:index], {**message, "content": changed}, *messages[index + 1 :]]
    return [*messages, {"role": "user", "content": line}]


def lower_after_refusal(shaped: ShapedRequest, refusal: str) -> ShapedRequest | None:
    """The request lowered to the output limit the refusal states, or None when it states none below ours.

    Only the output-limit field is lowered, once per call: a refusal that is about anything else, names no
    number, or names a number that is not below what was sent is the provider's failure.
    """
    field = next((f for f in _LIMIT_FIELDS if f in shaped.payload), None)
    if field is None or not _ABOUT_THE_LIMIT.search(refusal or ""):
        return None
    was = shaped.payload[field]
    for match in _STATED_LIMIT.finditer(refusal):
        now = int(match.group(1).replace(",", ""))
        if 0 < now < was:
            return ShapedRequest(
                payload={**shaped.payload, field: now},
                timeout=shaped.timeout,
                adjustments=(*shaped.adjustments, Adjustment(field, was, now, refusal[:160])),
                effort=shaped.effort,
            )
    return None


def _without(shaped: ShapedRequest, name: str) -> ShapedRequest:
    return replace(shaped, payload={k: v for k, v in shaped.payload.items() if k != name})


def without_tools(shaped: ShapedRequest) -> ShapedRequest:
    """The request without its tool definitions (a server that rejects them)."""
    return _without(shaped, "tools")


def without_usage_flag(shaped: ShapedRequest) -> ShapedRequest:
    """The request without the field that asks a stream to report usage (a server that does not know it)."""
    return _without(shaped, "stream_options")
