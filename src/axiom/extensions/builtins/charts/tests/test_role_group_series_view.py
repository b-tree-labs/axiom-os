# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A reader turns a role group's series, or a whole role's set, on and off.

The chart's data verb takes ``hide`` and ``only`` (series ids: a channel's ``feed:channel``).
A hidden series is not read, not drawn and not in the value range, and is still listed with
the role it plays, so a settings panel shows it unchecked. Temp-dir fixtures only.
"""

from __future__ import annotations

from axiom.extensions.builtins.charts import role_groups as rg
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

from .test_role_groups import DAY, _graph, site  # noqa: F401 - the fixture


def _params(cfg, chart, **more):  # noqa: ANN001
    return {"site": cfg.site, "template": "loop-day", "chart": chart, "day": DAY.isoformat(), **more}


def test_every_series_says_its_id_and_the_role_it_plays(site) -> None:  # noqa: F811
    cfg, state = site
    got = rg.resolve_data(_params(cfg, "estimate"), state_dir=state)
    assert [(s["id"], s["set"], s["set_label"], s["order"]) for s in got["series"]] == [
        ("loop:LEVEL", "level", "the loop's level", 0),
        ("model:EST", "level_estimate", "a model's estimate of the level", 1)]


def test_a_hidden_series_is_left_out_of_the_data_and_of_the_value_range(site) -> None:  # noqa: F811
    cfg, state = site
    whole = rg.resolve_data(_params(cfg, "positions"), state_dir=state)
    less = rg.resolve_data(_params(cfg, "positions", hide=["loop:POS_B"]), state_dir=state)
    assert [s["id"] for s in less["series"]] == ["loop:POS_A"]
    assert [(h["id"], h["name"], h["set"]) for h in less["hidden_series"]] == [("loop:POS_B", "B", "position")]
    # POS_B runs 20 above POS_A: without it the range's top is POS_A's own.
    assert whole["y_range"]["steps"][1] == 520 and less["y_range"]["steps"][1] == 500


def test_only_keeps_the_named_series_and_an_unknown_id_is_said(site) -> None:  # noqa: F811
    cfg, state = site
    got = rg.resolve_data(_params(cfg, "positions", only=["loop:POS_B", "loop:NOPE"]), state_dir=state)
    assert [s["id"] for s in got["series"]] == ["loop:POS_B"]
    assert any("loop:NOPE" in n and "ignored" in n for n in got["notes"])


def test_the_picture_and_the_readout_follow_and_a_window_ranges_only_what_is_shown(site) -> None:  # noqa: F811
    cfg, state = site
    spec = _graph(rg.build_group(cfg), "estimate")["spec"]
    drawn = render_spec(spec, width=700, resolve=rg.resolver(state), hide=["model:EST"])
    rows = {r["id"]: r for r in drawn.readout["series"]}
    assert rows["loop:LEVEL"]["visible"] and rows["loop:LEVEL"]["set"] == "level"
    assert rows["model:EST"] == {**rows["model:EST"], "visible": False, "role": "simulated",
                                 "set": "level_estimate", "points": []}
    assert 'data-series="model:EST"' not in drawn.svg and 'data-series="loop:LEVEL"' in drawn.svg
    # The same asked in the chart's own parameters, as a page keeps it with the day.
    params = {**spec["data"]["verb"]["params"], "hide": ["model:EST"]}
    kept = render_spec({**spec, "data": {"verb": {"name": rg.VERB, "params": params}}}, width=700,
                       resolve=rg.resolver(state))
    assert [r["visible"] for r in kept.readout["series"]] == [True, False]


def test_every_series_hidden_is_a_frame_that_says_so_not_no_readings(site) -> None:  # noqa: F811
    cfg, state = site
    spec = _graph(rg.build_group(cfg), "positions")["spec"]
    drawn = render_spec(spec, width=700, resolve=rg.resolver(state), hide=["loop:POS_A", "loop:POS_B"])
    assert "Every series is turned off" in drawn.svg
    assert [r["visible"] for r in drawn.readout["series"]] == [False, False]


def test_a_channel_is_one_colour_on_every_chart_of_the_group_and_an_estimate_has_its_own(site) -> None:  # noqa: F811
    import re

    cfg, state = site
    group = rg.build_group(cfg)

    def colours(chart: str, **more) -> dict[str, str]:
        svg = render_spec(_graph(group, chart)["spec"], width=700, resolve=rg.resolver(state), **more).svg
        return dict(re.findall(r'<g class="axk-series" data-series="([^"]+)" data-name="[^"]*" data-colour="([^"]+)">', svg))

    alone, paired = colours("level"), colours("estimate")
    # The level is the same colour where it is drawn alone and beside its estimate.
    assert alone["loop:LEVEL"] == paired["loop:LEVEL"]
    # Its estimate is another colour, not the level's dashed.
    assert paired["model:EST"] != paired["loop:LEVEL"]
    assert rg.colour_slots(cfg)["estimate"] == {"loop:LEVEL": 0, "model:EST": 1}
    # With the level turned off, the estimate keeps the colour it had.
    assert colours("estimate", hide=["loop:LEVEL"]) == {"model:EST": paired["model:EST"]}


def test_a_template_may_ask_for_an_estimate_in_its_measurements_colour(site, tmp_path) -> None:  # noqa: F811
    cfg, _state = site
    path = tmp_path / "extensions" / "loops" / "charts" / "templates" / "loop-day.toml"
    path.write_text(path.read_text().replace('estimates = ["level_estimate"]',
                                             'estimates = ["level_estimate"]\npair_colour = true'))
    rg.clear_cache()
    spec = _graph(rg.build_group(cfg), "estimate")["spec"]
    assert spec["encoding"]["pair_colour"] is True
    path.write_text(path.read_text().replace("pair_colour = true", 'pair_colour = "yes"'))
    rg.clear_cache()
    import pytest

    with pytest.raises(rg.RoleGroupError, match="pair_colour is true or false"):
        rg.build_group(cfg)
