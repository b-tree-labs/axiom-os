# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Token-aware conversation sliding window.

Decides which messages fit in the model's context budget for one turn.
Pure logic — no LLM calls, no tokenizer import. Callers inject a
``count_fn`` so the window composes with tiktoken, Anthropic's
``token_count`` API, or any other counter without coupling.

Contract:
    - The current turn is pinned: the last ``user`` message and
      everything after it are never dropped. A window that loses the
      question leaves the model answering something nobody asked.
    - Oversized ``tool`` results are shortened before anything is
      dropped: tool results before the current turn first, then the
      current turn's own, oldest first. A shortened result keeps its
      head and says which call produced it, so the model can call it
      again for the rest.
    - Only then are whole messages before the current turn dropped,
      oldest first.
    - Preserves tool-use pairing: a ``tool`` message is never kept
      without the preceding ``assistant`` message that carries the
      matching ``tool_calls``.
    - Does not mutate the input list or its messages; a shortened
      message is a copy.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import dataclass


#: Characters of a shortened tool result's original content that stay in front of the model.
SHORTENED_HEAD_CHARS = 1500


@dataclass(frozen=True)
class WindowResult:
    """What ``fit_messages`` decided to keep vs drop for one turn."""

    kept: list[dict]
    dropped: list[dict]
    tokens_used: int
    tokens_dropped: int
    shortened: int = 0

    @property
    def dropped_count(self) -> int:
        return len(self.dropped)


def _call_of(msgs: list[dict], tool_msg: dict) -> str:
    """``name(arguments)`` of the assistant call a tool result answers, or the result's own name."""
    call_id = tool_msg.get("tool_call_id")
    for m in msgs:
        for call in m.get("tool_calls") or []:
            if call.get("id") != call_id:
                continue
            fn = call.get("function") or {}
            name = fn.get("name") or call.get("name") or ""
            args = fn.get("arguments", call.get("input", ""))
            if not isinstance(args, str):
                args = json.dumps(args, default=str)
            return f"{name}({args})"
    return f"{tool_msg.get('name') or 'the tool'}(...)"


def shorten_tool_message(msg: dict, call: str, head_chars: int = SHORTENED_HEAD_CHARS) -> dict:
    """A copy of a tool result reduced to its head and a note naming the call that produced it."""
    content = msg.get("content") or ""
    if not isinstance(content, str) or len(content) <= head_chars:
        return msg
    note = (
        f"[tool result shortened to fit the context window: the first {head_chars} of "
        f"{len(content)} characters are shown. It came from {call}; call it again with a "
        "narrower request (a shorter window, fewer channels, a bucketed series) to read the rest.]"
    )
    return {**msg, "content": f"{note}\n{content[:head_chars]}"}


def fit_messages(
    messages: Iterable[dict],
    max_tokens: int,
    system_tokens: int,
    count_fn: Callable[[dict], int],
) -> WindowResult:
    """Fit ``messages`` into the budget without losing the current turn.

    Args:
        messages: Oldest-first conversation messages. Each is a dict
            with at least ``role`` and ``content`` fields; may carry
            ``tool_calls`` or ``tool_call_id``.
        max_tokens: Total budget for the conversation window, *not*
            including the system prompt or the response the model is
            about to generate. Caller subtracts response reserve.
        system_tokens: Tokens consumed by the system prompt. Subtracted
            from ``max_tokens`` to get the messages budget.
        count_fn: Maps one message to its token cost. Typically wraps
            tiktoken or the provider's ``count_tokens`` API.

    Returns:
        ``WindowResult`` with kept and dropped lists (both oldest-
        first order preserved) and token bookkeeping. ``kept`` may be
        over budget when the pinned current turn alone is: dropping it
        would be worse than sending it.
    """
    msgs = list(messages)
    if not msgs:
        return WindowResult(kept=[], dropped=[], tokens_used=0, tokens_dropped=0)

    budget = max_tokens - system_tokens
    sizes = [count_fn(m) for m in msgs]
    original = list(sizes)
    kept = list(msgs)
    shortened = 0

    users = [i for i, m in enumerate(msgs) if m.get("role") == "user"]
    pinned = users[-1] if users else len(msgs) - 1

    start = 0  # first kept message

    def over() -> bool:
        return sum(sizes[start:]) > budget

    def shorten(indices: list[int]) -> None:
        nonlocal shortened
        for i in indices:
            if not over():
                return
            if kept[i].get("role") != "tool":
                continue
            short = shorten_tool_message(kept[i], _call_of(msgs, kept[i]))
            if short is kept[i]:
                continue
            kept[i] = short
            sizes[i] = count_fn(short)
            shortened += 1

    # 1. Stale tool results (before the current turn), oldest first.
    shorten(list(range(pinned)))
    # 2. Whole messages before the current turn, oldest first; never leave an orphan tool result.
    while over() and start < pinned:
        start += 1
        while start < pinned and kept[start].get("role") == "tool":
            start += 1
    # 3. The current turn's own tool results, oldest first.
    shorten(list(range(pinned, len(msgs))))

    return WindowResult(
        kept=kept[start:],
        dropped=msgs[:start],
        tokens_used=sum(sizes[start:]),
        tokens_dropped=sum(original[:start]),
        shortened=shortened,
    )
