# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Every kind with a time x axis says the stretch of time it drew, beside its picture.

A page offers its date range on a chart that says ``readout.from`` and ``readout.to``, and tells a
drawn-but-empty stretch from a full one by the readings sent with them. A line always said both;
an area, a step and a sparkline over time now say the same, in the same shape.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.scidisplay import unified_spec as us
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

START = datetime(2026, 3, 4, 6, tzinfo=UTC)
XS = [(START + timedelta(minutes=10 * i)).isoformat() for i in range(12)]
YS = [float(i % 5) for i in range(12)]


def _doc(kind: str, **more) -> dict:  # noqa: ANN003
    return {"schema_version": us.SCHEMA_VERSION, "id": f"t-{kind}", "kind": kind, "title": "Level",
            "data": {"series": [{"name": "A", "unit": "V", "x": XS, "y": YS}]}, **more}


@pytest.mark.parametrize("kind", ["line", "area", "step", "sparkline"])
def test_a_kind_with_a_time_axis_says_the_stretch_it_drew_and_its_readings(kind: str) -> None:
    got = render_spec(_doc(kind), width=600).readout
    assert got["from"] == XS[0] and got["to"] == XS[-1]
    (series,) = got["series"]
    assert series["name"] == "A" and series["unit"] == "V"
    assert series["points"][0] == [int(START.timestamp() * 1000), 0.0] and len(series["points"]) == 12


@pytest.mark.parametrize("kind", ["line", "area", "step"])
def test_a_fixed_axis_range_is_the_stretch_however_late_the_readings_begin(kind: str) -> None:
    day = ["2026-03-04T00:00:00+00:00", "2026-03-05T00:00:00+00:00"]
    got = render_spec(_doc(kind, axes={"x": {"range": day}}), width=600).readout
    assert [got["from"], got["to"]] == day


@pytest.mark.parametrize("kind", ["area", "step"])
def test_a_source_s_whole_span_is_the_stretch_and_an_empty_one_is_still_time(kind: str) -> None:
    day = ["2026-03-04T00:00:00-06:00", "2026-03-05T00:00:00-06:00"]
    doc = {**_doc(kind), "data": {"verb": {"name": "v", "params": {}}}}

    def full(doc, data, state):  # noqa: ANN001, ANN202
        return {"series": [{"name": "A", "unit": "V", "x": XS, "y": YS}], "x_range": day}

    def nothing_yet(doc, data, state):  # noqa: ANN001, ANN202
        return {"series": [{"name": "A", "unit": "V", "x": [], "y": []}], "x_range": day}

    got = render_spec(doc, width=600, resolve=full).readout
    assert [got["from"], got["to"]] == day
    early = render_spec(doc, width=600, resolve=nothing_yet)
    # No reading yet: no stretch is claimed, and the axis is still the day's clock, not 0 to 1.
    assert early.readout["from"] == "" and early.readout["series"][0]["points"] == []
    assert ">12:00<" in early.svg


@pytest.mark.parametrize("kind", ["area", "step"])
def test_a_chosen_window_is_the_stretch_and_the_axis(kind: str) -> None:
    window = [XS[3], XS[8]]
    doc = _doc(kind, axes={"x": {"range": ["2026-03-04T00:00:00+00:00", "2026-03-05T00:00:00+00:00"]}},
               controls=[{"id": "when", "type": "range", "label": "When", "bind": {"to": "window"}}])
    drawn = render_spec(doc, state={"when": window}, width=600)
    assert [drawn.readout["from"], drawn.readout["to"]] == window
    assert len(drawn.readout["series"][0]["points"]) == 6
    whole = render_spec(doc, width=600)
    assert drawn.svg != whole.svg and ">00:00<" not in drawn.svg


@pytest.mark.parametrize("kind", ["bar", "kpi", "area"])
def test_a_chart_with_no_time_axis_says_no_stretch(kind: str) -> None:
    doc = _doc(kind)
    doc["data"] = {"series": [{"name": "A", "unit": "V", "x": ["a", "b", "c"], "y": [1.0, 2.0, 3.0]}]}
    assert render_spec(doc, width=600).readout is None


def test_a_window_is_a_view_of_the_chart_and_does_not_change_what_it_is_cited_as() -> None:
    doc = _doc("area", controls=[{"id": "when", "type": "range", "label": "When", "bind": {"to": "window"}}])
    assert render_spec(doc, state={"when": [XS[3], XS[8]]}, width=600).spec_id == render_spec(doc, width=600).spec_id


def test_a_source_may_answer_the_title_and_a_control_s_words_without_changing_the_citation() -> None:
    doc = {**_doc("area"), "data": {"verb": {"name": "v", "params": {}}},
           "controls": [{"id": "replay", "type": "playback", "label": "Replay the day",
                         "bind": {"to": "param", "key": "at"}, "min": 0, "max": 1, "step": 1, "value": 1,
                         "options": [{"value": 0, "label": "12:00"}, {"value": 1, "label": "24:00"}]}]}
    series = [{"name": "A", "unit": "V", "x": XS, "y": YS}]
    plain = render_spec(doc, width=600, resolve=lambda d, data, st: {"series": series})
    said = render_spec(doc, width=600, resolve=lambda d, data, st: {
        "series": series, "title": "Level, 4 to 5 Mar",
        "controls": {"replay": {"label": "Replay 4 to 5 Mar", "options": ["05 Mar 00:00", "06 Mar 00:00"]}}})
    assert said.title == "Level, 4 to 5 Mar" and "Level, 4 to 5 Mar" in said.svg and plain.title == ""
    (play,) = said.controls
    assert play["label"] == "Replay 4 to 5 Mar"
    assert play["options"] == [{"value": 0, "label": "05 Mar 00:00"}, {"value": 1, "label": "06 Mar 00:00"}]
    assert said.spec_id == plain.spec_id
    # Words that do not fit the control's steps are not applied.
    odd = render_spec(doc, width=600, resolve=lambda d, data, st: {
        "series": series, "controls": {"replay": {"options": ["only one"]}}})
    assert [o["label"] for o in odd.controls[0]["options"]] == ["12:00", "24:00"]
