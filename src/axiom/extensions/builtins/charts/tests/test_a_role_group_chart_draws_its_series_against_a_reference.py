# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A role group's series chart may draw each series against a reference, in means of its own width.

A template chart states ``relative``: ``"first"`` (each series minus its own first mean of the
stretch), ``"previous"`` (each mean minus the one before it), or ``{role = "..."}`` (each mean
minus the same moment's mean of the first channel playing that role). With ``step_s`` the means
are as wide as the chart says. The node works the differences out, so the page, a chat answer
and an export read the same numbers, and the chart says in words what it drew. Temp-dir
fixtures only.
"""

from __future__ import annotations

import textwrap

import pytest

from axiom.extensions.builtins.charts import role_groups as rg

from .test_role_groups import DAY, NOW, FakeGold

TEMPLATE = textwrap.dedent(
    """
    [template]
    id = "loop-study"
    name = "Loop study"

    [template.roles]
    temperature = "a temperature"
    level = "the loop's level"

    [[chart]]
    id = "as-read"
    title = "Temperatures"
    roles = ["temperature"]
    step_s = 1800

    [[chart]]
    id = "from-first"
    title = "Change from the first mean"
    roles = ["temperature"]
    step_s = 1800
    relative = "first"

    [[chart]]
    id = "step"
    title = "Change from the mean before"
    roles = ["temperature"]
    step_s = 1800
    relative = "previous"

    [[chart]]
    id = "minus-level"
    title = "Temperature minus level"
    roles = ["temperature"]
    step_s = 1800
    relative = { role = "level" }
    """
)

SITE = textwrap.dedent(
    """
    [role_group]
    template = "loop-study"
    site = "site-a"
    label = "Site A"
    timezone = "Etc/GMT+6"
    visibility = "shown"

    [sources.day]
    fake = "day"

    [roles]
    temperature = [ "loop:T1", "loop:T2" ]
    level = [ { ref = "loop:LEVEL", label = "Level" } ]
    """
)


@pytest.fixture
def study(tmp_path, monkeypatch):
    rg.clear_cache()
    ext = tmp_path / "extensions" / "loops" / "charts" / "templates"
    ext.mkdir(parents=True)
    (ext / "loop-study.toml").write_text(TEMPLATE)
    (tmp_path / "site.toml").write_text(SITE)
    monkeypatch.setattr(rg, "template_dirs", lambda: [tmp_path / "extensions"])
    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, *, base=None: FakeGold())
    monkeypatch.setattr(rg, "_now", lambda: NOW)
    cfg = rg.RoleGroupConfig.load(tmp_path / "site.toml")
    rg.register(cfg, tmp_path / "state")
    yield cfg, tmp_path / "state"
    rg.clear_cache()


def _read(study, chart):  # noqa: ANN001
    cfg, state = study
    got = rg.resolve_data({"site": cfg.site, "template": "loop-study", "chart": chart, "day": DAY.isoformat()},
                          state_dir=state)
    return {s["name"]: [v for v in s["y"]] for s in got["series"]}, got


def test_the_means_are_as_wide_as_the_chart_says(study) -> None:
    ys, _ = _read(study, "as-read")
    assert len(ys["T1"]) == 48  # a day in half-hour means
    assert ys["T1"][0] == 20.0 and max(ys["T1"]) == 50.0


def test_relative_first_draws_each_series_from_its_own_first_mean(study) -> None:
    plain, _ = _read(study, "as-read")
    ys, got = _read(study, "from-first")
    assert ys["T1"][0] == 0.0 and ys["T2"][0] == 0.0
    assert ys["T1"] == [round(v - plain["T1"][0], 4) for v in plain["T1"]]
    assert max(ys["T2"]) == 30.0
    assert any("first" in n for n in got["notes"])
    # The value range is of what is drawn, not of the readings.
    assert got["y_range"]["degC"][:2] == [0.0, 30.0]


def test_relative_previous_draws_the_change_from_one_mean_to_the_next(study) -> None:
    plain, _ = _read(study, "as-read")
    ys, got = _read(study, "step")
    assert ys["T1"][0] is None
    assert ys["T1"][1:] == [round(b - a, 4) for a, b in zip(plain["T1"], plain["T1"][1:], strict=False)]
    assert any("before" in n for n in got["notes"])


def test_relative_to_a_role_subtracts_that_channel_moment_by_moment(study) -> None:
    plain, _ = _read(study, "as-read")
    ys, got = _read(study, "minus-level")
    # T1 is 20 + 0.3 x level: at full level (100) the difference is 20 + 30 - 100.
    assert min(ys["T1"]) == -50.0 and ys["T1"][0] == 20.0
    assert any("Level" in n and "minus" in n for n in got["notes"])


def test_a_template_that_misstates_relative_is_refused_with_the_choices() -> None:
    bad = {"template": {"id": "t"}, "chart": [{"id": "c", "roles": ["temperature"], "relative": "sideways"}]}
    with pytest.raises(rg.RoleGroupError, match="relative"):
        rg.Template.from_mapping(bad)
    worse = {"template": {"id": "t"}, "chart": [{"id": "c", "roles": ["x"], "kind": "kpi", "recipe": "peak",
                                                  "relative": "first"}]}
    with pytest.raises(rg.RoleGroupError, match="relative"):
        rg.Template.from_mapping(worse)


def test_a_reference_role_the_site_does_not_map_is_said_not_drawn_as_zero(study, tmp_path) -> None:
    cfg, state = study
    lacking = rg.RoleGroupConfig.from_mapping(
        {**cfg.as_mapping(), "roles": {"temperature": ["loop:T1"]}}, base=tmp_path)
    got = rg.resolve_data({"site": cfg.site, "template": "loop-study", "chart": "minus-level",
                           "day": DAY.isoformat()}, state_dir=state, config=lacking)
    assert got["series"][0]["y"][0] == 20.0  # as read
    assert any("no source mapped" in n for n in got["notes"])
