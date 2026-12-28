# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A turn whose channel lookup failed says so, and never answers with a channel it guessed.

Seen on a node (0.70.56) in a question sweep: ``data.channels`` timed out, the model went on
to read a channel it picked itself (the pool temperature for "fuel temperature", a near-zero
power for "power at noon on a full-power day"), and the answer quoted that reading as if it
were the one asked for. A lookup that fails leaves nobody knowing which channel answers the
question, so the turn fails closed: it says the lookup failed, in plain words, and serves no
channel's values as the answer.

- FL-1  the lookup fails, the model reads a channel anyway: the answer says the lookup failed
        and quotes none of what that read returned; no value card is served
- FL-2  the lookup fails and the model answers from memory: the same plain sentence
- FL-3  the lookup fails once and succeeds on the retry: the answer stands (no false alarm)
- FL-4  a turn with no lookup at all is untouched

The model is a stand-in; the tool calls go through the real tool loop with a stand-in dispatcher.
"""

from __future__ import annotations

from typing import Any

import pytest

from axiom.extensions.builtins.charts import prebuilt_match as pm
from axiom.extensions.builtins.charts.tests.test_a_question_a_prebuilt_chart_answers import (
    node as node,  # noqa: PLC0414 - the fixture the chat fixture builds on
)
from axiom.extensions.builtins.chat.tests.test_a_prebuilt_chart_leads_the_answer import (
    chat as chat,  # noqa: PLC0414 - the fixture
)

QUESTION = "What was the fuel temperature at noon today?"
GUESSED = "31.7"


def _latest() -> dict[str, Any]:
    """What the guessed read returned: a real gold reading, of the wrong channel."""
    return {
        "ok": True,
        "value": {
            "data": {"site": "site-a", "readings": [
                {"channel": "pool_temp", "value": float(GUESSED), "unit": "C", "ts": "2026-12-04T12:00:00Z"}],
                "unfetched": 0},
            "provenance": {"source": "gold.signal_catalogue, gold.signals", "method": "latest", "site": "site-a"},
        },
    }


def _channels() -> dict[str, Any]:
    return {"ok": True, "value": {"data": {"channels": [{"channel": "fuel_temp_1", "label": "Fuel temperature"}]},
                                  "provenance": {"source": "gold.signal_catalogue"}}}


def _drive(agent, monkeypatch, calls: list[str], *, answer: str, lookup_results: list[Any]) -> str:
    """Run one turn: the model calls ``calls`` one per round, then answers ``answer``."""
    from axiom.extensions.builtins.chat import agent as agent_mod
    from axiom.extensions.builtins.chat.tools import ActionCategory, ToolDef
    from axiom.infra.gateway import CompletionResponse, ToolUseBlock

    monkeypatch.setattr(pm, "enabled", lambda: False)
    offered = {
        name: ToolDef(name=name, description=name, category=ActionCategory.READ,
                      parameters={"type": "object", "properties": {}})
        for name in ("data__channels", "data__latest")
    }
    monkeypatch.setattr(agent_mod, "get_all_tools", lambda: offered)
    lookups = iter(lookup_results)

    def dispatch(name: str, params: dict[str, Any]) -> dict[str, Any]:
        if name == "data__channels":
            outcome = next(lookups)
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        return _latest()

    monkeypatch.setattr(agent_mod, "execute_tool", dispatch)
    rounds = iter([
        CompletionResponse(text="", provider="t", success=True,
                           tool_use=[ToolUseBlock(tool_id=str(i), name=name, input={})])
        for i, name in enumerate(calls)
    ])
    monkeypatch.setattr(
        agent, "_non_streaming_turn",
        lambda *a, **k: next(rounds, CompletionResponse(text=answer, provider="t", success=True)),
    )
    return agent.turn(QUESTION, stream=False)


def _served(frames: list[dict]) -> list:
    return [v for f in frames for v in f.get("served_values", [])]


def test_fl1_a_failed_lookup_then_a_guessed_read_is_said_and_not_served(chat, monkeypatch) -> None:
    agent, frames = chat
    said = _drive(agent, monkeypatch, ["data__channels", "data__latest"],
                  answer=f"The fuel temperature at noon was {GUESSED} C.",
                  lookup_results=[TimeoutError("data.channels timed out")])
    assert GUESSED not in said, said
    assert "data__channels" in said and "failed" in said, said
    assert not _served(frames), _served(frames)


def test_fl2_a_failed_lookup_then_an_answer_from_memory_is_said(chat, monkeypatch) -> None:
    agent, _frames = chat
    said = _drive(agent, monkeypatch, ["data__channels"],
                  answer="Fuel temperature is usually about 300 C at full power.",
                  lookup_results=[TimeoutError("data.channels timed out")])
    assert "300" not in said, said
    assert "data__channels" in said and "failed" in said, said


def test_fl3_a_lookup_that_succeeds_on_retry_lets_the_answer_stand(chat, monkeypatch) -> None:
    agent, _frames = chat
    said = _drive(agent, monkeypatch, ["data__channels", "data__channels", "data__latest"],
                  answer=f"The reading at noon was {GUESSED} C.",
                  lookup_results=[TimeoutError("data.channels timed out"), _channels()])
    assert GUESSED in said, said


def test_fl4_a_turn_with_no_lookup_is_untouched(chat, monkeypatch) -> None:
    agent, _frames = chat
    said = _drive(agent, monkeypatch, ["data__latest"],
                  answer=f"The reading at noon was {GUESSED} C.", lookup_results=[])
    assert GUESSED in said, said


@pytest.mark.parametrize("name", ["data__roles", "data__catalog"])
def test_fl5_a_failed_role_or_catalogue_lookup_fails_closed_too(chat, monkeypatch, name) -> None:
    from axiom.extensions.builtins.chat import agent as agent_mod

    assert agent_mod.lookup_failed_closed([(name, "this call failed: timed out")], [])
    assert agent_mod.lookup_failed_closed([(name, "x")], [name]) is None
