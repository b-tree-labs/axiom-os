# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A reader changes a windowed chart's windows; the author's value is where it opens.

A template chart states its windows (how long, counted from where, read against what). Those
were the author's alone: to see ten-minute means beside half-hour ones somebody edited the
template. Each is now a setting of the chart, defined once (``charts.settings``), carried in
the chart's document as a declared control, and taken by the chart's data verb as a
parameter. The author's value is the default. A value the stretch cannot take is refused in
words that name what it takes. Temp-dir fixtures only.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.charts import role_groups as rg
from axiom.extensions.builtins.charts import settings as st
from axiom.extensions.builtins.scidisplay import unified_spec

from .test_a_role_group_draws_a_run_from_its_first_reading import _ask, study  # noqa: F401
from .test_role_groups import DAY


def _graph(study, chart):  # noqa: ANN001, F811
    cfg, state = study
    group = rg.build_group(cfg, day=DAY, state_dir=state)
    return next(g["spec"] for g in group["graphs"] if g["spec"]["id"].endswith(f"-{chart}"))


def _controls(study, chart):  # noqa: ANN001, F811
    return {c["id"]: c for c in _graph(study, chart).get("controls") or [] if c.get("setting")}


def test_every_setting_is_defined_once_with_what_a_page_and_chat_need() -> None:
    listed = st.defined()
    assert [d["id"] for d in listed] == ["window-length", "summary-window", "windows-from", "time-shown-as", "reference"]
    for d in listed:
        assert set(d) == {"id", "label", "type", "param", "section", "scope", "recipes", "search", "help"}
        assert d["scope"] and set(d["scope"]) <= set(st.SCOPES) and d["section"] in st.SECTIONS and d["search"]


def test_a_windowed_chart_carries_its_settings_and_opens_on_what_its_author_wrote(study) -> None:  # noqa: F811
    got = _controls(study, "from-the-start")
    assert set(got) == {"window-length", "windows-from", "time-shown-as"}
    assert got["window-length"]["value"] == 1800 == got["window-length"]["setting"]["default"]
    assert got["windows-from"]["value"] == "first_reading" and got["time-shown-as"]["value"] == "hours"
    assert {"value": 600, "label": "10 min"} in got["window-length"]["setting"]["steps"]
    assert unified_spec.validate(_graph(study, "from-the-start")) == []


def test_a_chart_read_against_a_channel_offers_the_groups_channels_as_its_reference(study) -> None:  # noqa: F811
    ref = _controls(study, "stacked")["reference"]
    assert ref["value"] == "loop:ROOM"
    assert {o["value"] for o in ref["options"]} == {"loop:T1", "loop:T2", "loop:ROOM"}
    assert "reference" not in _controls(study, "from-the-start")


def test_a_summary_has_its_own_window_and_a_reference(study) -> None:  # noqa: F811
    got = _controls(study, "table")
    assert set(got) == {"summary-window", "windows-from", "reference"}
    assert got["summary-window"]["bind"] == {"to": "param", "key": "window_s"}


def test_a_chart_whose_author_stated_no_windows_has_none_to_set() -> None:
    assert st.controls_for({"id": "plain", "roles": ["temperature"]}) == []


def test_ten_minute_windows_of_a_six_hour_run_are_thirty_six(study) -> None:  # noqa: F811
    got = _ask(study, "from-the-start", window_s=600)
    assert len(got["series"][0]["y"]) == 36
    assert any("10 min" in n and "30 min" in n for n in got["notes"])


def test_counted_from_the_clock_the_same_run_is_thirteen_half_hours(study) -> None:  # noqa: F811
    got = _ask(study, "from-the-start", windows_from="clock")
    assert len([v for v in got["series"][0]["y"] if v is not None]) == 13
    assert not any(n.startswith("Windows are counted from the day's first reading") for n in got["notes"])
    assert any(n.startswith("Windows are counted from the clock") for n in got["notes"])


def test_counted_from_the_clock_the_picture_is_still_the_runs_stretch(study) -> None:  # noqa: F811
    # The reader changed where windows count from, not what stretch they are looking at: the
    # axis runs from the clock window that holds the first reading to the last reading, and
    # does not open out to the whole day with eighteen idle hours either side.
    got = _ask(study, "from-the-start", windows_from="clock")
    assert got["x_range"][0].startswith(f"{DAY.isoformat()}T10:00:00")
    assert got["x_range"][1].startswith(f"{DAY.isoformat()}T16:0")


def test_what_the_chart_says_of_itself_follows_the_readers_window(study) -> None:  # noqa: F811
    # The author's subtitle described the author's window. Left alone it would say half-hour
    # means over a picture of ten-minute ones.
    assert "subtitle" not in _ask(study, "from-the-start")
    assert _ask(study, "from-the-start", window_s=600)["subtitle"] == "Means of 10 min (opens on 30 min)"
    assert _ask(study, "table", window_s=600)["subtitle"] == "Windows of 10 min (opens on 30 min)"
    assert "subtitle" not in _ask(study, "from-the-start", window_s=1800)


def test_a_chart_by_the_clock_can_be_counted_from_its_first_reading(study) -> None:  # noqa: F811
    got = _ask(study, "by-the-clock", windows_from="first_reading")
    assert len(got["series"][0]["y"]) == 12


def test_the_time_axis_reads_the_clock_when_asked(study) -> None:  # noqa: F811
    assert "elapsed_from" in _ask(study, "from-the-start")
    assert "elapsed_from" not in _ask(study, "from-the-start", time_as="clock")
    assert "elapsed_from" in _ask(study, "by-the-clock", time_as="hours")


def test_another_channel_is_the_reference_in_every_panel_that_has_one(study) -> None:  # noqa: F811
    was = _ask(study, "stacked")
    got = _ask(study, "stacked", reference="loop:T2")
    minus = [s for s in got["series"] if s["panel"] == "minus"]
    # T1 less T2 is a degree below, all day; T2 less itself is nothing.
    assert minus[0]["y"][0] == pytest.approx(-1.0, abs=1e-4) and minus[1]["y"][0] == pytest.approx(0.0, abs=1e-4)
    assert [s for s in was["series"] if s["panel"] == "minus"][0]["y"][0] > 1.0  # against the room, as written
    assert any("Second" in n for n in got["notes"])


def test_the_summarys_window_and_reference_are_the_readers(study) -> None:  # noqa: F811
    got = _ask(study, "table", window_s=600, reference="loop:T1")
    labels = [c["label"] for c in got["table"]["columns"]]
    assert "First 10 min" in labels and "Last 10 min" in labels and any(lab.startswith("Mean minus") and "T1" in lab for lab in labels)


def test_a_window_the_stretch_cannot_take_is_refused_and_the_authors_is_drawn(study) -> None:  # noqa: F811
    got = _ask(study, "from-the-start", window_s=5 * 3600)
    assert len(got["series"][0]["y"]) == 12
    said = next(n for n in got["notes"] if n.startswith("Window length not applied"))
    # The run's last reading is a minute short of six hours, so half of it is just under three.
    assert "fewer than two windows" in said and "15 s to 2 h 59 min." in said and "Drawn at 30 min" in said
    again = _ask(study, "from-the-start", window_s="soon")
    assert any(n.startswith("Window length not applied") and "10 min" in n for n in again["notes"])


def test_a_value_no_setting_takes_is_refused_by_name(study) -> None:  # noqa: F811
    got = _ask(study, "from-the-start", windows_from="noon", time_as="days")
    assert len(got["series"][0]["y"]) == 12 and "elapsed_from" in got
    assert any("Windows start from" in n and "first_reading" in n for n in got["notes"])
    assert any("Time shown as" in n and "hours" in n for n in got["notes"])
    other = _ask(study, "stacked", reference="loop:NOPE")
    assert any(n.startswith("Reference not applied") and "Room" in n for n in other["notes"])


def test_the_group_carries_the_list_every_setting_is_defined_in(study) -> None:  # noqa: F811
    cfg, state = study
    assert rg.build_group(cfg, day=DAY, state_dir=state)["settings"] == st.defined()


def test_a_length_of_time_is_read_as_a_person_writes_it() -> None:
    assert [st.seconds_of(x) for x in (600, "600", "10 min", "10-minute", "half an hour", "2 h", "90 s")] == [
        600, 600, 600, 600, 1800, 7200, 90]
    assert [st.seconds_of(x) for x in ("", "soon", 0, -5, True, "1.5 s")] == [None] * 6
    assert [st.said(x) for x in (90, 600, 3600, 5400, 150)] == ["90 s", "10 min", "1 h", "1 h 30 min", "2 min 30 s"]
