# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A reader zooms a chart's value axis to a range they chose, and the picture says its axes.

The drawn figure says, on its root, the numbers each value axis spans (``data-y-axes``), so a
page can turn a stretch a reader dragged along the axis into a range. The chart's verb takes
that range back by unit (``value_range``) and the axis is drawn at exactly it: no padding is
added to a range somebody chose. A range that cannot be an axis is said and not applied.
"""

from __future__ import annotations

import html
import json
import re

import pytest

from axiom.extensions.builtins.charts import role_groups as rg
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

from .test_role_groups import DAY, FakeGold, _graph, site  # noqa: F401


def _spec(site, chart="level", **params):  # noqa: ANN001, F811
    cfg, state = site
    spec = _graph(rg.build_group(cfg), chart)["spec"]
    verb = spec["data"]["verb"]
    return {**spec, "data": {"verb": {**verb, "params": {**verb["params"], "day": DAY.isoformat(), **params}}}}, state


def _axes(svg: str) -> dict[str, dict]:
    said = re.search(r'data-y-axes="([^"]*)"', svg)
    assert said, "the figure says its value axes on its root"
    return {a["unit"]: a for a in json.loads(html.unescape(said.group(1)))}


def _data(site, **params):  # noqa: ANN001, F811
    spec, state = _spec(site, **params)
    return rg.resolve_data(spec["data"]["verb"]["params"], state_dir=state)


def test_the_picture_says_the_numbers_its_value_axis_spans(site) -> None:  # noqa: F811
    spec, state = _spec(site)
    axes = _axes(render_spec(spec, width=700, resolve=rg.resolver(state)).svg)
    percent = axes["percent"]
    scale = "log" if ((spec.get("axes") or {}).get("y") or {}).get("type") == "log" else "linear"
    assert percent["kind"] == scale and percent["low"] < percent["high"]
    # The day's readings reach 100; the axis holds them with its usual margin.
    assert percent["high"] >= 100


def test_a_range_a_reader_chose_is_the_axis_exactly(site) -> None:  # noqa: F811
    assert _data(site, value_range={"percent": [20, 60]})["y_asked"] == {"percent": [20.0, 60.0]}
    spec, state = _spec(site, value_range={"percent": [20, 60]})
    drawn = render_spec(spec, width=700, resolve=rg.resolver(state))
    percent = _axes(drawn.svg)["percent"]
    assert (percent["low"], percent["high"]) == (20.0, 60.0), "no margin is added to a range somebody chose"
    assert any("Value axis zoomed to 20 to 60 percent" in n for n in drawn.notes)


def test_no_range_asked_leaves_the_axis_as_it_was(site) -> None:  # noqa: F811
    assert "y_asked" not in _data(site)
    assert not any("zoomed" in n for n in _data(site).get("notes", []))


@pytest.mark.parametrize("bad", [{"percent": [60, 20]}, {"percent": [5, 5]}, {"percent": ["a", 3]},
                                 {"percent": [1]}, {"percent": [float("nan"), 2]}, "wide", {"furlongs": [1, 2]}])
def test_a_range_that_cannot_be_an_axis_is_said_and_not_applied(site, bad) -> None:  # noqa: F811
    got = _data(site, value_range=bad)
    assert "y_asked" not in got
    assert any(n.startswith("Value range not applied") for n in got["notes"])


def test_a_log_axis_is_not_zoomed_to_a_range_that_reaches_zero(site, monkeypatch) -> None:  # noqa: F811
    spec, state = _spec(site, value_range={"percent": [0, 50]})
    spec = {**spec, "axes": {**(spec.get("axes") or {}), "y": {"type": "log"}}}
    drawn = render_spec(spec, width=700, resolve=rg.resolver(state))
    percent = _axes(drawn.svg)["percent"]
    assert percent["kind"] == "log" and percent["low"] > 0
    assert (percent["low"], percent["high"]) != (0.0, 50.0)


def test_a_log_axis_takes_a_range_above_zero_exactly(site) -> None:  # noqa: F811
    spec, state = _spec(site, value_range={"percent": [1, 50]})
    spec = {**spec, "axes": {**(spec.get("axes") or {}), "y": {"type": "log"}}}
    percent = _axes(render_spec(spec, width=700, resolve=rg.resolver(state)).svg)["percent"]
    assert (percent["kind"], percent["low"], percent["high"]) == ("log", 1.0, 50.0)
