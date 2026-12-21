# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A question asking for a table of a prebuilt chart's readings gets that table first.

"Hourly averages of the level on 10 September as a table" names a prebuilt chart and asks for
it as rows. A small model asked to build the table itself called the table verb nine times
with arguments it does not take and answered nothing. The chart's own data is read once (as
for the chart), bucketed in the group's time zone, and sent as the table chart kind (one kind,
``table``): a header naming each column with its unit, one row per bucket, before the model is
asked. Without a bucket the table is one row per series: lowest, mean and highest. Temp-dir
fixtures only; the model is a stand-in.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.charts import answer_table as at
from axiom.extensions.builtins.charts import prebuilt_match as pm
from axiom.extensions.builtins.charts.tests.test_a_question_a_prebuilt_chart_answers import (
    node as node,  # noqa: PLC0414 - the fixture
)
from axiom.extensions.builtins.chat.tests.test_a_prebuilt_chart_leads_the_answer import (
    chat as chat,  # noqa: PLC0414 - the fixture
)

HOURLY = "Hourly averages of the level on 10 September as a table"


@pytest.mark.parametrize("question", [
    HOURLY, "Table of the level on 10 September", "Tabulate the level for 10 September",
    "Give me the level on 10 September in a table",
])
def test_these_ask_for_a_table(question) -> None:
    assert at.asks_for_table(question)


@pytest.mark.parametrize("question", [
    "Show the level on 10 September", "What is in Table 3 of the manual?", "Plot the level hourly",
])
def test_these_do_not(question) -> None:
    assert not at.asks_for_table(question)


def test_the_bucket_a_question_names() -> None:
    assert at.bucket_minutes("Hourly averages of the level") == 60
    assert at.bucket_minutes("the level every hour") == 60
    assert at.bucket_minutes("10-minute averages of the level") == 10
    assert at.bucket_minutes("15 minute means") == 15
    assert at.bucket_minutes("a table of the level") is None


DATA = {"series": [
    {"name": "Level", "unit": "W", "x": [f"2026-09-10T{h:02d}:{m:02d}:00-05:00" for h in range(3) for m in (0, 30)],
     "y": [1000.0, 3000.0, 20000.0, 40000.0, None, 5000.0]},
    {"name": "Flow", "unit": "L/s", "x": [f"2026-09-10T{h:02d}:{m:02d}:00-05:00" for h in range(3) for m in (0, 30)],
     "y": [1.0, 2.0, 3.0, 4.0, 5.0, 6.0]},
]}


def test_hourly_rows_carry_the_mean_of_each_series_in_a_unit_its_values_read_in() -> None:
    table = at.rows_of(DATA, minutes=60)
    heads = {c["name"]: c for c in table["columns"]}
    assert table["columns"][0]["label"] == "Hour"
    level = next(c for c in table["columns"] if c.get("label") == "Level")
    assert level["unit"] == "kW" and level["type"] == "float"
    assert [r["t"] for r in table["rows"]] == ["00:00", "01:00", "02:00"]
    assert [round(r[level["name"]], 3) for r in table["rows"]] == [2.0, 30.0, 5.0]
    assert len(heads) == 3


def test_without_a_bucket_one_row_per_series_lowest_mean_highest() -> None:
    table = at.rows_of(DATA, minutes=None)
    assert [r["series"] for r in table["rows"]] == ["Level", "Flow"]
    assert [c["label"] for c in table["columns"]][:4] == ["Series", "Lowest", "Mean", "Highest"]
    assert table["rows"][0]["highest"] == 40000.0 and table["rows"][0]["at"] == "01:30"


def test_the_table_comes_first_as_the_table_kind_and_the_model_is_handed_its_rows(chat, monkeypatch) -> None:
    from axiom.infra.gateway import CompletionResponse

    agent, frames = chat
    told: list = []

    def answer(messages, system, *a, **k):
        told.append(system + " ".join(str(m.get("content")) for m in messages))
        return CompletionResponse(text="The level rose through the morning.", provider="t", success=True)

    monkeypatch.setattr(agent, "_non_streaming_turn", answer)
    # Asking more than the table ("why") goes to the model, which is handed the rows.
    agent.turn(f"{HOURLY} and why", stream=False)
    assert "chart_suggestions" in frames[0], [list(f) for f in frames]
    block = frames[0]["chart_suggestions"]
    first = block["suggestions"][0]
    assert first["kind"] == "table" and first["spec"]["kind"] == "table"
    table = block["datasets"][first["data"]]["table"]
    assert table["columns"][0]["label"] == "Hour" and table["rows"]
    assert block["prebuilt"]["chart"] == "level" and block["prebuilt"]["as"] == "table"
    assert told and "already shown" in told[0] and "Hour" in told[0]


def test_a_table_question_that_names_no_chart_is_left_to_the_model(chat, monkeypatch) -> None:
    from axiom.infra.gateway import CompletionResponse

    agent, frames = chat
    monkeypatch.setattr(agent, "_non_streaming_turn",
                        lambda *a, **k: CompletionResponse(text="No such table.", provider="t", success=True))
    agent.turn("Table of the staff rota for next week", stream=False)
    assert not any("chart_suggestions" in f for f in frames)


def test_the_table_kind_draws_the_rows(node) -> None:
    from axiom.extensions.builtins.scidisplay import unified_spec as us
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

    svg = render_spec({"schema_version": us.SCHEMA_VERSION, "kind": "table", "title": "Level",
                       "data": {"table": at.rows_of(DATA, minutes=60)}}).svg
    assert "Level (kW)" in svg and "Hour" in svg


def test_matching_ignores_the_table_words(node) -> None:
    state, _ = node
    groups = pm.index(state, principal="@pat")
    m = at.match_for_table(HOURLY, groups)
    assert m is not None and m.chart == "level"
