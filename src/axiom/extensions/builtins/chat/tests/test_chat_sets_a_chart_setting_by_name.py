# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Chat sets a chart's setting by the chart's name, from the same list the page reads.

A setting of a chart reaches the page as a declared control that says it is one
(``setting``). A clear request ("show Surface temperatures with 10-minute means") is planned
without a model: the chart is found by its name, the setting by its words, the value is
checked against what the control takes, and the page is sent a ``set_control``. The answer
is told what changed and what it was. A name two charts share, or a value the setting cannot
take, changes nothing and says why.
"""

from __future__ import annotations

from axiom.extensions.builtins.chat import view_drive as vd


def _setting(sid, label, value, **more):  # noqa: ANN001
    return {"id": sid, "label": label, "value": value, "setting": {"id": sid, "default": more.pop("default", value)}, **more}


def _windows(length=1800, start="first_reading", shown="hours"):  # noqa: ANN001
    return [
        _setting("window-length", "Window length", length, default=1800, type="slider", min=60, max=43200),
        _setting("windows-from", "Windows start from", start, type="segmented",
                 options=[{"value": "first_reading", "label": "First reading"}, {"value": "clock", "label": "Clock"}]),
        _setting("time-shown-as", "Time shown as", shown, type="segmented",
                 options=[{"value": "hours", "label": "Hours from start"}, {"value": "clock", "label": "Clock"}]),
    ]


REFERENCE = _setting("reference", "Reference", "loop:ROOM", type="dropdown", options=[
    {"value": "loop:ROOM", "label": "Room"}, {"value": "loop:T1", "label": "T1"}, {"value": "loop:T2", "label": "Second"}])


def _view(extra=()):  # noqa: ANN001
    graphs = [
        {"key": "k1/g1", "name": "Probes and the room", "site": "site-a", "series": ["role-a"], "controls": _windows(60)},
        {"key": "k1/g2", "name": "Surface temperatures against the room", "site": "site-a", "series": ["role-b"],
         "controls": [*_windows(), REFERENCE]},
        {"key": "k1/g3", "name": "First and last half hour", "site": "site-a", "series": ["role-c"], "controls": [
            _setting("summary-window", "Summary window", 1800, type="slider", min=60, max=43200), REFERENCE]},
        {"key": "k1/g4", "name": "Level", "site": "site-a", "series": ["role-d"]},
        *extra,
    ]
    return vd.parse_view_context({"schema": vd.SCHEMA, "app": "web", "route": "#/chart", "screen": "charts",
                                  "actions": list(vd.ACTIONS), "focus": "k1/g1",
                                  "groups": [{"id": "k1", "name": "Run study", "graphs": graphs}]})


def _plan(text, view=None):  # noqa: ANN001
    return vd.plan_ui_commands(text, view or _view())


def _sent(plan):  # noqa: ANN001
    return [(c["graph"], c["control"], c["value"]) for c in plan.commands if c["type"] == "set_control"]


def test_a_charts_settings_reach_chat_with_what_each_takes() -> None:
    g = vd.graph(_view(), "k1/g2")
    by = {c["id"]: c for c in g["controls"]}
    assert by["window-length"]["setting"] == "window-length" and by["window-length"]["default"] == 1800
    assert (by["window-length"]["min"], by["window-length"]["max"]) == (60, 43200)
    assert by["reference"]["options"] == ["loop:ROOM", "loop:T1", "loop:T2"]
    assert by["reference"]["option_labels"] == ["Room", "T1", "Second"]


def test_ten_minute_means_on_a_chart_named_in_words() -> None:
    plan = _plan("show Surface temperatures with 10-minute means")
    assert _sent(plan) == [("k1/g2", "window-length", 600)]
    assert "Surface temperatures against the room" in plan.note and "10 min" in plan.note and "30 min" in plan.note


def test_other_ways_people_ask_for_a_window() -> None:
    for text in ("use 10 minute windows on surface temperatures", "set the window length to 10 min on Surface temperatures",
                 "set window length on surface temperatures to 600", "draw surface temperatures as 10 min means",
                 "Surface temperatures against the room: 10-minute averages please"):
        assert _sent(_plan(text)) == [("k1/g2", "window-length", 600)], text
    assert _sent(_plan("use half an hour windows")) == [("k1/g1", "window-length", 1800)]  # the focused chart
    assert _sent(_plan("show First and last half hour with 10 minute windows")) == [("k1/g3", "summary-window", 600)]


def test_where_windows_count_from_and_what_the_time_axis_reads() -> None:
    assert _sent(_plan("count windows from the clock on Surface temperatures")) == [("k1/g2", "windows-from", "clock")]
    assert _sent(_plan("count windows from the first reading on probes")) == []  # already so: nothing to send
    assert "already" in _plan("count windows from the first reading on probes").note
    assert _sent(_plan("show clock time on Surface temperatures")) == [("k1/g2", "time-shown-as", "clock")]
    assert _sent(_plan("show hours from start on probes and the room")) == []


def test_another_channel_as_the_reference() -> None:
    plan = _plan("use Second as the reference on Surface temperatures")
    assert _sent(plan) == [("k1/g2", "reference", "loop:T2")]
    assert "Second" in plan.note and "Room" in plan.note
    assert _sent(_plan("use loop:T1 as the reference on first and last half hour")) == [("k1/g3", "reference", "loop:T1")]


def test_a_setting_by_its_own_label_and_back_to_what_the_author_wrote() -> None:
    assert _sent(_plan("set time shown as to clock on Surface temperatures")) == [("k1/g2", "time-shown-as", "clock")]
    assert _sent(_plan("reset window length on probes and the room")) == [("k1/g1", "window-length", 1800)]


def test_every_chart_of_the_group_that_has_the_setting() -> None:
    assert _sent(_plan("use 10 minute windows on every chart")) == [
        ("k1/g1", "window-length", 600), ("k1/g2", "window-length", 600), ("k1/g3", "summary-window", 600)]


def test_a_name_two_charts_share_changes_nothing_and_asks_which() -> None:
    plan = _plan("use 10 minute windows on the room")
    assert plan.commands == []
    assert "Probes and the room" in plan.note and "Surface temperatures against the room" in plan.note
    assert "nothing was changed" in plan.note.lower()


def test_a_value_the_setting_cannot_take_changes_nothing_and_says_what_it_takes() -> None:
    plan = _plan("use 20 hour windows on Surface temperatures")
    assert plan.commands == [] and "1 min to 12 h" in plan.note and "nothing was changed" in plan.note.lower()
    plan = _plan("use Pump as the reference on Surface temperatures")
    assert plan.commands == [] and "Room, T1, Second" in plan.note
    plan = _plan("use 10 minute windows on Level")
    assert plan.commands == [] and "Level" in plan.note and "no window" in plan.note.lower()


def test_a_request_that_is_not_about_a_setting_is_left_to_the_rest() -> None:
    for text in ("what was the peak yesterday?", "show that as a box plot", "add T2 to that chart", "show me the windows of the building"):
        plan = _plan(text)
        assert not _sent(plan) and "setting" not in plan.note.lower(), text


def test_the_page_is_refused_a_window_outside_what_the_control_takes() -> None:
    cmd, why = vd.validate_command({"type": "set_control", "graph": "k1/g2", "control": "window-length", "value": 5}, _view())
    assert cmd is None and "60" in why and "43200" in why
