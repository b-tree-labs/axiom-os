# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A question about a mean, a spread or a rate of change over a window reaches ``data__stats``.

Asked for a standard deviation over two minutes, chat worked one out itself from the two readings a
bucketed series returned, and asked for rolling one-minute statistics it had no tool at all. The
statistics now have one tool; this is WS-11: the tool is offered, its description carries the words
a person uses, the turn's rule sends those words to it, and its answer is a compact table with the
line that says what a reading is and any statistic that was withheld.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.chat import bound_tools
from axiom.extensions.builtins.chat import tools as chat_tools
from axiom.extensions.builtins.data_platform import read_target
from axiom.infra import serving_mode

ASKED = (
    "What is the mean of T1 between 14:00 and 14:02?",
    "Give me the average and the standard deviation of the four inlet channels over that window",
    "what is the variance of P1 from 2026-03-10T12:00 to 12:10",
    "What is the rate of change of T1 over the last ten minutes?",
    "statistics for T1 in rolling one-minute windows",
    "std dev of T1 yesterday",
)


class _Settings:
    def get(self, key, default=None):
        return default


@pytest.fixture
def node(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path))
    monkeypatch.delenv(serving_mode.SAMPLE_DATA_ENV, raising=False)
    monkeypatch.setattr("axiom.extensions.builtins.settings.store.SettingsStore", _Settings)
    monkeypatch.setattr(read_target, "holds_medallion", lambda: True)
    monkeypatch.setattr(chat_tools, "_node_database_reachable", lambda: True)
    bound_tools.reset_cache()
    yield
    bound_tools.reset_cache()


def test_ws_11_the_statistics_tool_is_offered_and_says_the_words_people_use(node):
    offered = chat_tools.get_all_tools()
    assert "data__stats" in offered
    described = offered["data__stats"].description.lower()
    for word in ("mean", "average", "standard deviation", "variance", "rate of change", "statistics",
                 "rolling"):
        assert word in described, word
    schema = offered["data__stats"].parameters["properties"]
    assert {"target", "start", "end", "window", "step", "rank", "min_readings"} <= set(schema)


@pytest.mark.parametrize("question", ASKED)
def test_ws_11_a_statistics_question_is_a_data_turn_sent_to_the_tool(node, question):
    offered = chat_tools.get_all_tools()
    turn = bound_tools.data_turn(question, offered)
    assert turn is not None and turn.is_data, question
    assert "data__stats" in turn.data_tools
    rule = turn.rule()
    assert "call data__stats" in rule
    for word in ("mean", "average", "standard deviation", "variance", "rate of change"):
        assert word in rule
    # The model is told not to work a statistic out from a series itself, and to say what was withheld.
    assert "never work one out yourself" in rule and "withheld" in rule


def test_ws_11_the_answer_is_a_table_with_the_line_that_says_what_a_reading_is():
    """The tool's answer carries the shared table and its plain lines, so the chat shows the person
    the same thing the model reads (``providers.base.table_view_text``)."""
    from axiom.extensions.builtins.chat.providers.base import table_view_text
    from axiom.extensions.builtins.data_platform import window_stats as ws

    t0 = 1_773_144_000.0
    readings = [ws.Reading(t=t0 + 60.0 * i, value=100.0 + i) for i in range(2)]
    member = {"channel": "M1", "feed": "loop.minute", "unit": "degC", "role": None}
    data = ws.compute([(member, readings, {"peak-row-per-minute": 2})], start=t0, end=t0 + 120.0)
    value = ws.present(data, site="example-loop", target="M1")
    shown = table_view_text(value)
    assert shown == value["text"]
    assert "M1" in shown and "101" not in shown.split("\n")[0]
    assert "one stored reading every 60 s" in shown and "peak-row-per-minute" in shown
    assert "one-minute mean" not in shown.lower()
    assert "withheld: too few readings (2, fewer than 5)" in shown
