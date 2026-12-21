# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A deterministic pre-read reads the window the question names, or does not run at all.

Seen in production on 2026-12-09: ``view_drive.named_calls`` knew only ISO dates. A person asked
for "the average power from 9:49-9:51" (the day said a turn earlier), for "dec 3, 9:39-9:41am",
and for "December 3 from 9am to 11am". Each time no window was found, the reads went out with no
start or end, which a gold read takes as today, and the summary answered the turn whole: four
answers in one session quoted today's values for a time the person had named.

The rule (rows PW-1 to PW-6): a date or time in the question resolves to a window on the site's
clock and every read uses it; a time the pre-read cannot pin down means no pre-read, and the
model answers with its tools. A default window is never substituted for a time somebody named.
"""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from axiom.extensions.builtins.chat import plain_words, view_drive

CATALOGUE = [
    {"feed": "example.loop-sample", "channel": "flow", "unit": "L/min"},
    {"feed": "example.loop-sample", "channel": "pressure", "unit": "kPa"},
]
TOOLS = {"data__series": object(), "data__show": object(), "data__latest": object()}
ZONE = ZoneInfo("America/Chicago")
#: 15:00 on 9 December 2026 on the site's clock (UTC-6).
NOW = datetime(2026, 12, 9, 21, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _site_clock(monkeypatch):
    monkeypatch.setattr(plain_words, "site_zone", lambda: ZONE)


def _local(y, mo, d, h=0, mi=0) -> str:
    return datetime(y, mo, d, h, mi, tzinfo=ZONE).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _windows(calls) -> set[tuple[str, str]]:
    """The window each call reads, ``(start, end)``; ``("", "")`` for a call that names none."""
    out = set()
    for c in calls:
        p = c["params"]
        if c["tool"] == view_drive.SERIES_TOOL:
            out.add((p["window"]["start"], p["window"]["end"]))
        else:
            out.add((p.get("start", ""), p.get("end", "")))
    return out


DEC3 = (_local(2026, 12, 3), _local(2026, 12, 4))


@pytest.mark.parametrize(("question", "window"), [
    ("What was the flow on December 3?", DEC3),
    ("what was the flow on dec 3", DEC3),
    ("What was the flow on Dec. 3rd?", DEC3),
    ("What was the flow on December 3, 2025?", (_local(2025, 12, 3), _local(2025, 12, 4))),
    # No year: the most recent such day that is not in the future.
    ("What was the flow on December 25?", (_local(2025, 12, 25), _local(2025, 12, 26))),
    ("flow on dec 3, 9:39-9:41am", (_local(2026, 12, 3, 9, 39), _local(2026, 12, 3, 9, 41))),
    ("What was the flow on December 3 from 9am to 11am?", (_local(2026, 12, 3, 9), _local(2026, 12, 3, 11))),
    ("flow on December 3 between 9:38 and 9:42", (_local(2026, 12, 3, 9, 38), _local(2026, 12, 3, 9, 42))),
    ("flow on December 3 from 14:00 to 15:30", (_local(2026, 12, 3, 14), _local(2026, 12, 3, 15, 30))),
    ("What was the flow yesterday?", (_local(2026, 12, 8), _local(2026, 12, 9))),
    ("What was the flow today?", (_local(2026, 12, 9), _local(2026, 12, 10))),
    ("flow yesterday from 1pm to 2pm", (_local(2026, 12, 8, 13), _local(2026, 12, 8, 14))),
])
def test_pw1_a_natural_date_or_time_resolves_to_a_window_on_the_sites_clock(question, window):
    calls = view_drive.named_calls(question, CATALOGUE, TOOLS, now=NOW)
    assert calls, question
    assert _windows(calls) == {window}


@pytest.mark.parametrize("question", [
    "What was the flow at 9:40?",  # a time, and no day anywhere
    "What was the flow from 9:49-9:51?",  # a range, and no day anywhere
    "What was the flow over that period?",
    "What was the flow at the same time?",
    "And what was the flow then?",
    "What was the flow on December 3 from 11pm to 1am?",  # a clock it cannot pin to one day
])
def test_pw2_a_time_it_cannot_resolve_means_no_preread(question):
    assert view_drive.named_calls(question, CATALOGUE, TOOLS, now=NOW) == []


def test_pw2_a_question_naming_no_time_still_reads_as_before():
    calls = view_drive.named_calls("What is the latest flow?", CATALOGUE, TOOLS, now=NOW)
    assert [c["tool"] for c in calls] == [view_drive.LATEST_TOOL]


def test_pw3_a_time_range_takes_its_day_from_the_most_recent_turn_that_names_one():
    earlier = ["Show me the pressure on December 1.", "Now the flow on December 3.", "Thanks."]
    calls = view_drive.named_calls("What was the average flow from 9:49-9:51?", CATALOGUE, TOOLS,
                                   now=NOW, earlier=earlier)
    assert _windows(calls) == {(_local(2026, 12, 3, 9, 49), _local(2026, 12, 3, 9, 51))}


def test_pw3_only_the_most_recent_day_counts_and_otherwise_no_preread():
    # The newest turn naming a day names a span of days: no one day to put the clock on.
    earlier = ["Flow on December 3.", "Now the week from December 1 to December 5."]
    assert view_drive.named_calls("What was the flow from 9:49-9:51?", CATALOGUE, TOOLS,
                                  now=NOW, earlier=earlier) == []


def test_pw3_the_agent_hands_the_earlier_turns_to_the_preread(monkeypatch):
    from unittest.mock import MagicMock

    from axiom.extensions.builtins.chat.agent import ChatAgent, _active_scope
    from axiom.infra.bus import EventBus
    from axiom.infra.gateway import Gateway
    from axiom.infra.orchestrator.session import Session

    agent = ChatAgent(gateway=MagicMock(spec=Gateway), bus=EventBus(), session=Session())
    monkeypatch.setattr(view_drive, "catalogue", lambda: CATALOGUE)
    seen = []

    def precall(planned, all_tools, messages, *, scope):
        seen.extend({"tool": b.name, "params": b.input} for b in planned.tool_use)
        return [(b.tool_id, b.name, {"ok": False}) for b in planned.tool_use]

    monkeypatch.setattr(agent, "_precall_reads", precall)
    messages = [
        {"role": "user", "content": "What was the pressure on dec 3?"},
        {"role": "assistant", "content": "It peaked at 300 kPa."},
        {"role": "user", "content": "what is the average flow from 9:49-9:51"},
    ]
    agent._read_named_series(messages[-1]["content"], TOOLS, messages,
                             scope=_active_scope(agent, None), site="example-loop")
    assert seen
    start, end = next(iter(_windows(seen)))
    assert start.startswith("2026-12-03T15:49") and end.startswith("2026-12-03T15:51")


def test_pw4_every_call_carries_the_window_and_none_reads_the_latest():
    calls = view_drive.named_calls("What are the current lowest and highest flow and pressure on "
                                   "December 3, 9:39-9:41am?", CATALOGUE, TOOLS, now=NOW)
    assert len(calls) == 4
    assert view_drive.LATEST_TOOL not in {c["tool"] for c in calls}
    assert _windows(calls) == {(_local(2026, 12, 3, 9, 39), _local(2026, 12, 3, 9, 41))}


def test_pw4_the_summary_and_the_footer_state_the_window_read():
    calls = view_drive.named_calls("What was the highest flow on December 3, 9:39-9:41am?",
                                   CATALOGUE, TOOLS, now=NOW)
    rows = [{"t": "2026-12-03T15:40:00Z", "value": 12.0, "unit": "L/min"}]
    results = [("t1", view_drive.SHOW_TOOL, {"ok": True, "value": {"data": {"series": rows}}})]
    s = view_drive.summarize_named(calls, results, "example-loop")
    assert s.provenance["window"] == {"from": _local(2026, 12, 3, 9, 39), "to": _local(2026, 12, 3, 9, 41)}
    assert "3 December 2026, 09:39 to 09:41" in s.footer


def test_pw4_a_series_summary_states_its_window_too():
    calls = view_drive.named_calls("Plot the flow on December 3 from 9am to 11am", CATALOGUE, TOOLS, now=NOW)
    assert [c["tool"] for c in calls] == [view_drive.SERIES_TOOL]
    points = [{"t": "2026-12-03T15:00:00Z", "value": 10.0}, {"t": "2026-12-03T16:00:00Z", "value": 11.0}]
    result = {"ok": True, "value": {"data": {"series": [
        {"key": {"feed": "example.loop-sample", "channel": "flow"}, "points": points}]}}}
    s = view_drive.summarize_named(calls, [("t1", view_drive.SERIES_TOOL, result)], "example-loop")
    assert s.provenance["window"] == {"from": _local(2026, 12, 3, 9), "to": _local(2026, 12, 3, 11)}
    assert "3 December 2026, 09:00 to 11:00" in s.footer


def test_pw5_question_one_takes_the_day_from_the_earlier_turn_never_today():
    calls = view_drive.named_calls(
        "what is the average flow from 9:49-9:51 and the average pressure over that period of time",
        CATALOGUE, TOOLS, now=NOW, earlier=["Let's look at December 3."])
    assert calls
    assert _windows(calls) == {(_local(2026, 12, 3, 9, 49), _local(2026, 12, 3, 9, 51))}


def test_pw5_question_two_with_two_windows_never_reads_a_default_one():
    # Two windows (the statistics over one, the plot over another): one pre-read cannot answer
    # both, so the model does, with its tools. What it must never do is read today.
    calls = view_drive.named_calls(
        "dec 3, 9:39-9:41am, can you tell me the average flow and the standard deviation of the "
        "flow, and show a plot of flow and pressure for the time period of 9:38-9:42",
        CATALOGUE, TOOLS, now=NOW)
    assert calls == []


def test_pw5_question_three_reads_the_morning_asked():
    calls = view_drive.named_calls(
        "from the raw data, show me the flow and pressure as a function of time for December 3 "
        "from 9am to 11am", CATALOGUE, TOOLS, now=NOW)
    assert calls
    assert _windows(calls) == {(_local(2026, 12, 3, 9), _local(2026, 12, 3, 11))}


VIEW = {"groups": [{"id": "g", "graphs": [{"key": "g/1", "site": "example-loop",
                                            "series": ["example.loop-sample:flow"]}]}], "focus": "g/1"}


def test_pw6_the_focused_chart_reads_the_window_the_question_names():
    calls = view_drive.focus_calls("What was the peak on this chart on December 3 from 9am to 11am?",
                                   VIEW, TOOLS, now=NOW)
    assert calls
    assert {(c.get("start"), c.get("end")) for c in calls} == {(_local(2026, 12, 3, 9), _local(2026, 12, 3, 11))}


def test_pw6_the_focused_chart_does_not_preread_a_time_it_cannot_resolve():
    assert view_drive.focus_calls("What was the peak on this chart at 9:40?", VIEW, TOOLS, now=NOW) == []


def test_pw6_a_focused_chart_question_naming_no_time_reads_as_before():
    calls = view_drive.focus_calls("What was the peak on this chart?", VIEW, TOOLS, now=NOW)
    assert calls and "start" not in calls[0]
