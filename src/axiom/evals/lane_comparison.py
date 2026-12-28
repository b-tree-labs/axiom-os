# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Does a brief lose answers? The gate a site runs before it turns ``routing.lanes`` on
(spec-routing-strategies C22 rule 8).

Each case is one conversation ending in a question. It is answered twice by the same stronger
model: once with the full history (what happens when a conversation is moved to that model) and once
from the rule-built brief (what the expert lane sends). The two answers are a pair. The rows are
content-free: hashes, sizes, token counts and whether the answers agree; no question and no answer
is stored.

``ask(arm, messages)`` is the caller's: it sends ``messages`` to the model under test and returns
``{"text": ..., "input_tokens": ...}`` (any other usage counts it returns are kept). ``same(a, b)``
decides agreement; the default compares the answers with whitespace and case folded, which only
proves identity. A site that grades (a rubric, a verify gate, a judge) passes its own.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from axiom.llm import lanes

ARMS = ("full_history", "brief")

#: The fields of every row.
ROW_FIELDS = (
    "record",
    "pair_id",
    "case",
    "arm",
    "question_sha256",
    "history_turns",
    "request_messages",
    "request_tokens",
    "input_tokens",
    "cached_input_tokens",
    "output_chars",
    "answer_sha256",
    "same_answer",
    "brief",
)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _folded(text: str) -> str:
    return " ".join(str(text or "").lower().split())


def compare(
    cases: Sequence[Mapping[str, Any]],
    ask: Callable[[str, list[dict[str, Any]]], Mapping[str, Any]],
    *,
    same: Callable[[str, str], bool] | None = None,
    max_turns: int = lanes.BRIEF_MAX_TURNS,
    max_tokens: int = lanes.BRIEF_MAX_TOKENS,
) -> list[dict[str, Any]]:
    """Answer each case both ways and return the paired rows, full history first."""
    agree = same or (lambda a, b: _folded(a) == _folded(b))
    rows: list[dict[str, Any]] = []
    for index, case in enumerate(cases):
        messages = [dict(m) for m in case["messages"]]
        brief = lanes.build_brief(
            messages,
            summary=str(case.get("summary") or ""),
            goal=str(case.get("goal") or ""),
            max_turns=max_turns,
            max_tokens=max_tokens,
        )
        turns = lanes.split_turns(messages)
        question = _sha(lanes.text_of(turns[-1][0].get("content")))
        name = str(case.get("id") or index)
        pair = _sha(f"{name}\x00{question}\x00{brief.record['history_sha256']}")[:16]
        requests = {"full_history": messages, "brief": [brief.message]}
        answers = {arm: dict(ask(arm, requests[arm])) for arm in ARMS}
        verdict = bool(
            agree(
                str(answers["full_history"].get("text") or ""),
                str(answers["brief"].get("text") or ""),
            )
        )
        for arm in ARMS:
            text = str(answers[arm].get("text") or "")
            rows.append(
                {
                    "record": "lane_comparison",
                    "pair_id": pair,
                    "case": name,
                    "arm": arm,
                    "question_sha256": question,
                    "history_turns": len(turns) - 1,
                    "request_messages": len(requests[arm]),
                    "request_tokens": lanes.tokens_of(requests[arm]),
                    "input_tokens": answers[arm].get("input_tokens"),
                    "cached_input_tokens": answers[arm].get("cached_input_tokens"),
                    "output_chars": len(text),
                    "answer_sha256": _sha(text),
                    "same_answer": verdict,
                    "brief": brief.record if arm == "brief" else None,
                }
            )
    return rows


def summarize(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The pairs, how many agree, and the request tokens each arm sent."""
    briefs = [r for r in rows if r.get("arm") == "brief"]
    fulls = [r for r in rows if r.get("arm") == "full_history"]
    return {
        "pairs": len(briefs),
        "same_answer": sum(1 for r in briefs if r.get("same_answer")),
        "request_tokens": {
            "full_history": sum(int(r.get("request_tokens") or 0) for r in fulls),
            "brief": sum(int(r.get("request_tokens") or 0) for r in briefs),
        },
    }


__all__ = ["ARMS", "ROW_FIELDS", "compare", "summarize"]
