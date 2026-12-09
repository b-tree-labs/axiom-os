# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A question about the data gets a picture or a reason, never an empty answer.

Three ways the web page answered nothing, seen on a local node with a small local model:

1. A question naming two prebuilt charts ("power and temperature on 10 September") matched
   neither, so no picture came, and the turn went to the model.
2. The question was held by the content classifier before the prebuilt chart was looked for,
   although drawing a prebuilt chart sends nothing to any model.
3. The model's data reads all failed, the last round was withheld its tools, and it answered
   with no text: the page showed the model footer and nothing else.

Temp-dir fixtures only; the model is a stand-in.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.charts import prebuilt_match as pm
from axiom.extensions.builtins.charts.tests.test_a_question_a_prebuilt_chart_answers import (
    ASKED,
    ask,
)
from axiom.extensions.builtins.charts.tests.test_a_question_a_prebuilt_chart_answers import (
    node as node,  # noqa: PLC0414 - the fixture
)
from axiom.extensions.builtins.chat.tests.test_a_prebuilt_chart_leads_the_answer import (
    chat as chat,  # noqa: PLC0414 - the fixture
)

# --- 1. two charts named in one question ----------------------------------------------------


def test_a_question_naming_two_charts_of_one_group_gets_both(node) -> None:
    state, _ = node
    groups = pm.index(state, principal="@pat")
    got = pm.matches("Plot the level and the temperatures on 10 September", groups, now=ASKED)
    assert [m.chart for m in got] == ["level", "temperatures"], got
    assert all(m.outcome == "chart" and m.day == "2026-09-10" for m in got)


def test_one_chart_is_still_one_and_a_question_matching_nothing_is_still_nothing(node) -> None:
    state, _ = node
    groups = pm.index(state, principal="@pat")
    assert [m.chart for m in pm.matches("Show the level on 10 September", groups, now=ASKED)] == ["level"]
    assert pm.matches("Explain how the level is measured and the temperatures recorded", groups, now=ASKED) == ()
    # "and" inside one chart's own words is not two charts.
    assert ask(state, "Show the level on 10 September") is not None


def test_two_charts_are_both_drawn_first_in_the_answer(chat, monkeypatch) -> None:
    from axiom.infra.gateway import CompletionResponse

    agent, frames = chat
    monkeypatch.setattr(agent, "_non_streaming_turn",
                        lambda *a, **k: CompletionResponse(text="Both are shown.", provider="t", success=True))
    agent.turn("Plot the level and the temperatures on 10 September", stream=False)
    drawn = [f["chart_suggestions"]["prebuilt"]["chart"] for f in frames if "chart_suggestions" in f]
    assert drawn[:2] == ["level", "temperatures"], [list(f) for f in frames]
    assert "chart_suggestions" in frames[0]


# --- 2. a held question still gets its prebuilt chart ---------------------------------------


def test_a_held_question_still_leads_with_its_prebuilt_chart(chat, monkeypatch) -> None:
    from axiom.extensions.builtins.chat.agent import HOLD_LINE

    agent, frames = chat
    held = SimpleNamespace(hold=True, classifier="ollama", tier=SimpleNamespace(value="export_controlled"),
                           reason="SLM: export-controlled content detected", matched_terms=[], basis="")
    monkeypatch.setattr(agent._router, "classify", lambda *a, **k: held)
    said = agent.turn("Show the level on 10 September", stream=True)
    assert "chart_suggestions" in frames[0], [list(f) for f in frames]
    assert frames[0]["chart_suggestions"]["prebuilt"]["chart"] == "level"
    assert HOLD_LINE in said


# --- 3. no text from the model is said as what happened -------------------------------------


def test_reads_that_all_failed_and_no_text_end_in_a_reason_not_silence(chat, monkeypatch) -> None:
    from axiom.infra.gateway import CompletionResponse, ToolUseBlock

    agent, frames = chat
    monkeypatch.setattr(pm, "enabled", lambda: False)
    rounds = iter([
        CompletionResponse(text="", provider="t", success=True,
                           tool_use=[ToolUseBlock(tool_id="1", name="data__series", input={})]),
    ])
    monkeypatch.setattr(agent, "_non_streaming_turn",
                        lambda *a, **k: next(rounds, CompletionResponse(text="", provider="t", success=True)))
    said = agent.turn("What did the loop do on 10 September?", stream=False)
    assert said.strip(), "an empty answer is not an answer"
    assert "data__series" in said, said
    shown = " ".join(str(f.get("chunk", "")) + str(f.get("message", "")) for f in frames)
    assert said.strip()[:40] in shown or any(said.strip()[:40] in str(f) for f in frames), frames


@pytest.mark.parametrize("text", ["", "   "])
def test_an_empty_answer_with_no_reads_says_nothing_came_back(chat, monkeypatch, text) -> None:
    from axiom.infra.gateway import CompletionResponse

    agent, _frames = chat
    monkeypatch.setattr(pm, "enabled", lambda: False)
    monkeypatch.setattr(agent, "_non_streaming_turn",
                        lambda *a, **k: CompletionResponse(text=text, provider="t", success=True))
    assert agent.turn("What did the loop do on 10 September?", stream=False).strip()
