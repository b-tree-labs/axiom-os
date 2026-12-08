# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What the server already showed for a turn, the model's text does not contradict or redo.

Seen on a local node: a correct table of hourly means led the answer, and below it the model's
reply was labelled "not a measurement: no data tool was called" and asked for a table name,
after calling the table verb four more times. A turn led by a served chart or table:

- hands the model its facts and offers it no data reads (the same data is already shown);
- is a measurement: the label for an answer no read backed is not put on it.

A question naming a chart of a registered table group, or a filed table by its name or label,
is matched on the same fast path: the block comes first and reads the table as the reader.
And a table cell reads at its column's precision: a value under a thousandth of the column's
range is not written in e-notation. Temp-dir fixtures only; the model is a stand-in.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from axiom.extensions.builtins.charts import answer_table as at
from axiom.extensions.builtins.charts import table_groups as tg
from axiom.extensions.builtins.charts.tests.test_a_question_a_prebuilt_chart_answers import (
    node as node,  # noqa: PLC0414 - the fixture
)
from axiom.extensions.builtins.chat.tests.test_a_prebuilt_chart_leads_the_answer import QUESTION
from axiom.extensions.builtins.chat.tests.test_a_prebuilt_chart_leads_the_answer import (
    chat as chat,  # noqa: PLC0414 - the fixture
)
from axiom.extensions.builtins.chat.tools import ActionCategory, ToolDef


def _tool(name: str) -> ToolDef:
    return ToolDef(name=name, description=name, category=ActionCategory.READ,
                   parameters={"type": "object", "properties": {}})


def _offered(agent, monkeypatch, text="It rose to 100 percent by 08:00."):
    from axiom.infra.gateway import CompletionResponse

    offered: list = []

    def answer(messages, system, tools, *a, **k):
        offered.append([t["function"]["name"] for t in tools or []])
        return CompletionResponse(text=text, provider="t", success=True)

    monkeypatch.setattr(agent, "_non_streaming_turn", answer)
    monkeypatch.setattr(agent, "_streaming_turn", lambda messages, system, tools, *a, **k: answer(messages, system, tools))
    monkeypatch.setattr("axiom.extensions.builtins.chat.agent.get_all_tools",
                        lambda: {n: _tool(n) for n in ("data__series", "data__table", "notes__list")})
    return offered


# --- the model does not redo or contradict a served answer ----------------------------------


#: A question that asks more than to be shown the chart: the model still answers it.
MORE = f"{QUESTION} and why"


def test_a_turn_a_served_chart_leads_offers_the_model_no_data_reads(chat, monkeypatch) -> None:
    agent, frames = chat
    offered = _offered(agent, monkeypatch)
    agent.turn(MORE, stream=False)
    assert "chart_suggestions" in frames[0]
    assert offered and "data__series" not in offered[0] and "data__table" not in offered[0], offered
    assert "notes__list" in offered[0]


def test_without_a_served_chart_the_data_reads_are_offered(chat, monkeypatch) -> None:
    agent, _frames = chat
    offered = _offered(agent, monkeypatch)
    agent.turn("What do the notes say about the loop?", stream=False)
    assert offered and "data__series" in offered[0], offered


def test_a_served_chart_is_the_measurement_so_the_answer_is_not_labelled_otherwise(chat, monkeypatch) -> None:
    from axiom.extensions.builtins.chat.bound_tools import NOT_A_MEASUREMENT

    agent, _frames = chat
    _offered(agent, monkeypatch)
    bound = SimpleNamespace(is_data=True, site="site-a", rule=lambda: "", measured=lambda *a: False)
    monkeypatch.setattr(agent, "_begin_data_turn", lambda q, tools, *a, **k: (bound, tools))
    said = agent.turn(MORE, stream=False)
    assert NOT_A_MEASUREMENT not in said, said


# --- a question that only asks to be shown is answered by what was shown ---------------------


def test_a_show_only_question_a_served_chart_answers_asks_no_model(chat, monkeypatch) -> None:
    agent, frames = chat
    offered = _offered(agent, monkeypatch, text="The provided tools do not have any data sources.")
    said = agent.turn(QUESTION, stream=True)
    assert offered == [], "the model was asked"
    assert "chart_suggestions" in frames[0]
    assert said.strip() and "provided tools" not in said
    assert said.startswith("Level"), said
    assert "".join(f.get("chunk", "") for f in frames).strip() == said.strip()


@pytest.mark.parametrize("reply", [
    "It seems the provided tools do not have any data sources for power. Could you specify which tool?",
    "I don't have access to that data.",
    "I'll create a hypothetical function call:\n```json\n{\"name\": \"get_states\", \"arguments\": {}}\n```",
])
def test_a_reply_that_denies_the_served_data_is_set_aside(chat, monkeypatch, reply) -> None:
    from axiom.extensions.builtins.chat.agent import MODEL_SET_ASIDE

    agent, frames = chat
    offered = _offered(agent, monkeypatch, text=reply)
    said = agent.turn(MORE, stream=True)
    assert offered, "a question asking more still goes to the model"
    assert reply.splitlines()[0] not in said, said
    assert said.startswith("Level") and MODEL_SET_ASIDE in said, said
    assert reply.splitlines()[0] not in "".join(f.get("chunk", "") for f in frames)


def test_a_reply_that_uses_the_served_data_stands(chat, monkeypatch) -> None:
    agent, _frames = chat
    _offered(agent, monkeypatch, text="It rose through the morning because the pump started.")
    said = agent.turn(MORE, stream=True)
    assert "because the pump started" in said


# --- a registered table group's chart, or a filed table by name ------------------------------

GROUP = {
    "config": {
        "table_group": {"id": "runs-site-a", "name": "Runs · Site A", "site": "site-a", "kind": "site"},
        "tables": {"runs": "pump_runs"},
        "charts": [
            {"id": "runs-table", "kind": "table", "table": "runs", "title": "Pump runs since the morning start",
             "columns": ["date", "flow_lps", "head_m"]},
            {"id": "flow-vs-head", "kind": "scatter", "table": "runs", "title": "Flow against head",
             "x": "head_m", "y": "flow_lps"},
        ],
    },
    "tables": {"runs": {"name": "pump_runs", "ref": "library:abc", "version": 2,
                        "columns": [{"name": "date"}, {"name": "flow_lps", "unit": "L/s"},
                                    {"name": "head_m", "unit": "m"}]}},
    "registered_by": "@registrar", "registered_at": "2026-12-04T00:00:00Z",
}


@pytest.fixture
def table_group(node):
    state, _ = node
    d = state.joinpath(*tg.CONFIG_DIR)
    d.mkdir(parents=True, exist_ok=True)
    (d / "runs-site-a.json").write_text(json.dumps(GROUP))
    return state


def test_a_table_groups_chart_is_matched_by_its_title(table_group) -> None:
    groups = tg.provider(table_group)
    got = at.match_group_chart("Show the pump runs since the morning start as a table", groups)
    assert got is not None and got["graph"]["id"] == "runs-table"
    assert at.match_group_chart("Plot flow against head", groups)["graph"]["id"] == "flow-vs-head"
    assert at.match_group_chart("What is the weather tomorrow?", groups) is None


def test_a_filed_table_is_matched_by_its_name_or_its_label() -> None:
    catalog = [{"name": "pump_runs", "title": "Pump runs", "ref": "library:abc",
                "columns": [{"name": c} for c in ("date", "flow_lps", "flow_lps_sigma", "head_m")]},
               {"name": "staff_rota", "title": "Rota", "ref": "library:def", "columns": [{"name": "who"}]}]
    assert at.match_filed_table("Show the pump_runs table", catalog)["ref"] == "library:abc"
    assert at.match_filed_table("table of the pump runs please", catalog)["ref"] == "library:abc"
    assert at.match_filed_table("Show the level on 10 September", catalog) is None


def test_a_table_groups_chart_leads_the_answer_read_as_the_reader(chat, table_group, monkeypatch) -> None:
    agent, frames = chat
    offered = _offered(agent, monkeypatch, text="Three runs.")
    read: list = []

    def reader(params, principal, context=None):
        read.append((params, principal))
        return {"data": {"columns": [{"name": "date"}, {"name": "flow_lps", "unit": "L/s"}],
                         "rows": [{"date": "2026-09-10", "flow_lps": 1.5}], "table": {"name": "pump_runs"}}}

    monkeypatch.setattr(tg, "read_table", reader)
    said = agent.turn("Show the pump runs since the morning start as a table", stream=False)
    assert "chart_suggestions" in frames[0], [list(f) for f in frames]
    block = frames[0]["chart_suggestions"]
    first = block["suggestions"][0]
    assert first["kind"] == "table"
    assert block["datasets"][first["data"]]["verb"]["params"]["dataset"] == "library:abc"
    assert block["prebuilt"]["chart"] == "runs-table"
    assert read and read[0][1] == "@pat", read
    assert offered == [] and said.startswith("Pump runs since the morning start"), said


# --- a table cell reads at its column's precision --------------------------------------------


def test_a_tiny_value_in_a_large_column_is_not_written_in_e_notation() -> None:
    from axiom.extensions.builtins.scidisplay import unified_spec as us
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

    table = {"columns": [{"name": "t", "type": "str"}, {"name": "p", "label": "Power", "unit": "kW", "type": "float"}],
             "rows": [{"t": "00:00", "p": 1.33333e-07}, {"t": "09:00", "p": 916.045}, {"t": "13:00", "p": 207.5},
                      {"t": "14:00", "p": 0.0}]}
    svg = render_spec({"schema_version": us.SCHEMA_VERSION, "kind": "table", "title": "P", "data": {"table": table}}).svg
    assert "e-07" not in svg and "1.33333" not in svg, svg
    assert "916.0" in svg and "207.5" in svg


def test_a_wide_table_keeps_every_cell_whole_and_grows_to_fit() -> None:
    from axiom.extensions.builtins.scidisplay import unified_spec as us
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

    names = ["day", "time_local", "power_w", "delta_rho_cents", "delta_a_minus_b_c", "delta_c_minus_b_c", "first"]
    cols = [{"name": n, "label": n.replace("_", " ").title(), "type": "str"} for n in names]
    row = {"day": "2026-09-30", "time_local": "09:41:07", "power_w": "898,400.5", "delta_rho_cents": "-315.2 ± 16.1",
           "delta_a_minus_b_c": "112.4 ± 0.8", "delta_c_minus_b_c": "108.9 ± 0.8", "first": "yes"}
    out = render_spec({"schema_version": us.SCHEMA_VERSION, "kind": "table", "title": "Wide",
                       "data": {"table": {"columns": cols, "rows": [row] * 3}}}, width=480)
    assert "…" not in out.svg
    for v in row.values():
        assert v.replace("-", "−") in out.svg or v in out.svg, v


def test_a_narrow_table_is_drawn_at_its_own_width_not_the_default_canvas() -> None:
    import re

    from axiom.extensions.builtins.scidisplay import unified_spec as us
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

    table = {"columns": [{"name": "t", "label": "Hour", "type": "str"},
                         {"name": "p", "label": "Power", "unit": "kW", "type": "float"}],
             "rows": [{"t": f"{h:02d}:00", "p": float(h)} for h in range(24)]}
    svg = render_spec({"schema_version": us.SCHEMA_VERSION, "kind": "table", "title": "Power, 30 September 2026",
                       "data": {"table": table}}).svg
    width = float(re.search(r'<svg[^>]*\swidth="([\d.]+)"', svg).group(1))
    assert 250 <= width < 500, width
    assert "Power, 30 September 2026" in svg and "…" not in svg


# --- the facts a chart is described by read as its axis reads ----------------------------------


def test_the_facts_sentence_says_a_value_with_its_prefix_and_its_unit_as_read() -> None:
    from axiom.extensions.builtins.charts import prebuilt_match as pm

    power = pm._say({"name": "Power", "unit": "W", "max": 922300.4, "max_at": "11:25", "min": 0.0, "min_at": "01:28"})  # noqa: SLF001
    assert "e+" not in power and "922 kW" in power, power
    hot = pm._say({"name": "Fuel temperature 1", "unit": "degC", "max": 365.12, "max_at": "08:33",  # noqa: SLF001
                   "min": 14.73, "min_at": "08:13"})
    assert "365°C" in hot and "14.7°C" in hot and "degC" not in hot, hot
    tiny = pm._say({"name": "Power", "unit": "W", "max": 922300.0, "max_at": "11:25", "min": 0.0002,  # noqa: SLF001
                    "min_at": "20:00"})
    assert "e-" not in tiny, tiny
