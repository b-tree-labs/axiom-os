# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A question a prebuilt chart answers gets that chart first, before the model is asked.

Until now an answer's chart came at the end of the turn, from the data reads the model made
(``charts.answer``): slow, and impossible when the model is slow or absent. A prebuilt chart with
another day is matched from the question alone (``charts.prebuilt_match``), so its block is the
first frame of the answer, the model is handed the chart's facts, and when no model answers the
reply is the chart and one sentence built from those facts. A chart built for the question
(the slow path) says what it is doing in a small fixed vocabulary.
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from axiom.extensions.builtins.charts import prebuilt_match as pm
from axiom.extensions.builtins.charts.tests.test_a_question_a_prebuilt_chart_answers import ASKED
from axiom.extensions.builtins.charts.tests.test_a_question_a_prebuilt_chart_answers import (
    node as node,  # noqa: PLC0414 - the fixture
)

QUESTION = "Show the level on 10 September"


@pytest.fixture
def chat(node, monkeypatch):
    """An agent on a browser stream, on a node with one prebuilt group; the model is a stand-in."""
    from axiom.extensions.builtins.chat.agent import ChatAgent
    from axiom.extensions.builtins.chat.providers.sse_render import SseRenderProvider
    from axiom.infra.bus import EventBus
    from axiom.infra.gateway import Gateway
    from axiom.infra.orchestrator.session import Session

    state, _ = node
    monkeypatch.setattr(pm, "enabled", lambda: True)
    monkeypatch.setattr(pm, "state_dir", lambda: state)
    monkeypatch.setattr(pm, "_now", lambda: ASKED)
    agent = ChatAgent(gateway=MagicMock(spec=Gateway), bus=EventBus(), session=Session(principal_id="@pat"))
    frames: list[dict] = []
    agent.set_render_provider(SseRenderProvider(frames.append))
    monkeypatch.setattr("axiom.extensions.builtins.chat.agent.get_all_tools", lambda: {})
    return agent, frames


def _answers(agent, monkeypatch, text="It rose to 100 percent by 08:00.", success=True):
    from axiom.infra.gateway import CompletionResponse

    asked: list = []

    def answer(messages, system, tools, *a, **k):
        asked.append((system, tools, list(messages)))
        return CompletionResponse(text=text, provider="t", success=success)

    monkeypatch.setattr(agent, "_non_streaming_turn", answer)
    return asked


def test_the_chart_is_the_first_frame_and_the_model_is_handed_its_facts(chat, monkeypatch) -> None:
    agent, frames = chat
    asked = _answers(agent, monkeypatch)
    # A question asking more than to be shown goes to the model (one only asking to be shown does not).
    said = agent.turn(f"{QUESTION} and why", stream=False)
    assert "chart_suggestions" in frames[0], [list(f) for f in frames]
    block = frames[0]["chart_suggestions"]
    assert block["prebuilt"]["chart"] == "level" and block["prebuilt"]["day"] == "2026-09-10"
    system, _tools, messages = asked[0]
    told = system + " ".join(str(m.get("content")) for m in messages)
    assert "100% at 08:00" in told and "already shown" in told
    assert "100 percent" in said


def test_an_answer_carries_one_chart_unless_the_turn_read_other_data(chat, monkeypatch) -> None:
    agent, frames = chat
    _answers(agent, monkeypatch)
    points = [{"t": f"2026-09-10T{h:02d}:00:00Z", "value": 20.0 + h} for h in range(24)]

    def read(channel):
        return {"ok": True, "value": {"data": {"series": [{"key": {"channel": channel}, "points": points}]}}}

    real = agent._emit_chart_suggestions

    def reads_the_same_then_emits(question, *, scope):
        agent._collect_chart_read("data__series", {"filter": "channel = 'LEVEL'"}, read("LEVEL"), scope=scope)
        real(question, scope=scope)

    monkeypatch.setattr(agent, "_emit_chart_suggestions", reads_the_same_then_emits)
    agent.turn(QUESTION, stream=False)
    assert sum("chart_suggestions" in f for f in frames) == 1

    frames.clear()

    def reads_other_then_emits(question, *, scope):
        agent._collect_chart_read("data__series", {"filter": "channel = 'FLOW'"}, read("FLOW"), scope=scope)
        real(question, scope=scope)

    monkeypatch.setattr(agent, "_emit_chart_suggestions", reads_other_then_emits)
    agent.turn(QUESTION, stream=False)
    assert sum("chart_suggestions" in f for f in frames) == 2
    assert "prebuilt" in frames[0]["chart_suggestions"]


@pytest.mark.parametrize("failure", ["unsuccessful", "raises", "empty"])
def test_with_no_model_the_answer_is_the_chart_and_one_sentence_of_its_facts(chat, monkeypatch, failure) -> None:
    agent, frames = chat
    if failure == "raises":
        def down(*a, **k):
            raise ConnectionError("no model is reachable")

        monkeypatch.setattr(agent, "_non_streaming_turn", down)
    else:
        _answers(agent, monkeypatch, text="" if failure == "empty" else "Error: the provider refused", success=failure == "empty")
    said = agent.turn(QUESTION, stream=False)
    assert "chart_suggestions" in frames[0]
    assert "100% at 08:00" in said and "Error" not in said and "\n" not in said.strip()
    assert any("100% at 08:00" in str(f.get("chunk", "")) for f in frames), "the page shows the sentence"


def test_a_day_with_no_readings_is_said_with_the_nearest_days_and_no_chart(chat, monkeypatch) -> None:
    agent, frames = chat
    _answers(agent, monkeypatch, text="", success=False)
    said = agent.turn("Show the level for 1 August 2026", stream=False)
    assert not any("chart_suggestions" in f for f in frames)
    assert "no readings" in said and "9 September" in said and "10 September" in said


def test_a_question_no_prebuilt_chart_answers_takes_the_usual_path(chat, monkeypatch) -> None:
    agent, frames = chat
    _answers(agent, monkeypatch, text="A level is how full it is.")
    assert agent.turn("What is a level?", stream=False) == "A level is how full it is."
    assert not any("chart_suggestions" in f or "progress" in f for f in frames)


def test_the_switch_off_leaves_the_turn_as_it_was(chat, monkeypatch) -> None:
    agent, frames = chat
    monkeypatch.setattr(pm, "enabled", lambda: False)
    _answers(agent, monkeypatch)
    agent.turn(QUESTION, stream=False)
    assert not any("chart_suggestions" in f or "progress" in f for f in frames)


def test_a_chart_built_for_the_question_says_looking_reading_drawing_in_order(chat, monkeypatch) -> None:
    """No prebuilt chart draws one quantity against another: the turn reads the data and builds it."""
    agent, frames = chat
    _answers(agent, monkeypatch, text="They rise together.")
    points = [{"t": f"2026-09-10T{h:02d}:00:00Z", "value": 20.0 + h} for h in range(24)]
    result = {"ok": True, "value": {"data": {"series": [{"key": {"channel": "T1"}, "points": points}]}}}
    real = agent._emit_chart_suggestions

    def reads_then_emits(question, *, scope):
        for _ in range(2):  # two reads are one "reading"
            agent._note_progress("reading", scope=scope, tool="data__series")
            agent._collect_chart_read("data__series", {"filter": "channel = 'T1'"}, result, scope=scope)
        real(question, scope=scope)

    monkeypatch.setattr(agent, "_emit_chart_suggestions", reads_then_emits)
    agent.turn("Plot temperatures against level on 10 September", stream=False)
    stages = [f["progress"]["stage"] for f in frames if "progress" in f]
    assert stages == ["looking", "reading", "drawing"]
    assert "progress" in frames[0] and frames[0]["progress"]["since_ms"] >= 0
    since = [f["progress"]["since_ms"] for f in frames if "progress" in f]
    assert since == sorted(since)
    order = [next(iter(f)) for f in frames if "progress" in f or "chart_suggestions" in f]
    assert order == ["progress", "progress", "progress", "chart_suggestions"]


def test_a_tool_that_is_not_a_data_read_says_nothing(chat) -> None:
    agent, frames = chat
    from axiom.extensions.builtins.chat.agent import _active_scope

    scope = _active_scope(agent, None)
    agent._note_progress("reading", scope=scope, tool="library__search")
    assert frames == []
