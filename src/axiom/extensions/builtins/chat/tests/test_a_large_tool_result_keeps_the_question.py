# Copyright (c) 2026 The University of Texas at Austin and B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A large tool result never pushes the system prompt or the question out of the request.

Production chat (study 2026-12-04, item 1): one round of ``data__show`` returned 44 KB per
call. The trimmer kept the newest tail that fit, found it began with a ``tool`` message, popped
it and sent nothing but an "[earlier context: 11 messages omitted]" ``system`` note; the gateway
saw a system message already present and left the real system prompt out. The model, holding
neither its instructions nor the question, refused, greeted, or invented a health report.
"""

from __future__ import annotations

import json

from axiom.extensions.builtins.chat.agent import ChatAgent, _bounded_result_json
from axiom.llm.gateway import _openai_messages

SYSTEM = "You are the site assistant. " + "Rules for answering. " * 1000  # ~23k chars, as in production
QUESTION = "Plot reactor power and fuel temperature for December 2"


def _show_result(channel: str) -> dict:
    """A ``data__show``-shaped result: 96 points, each carrying a full null uncertainty object."""
    unc = {
        "claimable": False,
        "kind": None,
        "value": None,
        "range": None,
        "premise": None,
        "fn": "max",
        "note": "the node's answer carried no uncertainty for this reading",
        "contributors": [],
    }
    points = [
        {"t": f"2026-12-02T{h:02d}:{m:02d}:00Z", "value": 370.0 + h, "uncertainty": dict(unc), "channel": channel}
        for h in range(24)
        for m in (0, 15, 30, 45)
    ]
    return {"ok": True, "value": {"data": {"site": "s", "channels": [channel], "series": points}}}


def _turn(results: list[str]) -> list[dict]:
    calls = [
        {"id": f"t{i}", "type": "function", "function": {"name": "data__show", "arguments": json.dumps({"ch": i})}}
        for i in range(len(results))
    ]
    msgs: list[dict] = [
        {"role": "user", "content": "earlier question"},
        {"role": "assistant", "content": "earlier answer"},
        {"role": "user", "content": QUESTION},
        {"role": "assistant", "content": "", "tool_calls": calls},
    ]
    msgs += [{"role": "tool", "tool_call_id": f"t{i}", "name": "data__show", "content": r} for i, r in enumerate(results)]
    return msgs


def _blob(n_bytes: int) -> str:
    """A tool result of ``n_bytes`` that tokenizes like real readings (numbers, not one repeated letter)."""
    values = [round(300 + ((i * 7919) % 1000) / 7.0, 3) for i in range(n_bytes // 8)]
    return json.dumps({"values": values})[:n_bytes]


def _sent(messages: list[dict]) -> list[dict]:
    trimmed = ChatAgent._trim_messages(None, messages, SYSTEM)
    return _openai_messages(SYSTEM, trimmed)


def test_a_44_kb_tool_result_still_sends_the_system_prompt_and_the_question():
    sent = _sent(_turn([_blob(44_000)] * 3))

    assert sent[0]["role"] == "system"
    assert sent[0]["content"].startswith(SYSTEM)
    assert sum(m["role"] == "system" for m in sent) == 1
    assert any(m["role"] == "user" and m["content"] == QUESTION for m in sent)
    # Every tool result kept still has the assistant call that asked for it.
    ids = {c["id"] for m in sent if m.get("tool_calls") for c in m["tool_calls"]}
    assert all(m["tool_call_id"] in ids for m in sent if m["role"] == "tool")


def test_a_shortened_result_says_how_to_read_the_rest():
    sent = _sent(_turn([_blob(200_000)]))
    tool = next(m for m in sent if m["role"] == "tool")
    assert "data__show" in tool["content"]
    assert "shortened" in tool["content"]


def test_a_series_with_one_shared_null_uncertainty_is_stated_once():
    text = _bounded_result_json(_show_result("fuel_temp_1"))
    assert len(text) < 12_000, len(text)
    out = json.loads(text)
    series = out["value"]["data"]["series"]
    assert len(series) == 96
    assert "uncertainty" not in series[0]
    shared = out["value"]["data"]["uncertainty_of_every_series_item"]
    assert shared["claimable"] is False


def test_points_with_different_uncertainty_keep_their_own():
    result = _show_result("fuel_temp_1")
    result["value"]["data"]["series"][0]["uncertainty"] = {"claimable": True, "value": 2.0}
    out = json.loads(_bounded_result_json(result))
    assert out["value"]["data"]["series"][0]["uncertainty"]["value"] == 2.0
    assert "uncertainty_of_every_series_item" not in out["value"]["data"]
