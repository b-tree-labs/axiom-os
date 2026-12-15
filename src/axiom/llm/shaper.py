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

The Anthropic-format builders join in a later slice. The helpers that choose the field names stay
in :mod:`axiom.llm.gateway` for now, where tests import them; this module calls them at run time.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from typing import Any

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
) -> ShapedRequest:
    """The OpenAI-format (chat/completions) request for this provider and call."""
    from axiom.llm import gateway as g

    payload: dict[str, Any] = {
        "model": provider.model,
        "messages": g._openai_messages(system, messages),
        **g._openai_token_limit(provider, max_tokens),
        **g._reasoning_fields(provider, reasoning_effort),
    }
    if stream:
        payload["stream"] = True
        # Without this an OpenAI-format stream reports no usage at all (P0.6-A2).
        payload["stream_options"] = {"include_usage": True}
    if tools:
        payload["tools"] = tools
    return ShapedRequest(payload=payload, timeout=g._request_timeout(provider, default_timeout))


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
