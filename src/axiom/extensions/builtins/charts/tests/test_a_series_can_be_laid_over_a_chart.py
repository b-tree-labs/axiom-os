# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A reader lays another series over a chart of lines, and is told when one cannot be.

``add`` names channels of the group's own site. Each is read for the chart's stretch through
the group's own source. A second unit takes the right axis; a third is refused with the
sentence that says why, as is a chart with no line over time to lay it beside. An added
series says so, has an id of its own, and can be turned off like any other.
"""

from __future__ import annotations

import re

from axiom.extensions.builtins.charts import role_groups as rg
from axiom.extensions.builtins.scidisplay.chart_kinds import NO_SOURCE_TO_ADD_FROM, render_spec

from .test_role_groups import DAY, _graph, site  # noqa: F401


def _draw(site, chart: str, **more):  # noqa: ANN001, F811
    cfg, state = site
    spec = _graph(rg.build_group(cfg), chart)["spec"]
    verb = spec["data"]["verb"]
    spec = {**spec, "data": {"verb": {**verb, "params": {**verb["params"], "day": DAY.isoformat()}}}}
    return render_spec(spec, width=700, resolve=rg.resolver(state), **more)


def _rows(drawn) -> dict[str, dict]:  # noqa: ANN001
    return {r["id"]: r for r in drawn.readout["series"]}


def test_a_series_in_the_charts_unit_joins_its_axis(site) -> None:  # noqa: F811
    drawn = _draw(site, "temperatures", add=[{"ref": "loop:T1", "label": "First again"}])
    # The chart's own channel is not added twice.
    assert drawn.refused == [{"ref": "loop:T1", "reason": "loop:T1 is already one of this chart's series."}]
    drawn = _draw(site, "level", add=[{"ref": "model:EST", "label": "Estimate"}])
    row = _rows(drawn)["add:model:EST"]
    assert (row["name"], row["unit"], row["added"], row["visible"]) == ("Estimate", "percent", True, True)
    assert row["points"] and not drawn.refused
    assert 'data-series="add:model:EST"' in drawn.svg
    # One unit, one axis: nothing was put on the right.
    assert "axk-y2" not in drawn.svg and len(set(r["unit"] for r in _rows(drawn).values())) == 1


def test_a_second_unit_takes_the_right_axis_and_a_third_is_refused(site) -> None:  # noqa: F811
    drawn = _draw(site, "level", add=[{"ref": "loop:T1"}, {"ref": "loop:T2"}, {"ref": "loop:POS_A", "label": "A"}])
    rows = _rows(drawn)
    assert [rows[i]["unit"] for i in ("loop:LEVEL", "add:loop:T1", "add:loop:T2")] == ["percent", "degC", "degC"]
    # Both temperatures are drawn, against their own axis.
    assert all(rows[i]["points"] for i in ("add:loop:T1", "add:loop:T2"))
    assert "add:loop:POS_A" not in rows
    (no,) = drawn.refused
    assert no["ref"] == "loop:POS_A"
    assert no["reason"] == ("A is in steps, and this chart already has an axis in each of percent and degC: "
                            "a third axis would be read as one of those two.")
    assert any(n == f"Not added: {no['reason']}" for n in drawn.notes)
    # Asked for the left axis, a second unit is refused: one axis cannot say both.
    left = _draw(site, "level", add=[{"ref": "loop:T1", "axis": "left"}])
    assert "Ask for the right axis" in left.refused[0]["reason"] and "add:loop:T1" not in _rows(left)


def test_an_added_series_is_turned_off_like_any_other_and_keeps_its_colour(site) -> None:  # noqa: F811
    add = [{"ref": "loop:T1"}, {"ref": "loop:T2"}]

    def colours(drawn) -> dict[str, str]:  # noqa: ANN001
        return dict(re.findall(r'<g class="axk-series" data-series="([^"]+)" data-name="[^"]*" data-colour="([^"]+)">',
                               drawn.svg))

    whole = _draw(site, "level", add=add)
    assert len(set(colours(whole).values())) == 3
    less = _draw(site, "level", add=add, hide=["add:loop:T1"])
    rows = _rows(less)
    assert rows["add:loop:T1"]["visible"] is False and rows["add:loop:T1"]["points"] == []
    assert rows["add:loop:T1"]["added"] is True
    assert colours(less) == {k: v for k, v in colours(whole).items() if k != "add:loop:T1"}
    assert not any("No series" in n for n in less.notes)


def test_no_more_than_six_are_added(site) -> None:  # noqa: F811
    refs = ["model:EST", "loop:T1", "loop:T2", "loop:T1", "model:EST", "loop:T2", "loop:POS_A"]
    drawn = _draw(site, "level", add=[{"ref": r} for r in refs])
    assert drawn.refused[-1] == {"ref": "loop:POS_A",
                                 "reason": "At most 6 series can be added to one chart; remove one to add loop:POS_A."}
    assert rg.MAX_ADDED == 6


def test_a_chart_with_no_line_over_time_refuses_with_the_reason(site) -> None:  # noqa: F811
    for chart, words in (("total", "one figure for the whole stretch"), ("peak", "one figure for the whole stretch"),
                         ("at-peak", "bars read at one moment"), ("state", "states as a strip")):
        drawn = _draw(site, chart, add=[{"ref": "loop:T1"}])
        assert [r["ref"] for r in drawn.refused] == ["loop:T1"], chart
        assert words in drawn.refused[0]["reason"], chart
        assert any(n.startswith("Not added: ") for n in drawn.notes), chart
        assert drawn.as_dict()["refused"] == drawn.refused


def test_a_chart_whose_readings_are_written_in_it_has_nowhere_to_read_another_from() -> None:
    x = [f"2026-03-01T0{h}:00:00+00:00" for h in range(4)]
    doc = {"schema_version": "2.0", "id": "c", "kind": "line", "title": "Flow",
           "data": {"series": [{"name": "Flow", "unit": "L/s", "x": x, "y": [1, 2, 3, 4]}]}}
    drawn = render_spec(doc, width=600, add=[{"ref": "plant:OTHER"}])
    assert drawn.refused == [{"ref": "plant:OTHER", "reason": NO_SOURCE_TO_ADD_FROM}]
    assert render_spec(doc, width=600).refused == [] and "refused" not in render_spec(doc, width=600).as_dict()


def test_what_the_source_will_not_serve_is_refused_not_drawn(site, monkeypatch) -> None:  # noqa: F811
    cfg, _state = site
    source = rg._source(cfg)
    # A source that lists what it serves: a channel outside the list is never read.
    monkeypatch.setattr(type(source), "channels", lambda self: [{"feed": "loop", "channel": "T1"}], raising=False)
    read = []
    was = type(source).read
    monkeypatch.setattr(type(source), "read", lambda self, feed, ch, *a: read.append(ch) or was(self, feed, ch, *a))
    drawn = _draw(site, "level", add=[{"ref": "loop:T1"}, {"ref": "other:SECRET"}])
    assert "add:loop:T1" in _rows(drawn)
    assert drawn.refused == [{"ref": "other:SECRET",
                              "reason": "Site A's source has no channel other:SECRET that can be read here."}]
    assert "SECRET" not in read
