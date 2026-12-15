# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The chat agent's prebuilt-chart path reads the window from the conversation and says what it drew.

PM-1: a clock range said with no day takes its day from the person's earlier turns, which the agent
now hands the matcher; with none, the fast path does not answer and the model does. PM-3: when the
fast path answers, the reply names the group, the chart and the stretch drawn, even when the model's
own sentence does not, so a wrong match is visible to the person.
"""

from __future__ import annotations

from axiom.extensions.builtins.chat.tests.test_a_prebuilt_chart_leads_the_answer import (
    _answers,
)
from axiom.extensions.builtins.chat.tests.test_a_prebuilt_chart_leads_the_answer import (
    chat as chat,  # noqa: PLC0414 - the fixture
)
from axiom.extensions.builtins.chat.tests.test_a_prebuilt_chart_leads_the_answer import (
    node as node,  # noqa: PLC0414 - the fixture
)


def _blocks(frames):
    return [f["chart_suggestions"] for f in frames if "chart_suggestions" in f]


def test_pm1_a_clock_range_takes_the_day_of_an_earlier_turn(chat, monkeypatch) -> None:
    agent, frames = chat
    _answers(agent, monkeypatch)
    agent.turn("Show the level on 9 September", stream=False)
    frames.clear()
    agent.turn("Show the level from 9:49-9:51 and why", stream=False)
    (block,) = _blocks(frames)
    assert (block["prebuilt"]["day"], block["prebuilt"]["window"]) == ("2026-09-09", "09:49/09:51")


def test_pm1_a_clock_range_with_no_day_anywhere_is_left_to_the_model(chat, monkeypatch) -> None:
    agent, frames = chat
    _answers(agent, monkeypatch, text="Which day do you mean?")
    said = agent.turn("Show the level from 9:49-9:51", stream=False)
    assert not _blocks(frames)
    assert said == "Which day do you mean?"


def test_pm3_the_reply_names_the_group_the_chart_and_the_stretch(chat, monkeypatch) -> None:
    agent, frames = chat
    # The model's sentence uses the chart's numbers and names neither the group nor the day.
    _answers(agent, monkeypatch, text="It rose to 100 percent by 08:00.")
    said = agent.turn("Show the level between 8 and 10 in the morning on 10 September and why", stream=False)
    assert "100 percent" in said
    assert "Drawn from Loop day · Site A: Level, for 10 September 2026, 08:00 to 10:00." in said
    # Said once, also when the facts sentence is the whole reply.
    frames.clear()
    plain = agent.turn("Show the level on 10 September", stream=False)
    assert plain.count("Loop day · Site A") == 1 and "10 September 2026" in plain
