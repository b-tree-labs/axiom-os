# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A chat answer reads as plain words a person can follow.

Seen on a deployed node: a data answer read "Source: `data__show` hourly mean queries on measured
`<feed>` channels", promised to "query the `<role>` role for the explicit UTC date", ended with
"Marked: <role> suspect at 00:00 (the reading's quality verdict says not to trust it)", and was
stamped "(not a measurement: no data tool was called)" although it quoted a reading a data tool
had just returned. The owner's words: "not easily readable to a human ... variable names the user
may not need to know. They need the human readable label equivalents."

Held here:

1. the user-facing text names no tool or verb, no ``feed:channel`` ref, no role id and no feed id:
   it uses the site's human label and says where the numbers came from in plain words; the
   machine detail stays in the turn's provenance;
2. no inline code in an answer;
3. times are in the site's own zone, named once, never "UTC";
4. a flagged reading is said calmly, by label and local time, repeats merged, and the note says
   whether it was used in the numbers quoted; never "verdict", "marked" or "suspect";
5. the "not a measurement" stamp appears only when no data read ran;
6. the prompt asks for plain language and human labels, never internal names.
"""

from __future__ import annotations

import re

import pytest

from axiom.extensions.builtins.chat import bound_tools as bt
from axiom.extensions.builtins.chat import plain_words as pw
from axiom.extensions.builtins.chat import view_drive as vd

ZONE = "America/Chicago"  # 07:30 CST is 13:30Z in winter

LABELS = pw.Labels(
    {
        "inst:WallTemp1": "Wall temperature 1",
        "inst:WallTemp2": "Wall temperature 2",
        "inst:Flow": "Flow",
        "inst:Load": "Load",
        "WallTemp1": "Wall temperature 1",
        "WallTemp2": "Wall temperature 2",
        "wall_temp_1": "Wall temperature 1",
        "wall_temp_2": "Wall temperature 2",
        "load": "Load",
    },
    feeds={"inst": "the instrument panel"},
)

#: What no answer a person reads may contain.
INTERNAL = re.compile(
    r"data(?:__|\.)(?:show|series|latest|channels)|inst:|wall_temp_\d|WallTemp\d|`|\bUTC\b"
    r"|\bverdict\b|\bmarked\b|\bsuspect\b",
    re.IGNORECASE,
)


@pytest.fixture(autouse=True)
def _site(monkeypatch):
    monkeypatch.setenv("AXIOM_SITE_TZ", ZONE)
    monkeypatch.setattr(pw, "labels", lambda: LABELS)


def _ok(series: list[dict], **data) -> dict:
    return {"ok": True, "value": {"data": {"series": series, **data},
                                  "provenance": {"source": "gold.signals", "site": "north-loop"}}}


# ---- 1 and 3: the turn's own source line and facts -------------------------------------------


def test_a_peak_read_says_where_from_in_plain_words_on_the_sites_clock():
    calls = [{"tool": vd.SHOW_TOOL, "params": {"target": "WallTemp1", "feed": "inst", "fn": "max",
                                               "start": "2026-03-02T06:00:00Z",
                                               "end": "2026-03-03T06:00:00Z"}}]
    rows = [{"t": "2026-03-02T13:30:00Z", "value": 41.5, "unit": "degC"},
            {"t": "2026-03-02T14:00:00Z", "value": 40.0, "unit": "degC"}]
    results = [("t1", vd.SHOW_TOOL, _ok(rows, bucket="1 hour", fn="max", units=["degC"],
                                       window={"start": "2026-03-02T06:00:00Z",
                                               "end": "2026-03-03T06:00:00Z"}))]
    s = vd.summarize_named(calls, results, "north-loop")
    said = s.facts + s.footer
    assert not INTERNAL.search(said), said
    assert "Wall temperature 1" in said
    assert "07:30" in said  # 13:30Z on the site's clock
    assert said.count("CST") == 1, said
    assert "From the instrument panel's measured readings, hourly peaks" in s.footer
    # The machine detail is kept for whoever asks for it.
    assert s.provenance["verb"] == "data.show" and s.provenance["refs"] == ["inst:WallTemp1"]


def test_a_latest_read_says_where_from_in_plain_words():
    calls = [{"tool": vd.LATEST_TOOL, "params": {"channel": "WallTemp1"}}]
    results = [("t1", vd.LATEST_TOOL, {"ok": True, "value": {"data": {"readings": [
        {"feed": "inst", "channel": "WallTemp1", "unit": "degC", "ts": "2026-03-02T13:30:00Z",
         "value": 27.8}]}}})]
    s = vd.summarize_named(calls, results, "north-loop")
    said = s.facts + s.footer
    assert not INTERNAL.search(said), said
    assert "Wall temperature 1" in said and "07:30" in said and said.count("CST") == 1


def test_a_series_read_says_where_from_in_plain_words():
    call = vd.series_call([{"feed": "inst", "channel": "WallTemp1"}],
                          {"from": "2026-03-02T06:00:00Z", "to": "2026-03-03T06:00:00Z"})
    rows = [{"t": "2026-03-02T13:30:00Z", "value": 41.5}, {"t": "2026-03-02T14:30:00Z", "value": 39.0}]
    results = [("t1", vd.SERIES_TOOL, {"ok": True, "value": {"data": {"units": ["degC"], "series": [
        {"key": {"feed": "inst", "channel": "WallTemp1"}, "points": rows}]}}})]
    s = vd.summarize_named([call], results, "north-loop")
    said = s.facts + s.footer
    assert not INTERNAL.search(said), said
    assert "Wall temperature 1" in said and "07:30" in said and said.count("CST") == 1
    assert "times UTC" not in s.prompt and "WallTemp1" not in s.prompt


# ---- 1, 2 and 3: what the model wrote ---------------------------------------------------------


def test_the_models_own_words_lose_tool_names_ids_and_code_spans():
    written = (
        "**Wall temperature 1** peaked at **41.5 °C**.\n\n"
        "Try again shortly; I'll query the `wall_temp_1` role for the explicit UTC date 2026-11-09.\n\n"
        "Source: `data__show` hourly mean queries on measured `inst` channels."
    )
    plain = pw.plain_answer(written)
    assert not INTERNAL.search(plain), plain
    assert "**41.5 °C**" in plain  # bold stays for the key values
    assert "Wall temperature 1" in plain
    assert "Source:" not in plain  # the turn says where from itself, in plain words


def test_an_iso_time_in_the_answer_is_read_on_the_sites_clock():
    plain = pw.plain_answer("It peaked at 2026-03-02T13:30:00Z.")
    assert "07:30" in plain and "CST" in plain and "T13:30" not in plain


# ---- 4: a flagged reading, said calmly ---------------------------------------------------------


def _flagged_reads():
    def show(channel):
        return ("data__show", {"target": channel},
                _ok([{"t": "2026-03-02T13:00:00Z", "value": 900.0, "channel": channel, "quality": "good"},
                     {"t": "2026-03-02T13:30:00Z", "value": 1.0e6, "channel": channel,
                      "quality": "suspect"}]))

    return [show("load"), show("wall_temp_1"), show("wall_temp_2"), show("load")]


@pytest.mark.parametrize("left_out", [True, False])
def test_a_flagged_reading_is_said_in_plain_words(left_out):
    from axiom.extensions.builtins.chat.served_values import marked_spans_sentence

    line = marked_spans_sentence(_flagged_reads(), left_out=left_out)
    assert line
    assert not INTERNAL.search(line), line
    for jargon in ("verdict", "quality verdict", "marked", "suspect"):
        assert jargon not in line.lower(), line
    assert "load at 07:30" in line
    assert "wall temperatures 1 and 2 at 07:30" in line  # merged, by label
    assert line.count("load at 07:30") == 1  # a repeat is said once
    if left_out:
        assert "left them out" in line
    else:
        assert "included" in line and "caution" in line


def test_a_flagged_reading_names_the_zone_when_nothing_else_does():
    from axiom.extensions.builtins.chat.served_values import marked_spans_sentence

    assert "CST" in marked_spans_sentence(_flagged_reads(), left_out=False)
    assert "CST" not in marked_spans_sentence(_flagged_reads(), left_out=False, zone_named=True)


def test_a_flagged_point_is_left_out_of_the_peak_the_turn_quotes():
    calls = [{"tool": vd.SHOW_TOOL, "params": {"target": "WallTemp1", "feed": "inst", "fn": "max"}}]
    rows = [{"t": "2026-03-02T13:30:00Z", "value": 1.0e6, "unit": "degC", "quality": "suspect"},
            {"t": "2026-03-02T14:00:00Z", "value": 40.0, "unit": "degC"}]
    s = vd.summarize_named(calls, [("t1", vd.SHOW_TOOL, _ok(rows, bucket="1 hour"))], "north-loop")
    assert "40" in s.facts and "1000000" not in s.facts and "1 M" not in s.facts
    assert s.flagged == "left_out"


# ---- 5: the stamp, only when no data read ran -------------------------------------------------


def test_a_read_through_the_double_underscore_name_is_a_measurement(monkeypatch):
    """The real case: a node holding its own data offers ``data__show`` as an ordinary skill tool
    (the data namespace is on), so only the reads it lacked came in as node-data tools. The turn's
    data tools left ``data__show`` out, the model read with it, and the answer was stamped."""
    from axiom.extensions.builtins.chat.tools import (
        TOOL_SOURCE_NODE_DATA,
        TOOL_SOURCE_SKILL,
        ToolDef,
    )
    from axiom.infra.orchestrator.actions import ActionCategory

    def tool(name, source):
        return ToolDef(name=name, description=name, category=ActionCategory.READ,
                       parameters={"type": "object", "properties": {}}, source=source)

    all_tools = {"data__show": tool("data__show", TOOL_SOURCE_SKILL),
                 "data__latest": tool("data__latest", TOOL_SOURCE_NODE_DATA)}
    monkeypatch.setattr(bt, "served_read_tools", lambda *a, **k: {
        n: (tool(n, TOOL_SOURCE_NODE_DATA), n.replace("__", ".")) for n in ("data__show", "data__latest")})
    turn = bt._local_data_turn("What was the peak load on 2026-11-09?", all_tools)
    assert turn is not None and "data__show" in turn.data_tools
    assert turn.measured(["data__show"], []) is True


def test_any_served_data_read_counts_whatever_the_turn_offered():
    turn = bt.DataTurn(site="north-loop", data_tools=frozenset({"data__latest"}), is_data=True)
    assert turn.measured(["data__show"], []) is True
    assert turn.measured(["write_file"], []) is False
    assert turn.measured([], []) is False


# ---- 6: the prompt -----------------------------------------------------------------------------


def test_the_prompt_asks_for_plain_language_and_human_labels():
    from axiom.extensions.builtins.chat.grounding_prompt import GROUNDING_POLICY

    for rule in (GROUNDING_POLICY, bt.BOUND_RULE, bt.LOCAL_RULE):
        assert "plain language" in rule and "label" in rule, rule
        assert "never name" in rule.lower(), rule
    assert "Cite the tool" not in GROUNDING_POLICY


# ---- the whole turn ----------------------------------------------------------------------------


@pytest.fixture
def gateway():
    from unittest.mock import MagicMock

    from axiom.infra.gateway import CompletionResponse, Gateway

    gw = MagicMock(spec=Gateway)
    gw.available = True
    gw.active_provider = MagicMock()
    gw.active_provider.name = "test"
    gw.active_provider.model = "test-model"
    gw.complete_with_tools.return_value = CompletionResponse(text="ok", provider="test", success=True)
    return gw


def test_a_data_turn_answers_in_plain_words_end_to_end(gateway, tmp_path, monkeypatch):
    """A turn that read a channel by the tool's double-underscore name: the model's answer quotes
    the tool, the ref and the role in code spans; the person reads labels and plain words, no
    stamp, and the machine detail is kept in the turn's provenance."""
    from axiom.extensions.builtins.chat.tests import test_dual_drive as dd
    from axiom.infra.gateway import CompletionResponse

    dd._bound_latest(monkeypatch)
    gateway.complete_with_tools.return_value = CompletionResponse(
        text="`inst:WallTemp1` reads **27.8 °C**. Source: `data__latest` on the `wall_temp_1` role.",
        provider="node", success=True)
    text, scope, _ = dd._turn(gateway, tmp_path, "What is the latest WallTemp1 reading?", None)
    assert not INTERNAL.search(text), text
    assert "Wall temperature 1" in text and "**27.8 °C**" in text
    assert not text.startswith("(not a measurement"), text
    turn_data = scope.session.context["turn_data"]
    assert turn_data["measured"] is True
    assert turn_data["answer_provenance"]["verb"] == "data.latest"
    assert turn_data["answer_provenance"]["refs"] == ["inst:WallTemp1"]
