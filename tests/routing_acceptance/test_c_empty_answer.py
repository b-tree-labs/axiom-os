# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan, phase C: a reply with nothing in it is not an answer.

A local model asked for a final answer with no tools offered sometimes replies with a tool call
and no text (seen on a node, 2026-12-09: ten rounds of tool calls, the tenth with the tools
removed, still a tool call, so the turn ended on the canned "no answer" line). The gateway no
longer hands that back as a success.

- E-A1: no text and a tool call, with no tools offered: one retry that asks for a plain answer.
- E-A2: no text and no tool call: the same one retry.
- E-A3: a retry that is also empty is a failure, in words, and there is no third call.
- E-A4: a tool call when tools ARE offered is a normal reply and is not retried.
- E-A5: the caller's message list is not changed by the retry.
- E-A6: an answer with text is never retried.
"""

from __future__ import annotations

import pytest

from axiom.llm import gateway as gw
from axiom.llm.gateway import EMPTY_ANSWER, PLAIN_ANSWER_NUDGE
from tests.test_gateway import _gateway_with_providers, _make_provider

_MESSAGES = [{"role": "user", "content": "what was the peak power?"}]
_TOOLS = [
    {"type": "function", "function": {"name": "data__show", "parameters": {"type": "object"}}}
]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setenv("AXIOM_ACTOR", "@casey:site")


def _tool_call():
    return gw.ToolUseBlock(tool_id="call_1", name="data__show", input={"target": "power"})


def _gateway(monkeypatch, replies):
    g = _gateway_with_providers(
        [_make_provider(name="local", priority=1, routing_tier="any", use_for=["chat"])],
        monkeypatch,
    )
    calls: list[dict] = []

    def call(provider, messages, system, tools, max_tokens, **kw):
        calls.append({"messages": list(messages), "tools": tools})
        return replies[min(len(calls) - 1, len(replies) - 1)]

    g._call_provider_with_tools = call
    return g, calls


def _reply(text="", tool_use=None, **kw):
    return gw.CompletionResponse(
        text=text, tool_use=tool_use or [], provider="local", model="m", success=True, **kw
    )


def _ask(g, tools):
    return g.complete_with_tools(list(_MESSAGES), system="s", tools=tools, routing_tier="any")


def test_e_a1_a_tool_call_with_no_text_and_no_tools_offered_is_retried_once(monkeypatch):
    g, calls = _gateway(
        monkeypatch, [_reply(tool_use=[_tool_call()]), _reply(text="Peak power was 250 kW.")]
    )
    out = _ask(g, tools=None)
    assert out.success and out.text == "Peak power was 250 kW." and out.tool_use == []
    assert len(calls) == 2
    assert calls[1]["tools"] is None
    assert calls[1]["messages"][-1] == {"role": "user", "content": PLAIN_ANSWER_NUDGE}


def test_e_a2_no_text_and_no_tool_call_is_retried_once(monkeypatch):
    g, calls = _gateway(monkeypatch, [_reply(), _reply(text="Peak power was 250 kW.")])
    out = _ask(g, tools=_TOOLS)
    assert out.text == "Peak power was 250 kW." and len(calls) == 2


def test_e_a3_two_empty_replies_are_a_failure_in_words_with_no_third_call(monkeypatch):
    g, calls = _gateway(monkeypatch, [_reply(tool_use=[_tool_call()])])
    out = _ask(g, tools=None)
    assert not out.success and out.error == EMPTY_ANSWER
    assert "local" in out.text and "no text" in out.text
    assert len(calls) == 2
    assert g.last_failure and g.last_failure == out.text


def test_e_a4_a_tool_call_when_tools_are_offered_is_a_normal_reply(monkeypatch):
    g, calls = _gateway(monkeypatch, [_reply(tool_use=[_tool_call()])])
    out = _ask(g, tools=_TOOLS)
    assert out.success and len(out.tool_use) == 1 and len(calls) == 1


def test_e_a5_the_callers_message_list_is_not_changed(monkeypatch):
    g, _calls = _gateway(monkeypatch, [_reply(), _reply(text="ok")])
    messages = list(_MESSAGES)
    g.complete_with_tools(messages, system="s", tools=None, routing_tier="any")
    assert messages == _MESSAGES


def test_e_a6_an_answer_with_text_is_never_retried(monkeypatch):
    g, calls = _gateway(monkeypatch, [_reply(text="Peak power was 250 kW.")])
    assert _ask(g, tools=None).text == "Peak power was 250 kW." and len(calls) == 1


def test_e_a7_a_reasoning_only_reply_is_returned_as_it_always_was(monkeypatch):
    g, calls = _gateway(monkeypatch, [_reply(reasoning="thinking it through", reasoning_only=True)])
    out = _ask(g, tools=None)
    assert out.success and out.reasoning_only and len(calls) == 1
