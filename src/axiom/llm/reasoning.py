# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Separate inline chain-of-thought from the answer a model actually gave.

Reasoning models report thinking two ways. A separate ``reasoning_content``
field is the tidy one and the gateway already understands it. The other is
inline: the block arrives at the head of ``content``, wrapped in ``<think>``.

Left in place it is not merely noise. It becomes the assistant's answer text,
is stored as a conversation message, and is replayed as history — so the model
spends the next round reading its own unfinished thinking as though someone had
said it. Observed on a real node: the model reasoned its way to the right tool,
that reasoning was captured as the reply, no tool call was made, and the
assistant went on to tell the user the tool did not exist.
"""

from __future__ import annotations

import os
import re

#: Non-greedy so several blocks are each matched, DOTALL because the block
#: spans lines. Only a block that opens at a tag boundary counts, which keeps
#: prose that merely mentions the tag intact.
_BLOCK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
#: An unclosed block only counts at the head of the response, which is where
#: a reasoning model opens one. Anchoring it keeps prose that mentions the
#: tag mid-sentence from being swallowed as thinking.
_UNCLOSED = re.compile(r"\A\s*<think>.*\Z", re.DOTALL | re.IGNORECASE)


def split_inline_reasoning(text: str | None) -> tuple[str, str]:
    """Return ``(answer, reasoning)`` for a response that may carry ``<think>``.

    An unclosed block means the response was cut off mid-thought: there is no
    answer, and saying so is better than promoting the fragment to one.
    """
    if not text:
        return "", ""

    reasoning_parts = [m.group(0) for m in _BLOCK.finditer(text)]
    answer = _BLOCK.sub("", text)

    unclosed = _UNCLOSED.search(answer)
    if unclosed:
        reasoning_parts.append(unclosed.group(0))
        answer = answer[: unclosed.start()]

    reasoning = "\n".join(
        re.sub(r"</?think>", "", part, flags=re.IGNORECASE).strip()
        for part in reasoning_parts
    ).strip()
    return answer.strip(), reasoning


class InlineReasoningStream:
    """Split inline ``<think>`` out of a stream of content deltas.

    A per-chunk regex cannot do this: a tag arrives split across chunk
    boundaries (``"<thi"`` then ``"nk>"``), so the separator has to carry state
    and hold back any tail that could still turn into one.

    ``feed`` returns ``(text, thinking)`` for that chunk — either may be empty.
    ``flush`` releases whatever the lookahead was holding, which matters
    because a response ending in ``<`` is an answer, not a truncated tag.
    """

    _OPEN = "<think>"
    _CLOSE = "</think>"
    #: Longest prefix of either tag that could still be completed.
    _HOLD = max(len(_OPEN), len(_CLOSE)) - 1

    def __init__(self) -> None:
        self._buf = ""
        self._in_think = False

    def feed(self, chunk: str) -> tuple[str, str]:
        self._buf += chunk or ""
        return self._drain(final=False)

    def flush(self) -> tuple[str, str]:
        """Release the held tail. Anything still unclosed was reasoning."""
        return self._drain(final=True)

    def _drain(self, *, final: bool) -> tuple[str, str]:
        text_out: list[str] = []
        think_out: list[str] = []

        while self._buf:
            tag = self._CLOSE if self._in_think else self._OPEN
            index = self._buf.find(tag)
            if index >= 0:
                head, self._buf = self._buf[:index], self._buf[index + len(tag):]
                (think_out if self._in_think else text_out).append(head)
                self._in_think = not self._in_think
                continue

            if final:
                (think_out if self._in_think else text_out).append(self._buf)
                self._buf = ""
                break

            # Emit everything that cannot be part of a tag yet, and hold the
            # rest. Without the hold, "<thi" would be emitted as answer text
            # and the tag would never be recognised.
            safe = max(0, len(self._buf) - self._HOLD)
            if safe:
                (think_out if self._in_think else text_out).append(self._buf[:safe])
                self._buf = self._buf[safe:]
            break

        return "".join(text_out), "".join(think_out)


__all__ = ["InlineReasoningStream", "drop_reasoning_disclaimer", "split_inline_reasoning"]


#: Reasoning efforts a caller may ask for: OpenAI's names, the route plan's own (``max``), and ``off``. Each maps to
#: one of the plan's five levels (``axiom.llm.effort.to_level``); the shaper maps that level to the model's control.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max", "off")

#: Returns a turn's reasoning to clients as ``reasoning_content``, for the whole deployment.
SHOW_REASONING_ENV = "AXIOM_SHOW_REASONING"
_TRUTHY = {"1", "true", "yes", "on"}

#: The answer a client gets when the model stopped while reasoning, so its reasoning is not repeated as the answer.
NO_ANSWER_NOTE = "No answer: the model stopped while still reasoning. Its reasoning is attached separately."


def reasoning_shown() -> bool:
    """Whether this deployment returns a turn's reasoning to its clients. Off unless enabled.

    Reasoning can quote retrieved passages and the model's wrong turns, so showing it is decided for the
    deployment, as ``raw`` is, never per request. Anything unrecognised is off.
    """
    return (os.environ.get(SHOW_REASONING_ENV) or "").strip().lower() in _TRUTHY


def reasoning_effort_of(value: object) -> tuple[str, str | None]:
    """A request's ``reasoning_effort``, normalised ("" when absent), or the reason it is refused."""
    if value in (None, ""):
        return "", None
    if not isinstance(value, str) or value.strip().lower() not in REASONING_EFFORTS:
        return "", f"reasoning_effort must be one of: {', '.join(REASONING_EFFORTS)}"
    return value.strip().lower(), None


_APOS = "['’]"
#: An opening sentence that declines to share the model's own reasoning. Narrow on purpose: an
#: apology, a refusal verb, and an object that is the model's OWN reasoning (``my``, ``private``,
#: ``internal`` ...), so a refusal about anything else is never touched.
_DISCLAIMER = re.compile(
    rf"\A\s*(?:(?:I{_APOS}m|I am)\s+)?sorry,?\s+(?:but\s+)?I\s+"
    rf"(?:can{_APOS}t|cannot|can not|am unable to|am not able to|won{_APOS}t)\s+"
    r"(?:provide|share|reveal|disclose|show|give)\s+(?P<what>[^.\n]*)\.\s*",
    re.IGNORECASE,
)
_OWN = re.compile(r"\b(?:my|private|internal|hidden|step[- ]by[- ]step)\b|chain[- ]of[- ]thought",
                  re.IGNORECASE)
_REASONING = re.compile(r"\breasoning\b|chain[- ]of[- ]thought|thought process|\brationale\b",
                        re.IGNORECASE)


def drop_reasoning_disclaimer(text: str) -> str:
    """``text`` without an opening sentence that declines to share the model's reasoning.

    Some models open an answer, after a round of tool calls, by saying they cannot share their
    private reasoning or why they chose a tool, and then answer. Nobody asked for it, and it reads
    as a refusal of the question. Dropped only when an answer follows; anything else is returned
    as it was.
    """
    if not isinstance(text, str) or not text:
        return text
    m = _DISCLAIMER.match(text)
    if m is None:
        return text
    what = m.group("what")
    rest = text[m.end():]
    if not (_OWN.search(what) and _REASONING.search(what)) or not rest.strip():
        return text
    return rest
