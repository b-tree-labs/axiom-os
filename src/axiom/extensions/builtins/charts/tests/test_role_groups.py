# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Role groups: a product's chart template, filled by a site's map from roles to its channels.

A product ships a template that names ROLES (what a channel is for), never a channel. A site
hands over which of its channels play each role, where its gold is, and its time zone. The
result is a prebuilt group on the Charts page with a day picker: every chart is drawn for the
chosen day, read from gold at draw time. Temp-dir fixtures only; nothing reads a developer's
state or database.
"""

from __future__ import annotations

import html
import json
import re
import textwrap
from datetime import UTC, date, datetime, timedelta

import pytest

from axiom.extensions.builtins.charts import kinds_sources as ks
from axiom.extensions.builtins.charts import prebuilt
from axiom.extensions.builtins.charts import role_groups as rg
from axiom.extensions.builtins.scidisplay import unified_spec as us
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

DAY = date(2026, 9, 10)
QUIET = date(2026, 9, 9)
NOW = datetime(2026, 9, 20, tzinfo=UTC)


class FakeGold:
    """Two days of one site. On DAY the level ramps 0 -> 100 from 06:00 to 08:00 site time, holds
    to 12:00 and drops to 0; QUIET has readings and no level. Every other day has none.

    ``LEVEL`` is percent; ``POS_A`` / ``POS_B`` are positions that follow the level; ``T1``
    and ``T2`` temperatures; ``EST`` a modelled level. The site is UTC-6, so its day runs
    06:00 UTC to 06:00 UTC.
    """

    OFFSET = 6 * 3600

    def _value(self, channel: str, t: float) -> float | None:
        local = t - self.OFFSET
        day = datetime.fromtimestamp(local, UTC).date()
        if day not in (DAY, QUIET):
            return None
        h = (local % 86400) / 3600.0
        level = 0.0
        if day == DAY:
            level = 0.0 if h < 6 else min(100.0, (h - 6) * 50) if h < 12 else 0.0
        return {
            "LEVEL": level,
            "EST": level * 0.9,
            "POS_A": 300 + level * 2,
            "POS_B": 320 + level * 2,
            "T1": 20 + level * 0.3,
            "T2": 21 + level * 0.3,
        }[channel]

    def read(self, feed, channel, start, end, step):  # noqa: ANN001
        raw = []
        t = start.timestamp()
        while t < end.timestamp():
            v = self._value(channel, t)
            if v is not None:
                raw.append((t, v, "good"))
            t += 60
        return ks.bucket(raw, start.timestamp(), end.timestamp(), step)

    def unit(self, feed, channel):  # noqa: ANN001
        return {"LEVEL": "percent", "EST": "percent", "T1": "degC", "T2": "degC"}.get(channel, "steps")

    def lineage(self):
        return "gold.signals (fake)"

    def carries_quality(self):
        return True


TEMPLATE = textwrap.dedent(
    """
    [template]
    id = "loop-day"
    name = "Loop day"
    day_picker = true
    layout = "2"

    [template.roles]
    level = "the loop's level"
    position = "an actuator's position"
    temperature = "a temperature"
    level_estimate = "a model's estimate of the level"

    [[chart]]
    id = "level"
    title = "Level"
    roles = ["level"]
    y = "log"

    [[chart]]
    id = "positions"
    title = "Positions"
    kind = "step"
    roles = ["position"]

    [[chart]]
    id = "temperatures"
    title = "Temperatures"
    roles = ["temperature"]

    [[chart]]
    id = "estimate"
    title = "Level and its estimate"
    roles = ["level"]
    estimates = ["level_estimate"]

    [[chart]]
    id = "total"
    title = "Level-hours"
    kind = "kpi"
    recipe = "total"
    roles = ["level"]
    unit = "percent h"

    [[chart]]
    id = "peak"
    title = "Peak level"
    kind = "kpi"
    recipe = "peak"
    roles = ["level"]

    [[chart]]
    id = "state"
    title = "Operating state"
    kind = "state"
    recipe = "state"
    roles = ["level"]
    states = [ { name = "Off", below = 1 }, { name = "Changing", below = 90 }, { name = "At level" } ]

    [[chart]]
    id = "at-peak"
    title = "Positions at peak level"
    kind = "bar"
    recipe = "at_peak"
    roles = ["position"]
    of = "level"

    [[chart]]
    id = "plateau"
    title = "Mean position on the low plateau"
    kind = "kpi"
    recipe = "median_where"
    roles = ["position"]
    where = { role = "level", between = [10, 60] }
    hours = [6, 12]
    min_points = 5

    [[chart]]
    id = "unmapped"
    title = "Something this site does not have"
    roles = ["pressure"]
    """
)

SITE = textwrap.dedent(
    """
    [role_group]
    template = "loop-day"
    site = "site-a"
    label = "Site A"
    timezone = "Etc/GMT+6"
    visibility = "shown"
    delay_hours = 24
    days_back = 30

    [sources.day]
    fake = "day"

    [roles]
    level = [ { ref = "loop:LEVEL", label = "Level" } ]
    position = [ { ref = "loop:POS_A", label = "A" }, { ref = "loop:POS_B", label = "B" } ]
    temperature = [ "loop:T1", "loop:T2" ]
    level_estimate = [ { ref = "model:EST", label = "Level estimate" } ]
    """
)


@pytest.fixture
def site(tmp_path, monkeypatch):
    """A product extension dir holding the template, and a site config registered in a temp state dir."""
    rg.clear_cache()
    ext = tmp_path / "extensions" / "loops"
    (ext / "charts" / "templates").mkdir(parents=True)
    (ext / "charts" / "templates" / "loop-day.toml").write_text(TEMPLATE)
    (tmp_path / "site.toml").write_text(SITE)
    monkeypatch.setattr(rg, "template_dirs", lambda: [tmp_path / "extensions"])

    def _open(spec, site_id, *, base=None):  # noqa: ANN001
        assert "fake" in spec, "the test names only fake sources"
        return FakeGold()

    monkeypatch.setattr(rg, "open_source", _open)
    monkeypatch.setattr(rg, "_now", lambda: NOW)
    cfg = rg.RoleGroupConfig.load(tmp_path / "site.toml")
    rg.register(cfg, tmp_path / "state")
    yield cfg, tmp_path / "state"
    rg.clear_cache()


def _graph(group, chart_id):
    return next(g for g in group["graphs"] if g["spec"]["id"].endswith(f"-{chart_id}"))


def _draw(spec, state_dir, day=None):  # noqa: ANN001
    if day:
        spec = {**spec, "data": {"verb": {**spec["data"]["verb"],
                                          "params": {**spec["data"]["verb"]["params"], "day": day}}}}
    return render_spec(spec, width=600, resolve=rg.resolver(state_dir))


def _data(spec, state_dir, day=None):  # noqa: ANN001
    params = dict(spec["data"]["verb"]["params"])
    if day:
        params["day"] = day
    return rg.resolve_data(params, state_dir=state_dir)


def test_the_site_map_fills_the_template_as_a_group_with_a_day_picker(site) -> None:
    cfg, state = site
    group = rg.build_group(cfg)
    assert group["id"] == "loop-day-site-a" and group["name"] == "Loop day · Site A"
    assert group["day_picker"] is True and group["day"] == DAY.isoformat()
    assert group["kind"] == "site" and group["visibility"] == "shown"
    verbs = [g["spec"]["data"]["verb"] for g in group["graphs"]]
    assert [v["params"]["chart"] for v in verbs] == [
        "level", "positions", "temperatures", "estimate", "total", "peak", "state", "at-peak", "plateau"]
    for g, v in zip(group["graphs"], verbs, strict=True):
        assert us.validate(g["spec"]) == [], g["spec"]["id"]
        assert v["name"] == rg.VERB
        assert {k: v["params"][k] for k in ("site", "template", "day")} == {
            "site": "site-a", "template": "loop-day", "day": DAY.isoformat()}


def test_a_chart_whose_roles_the_site_does_not_map_is_left_out_and_named(site) -> None:
    cfg, _ = site
    group = rg.build_group(cfg)
    assert not any(g["spec"]["id"].endswith("-unmapped") for g in group["graphs"])
    assert group["omitted"] == [{"chart": "unmapped", "roles": ["pressure"]}]


def test_a_chart_draws_every_channel_the_site_maps_to_its_role_with_its_unit_and_axis(site) -> None:
    cfg, state = site
    group = rg.build_group(cfg)
    level, positions = _graph(group, "level")["spec"], _graph(group, "positions")["spec"]
    assert level["axes"]["y"]["type"] == "log"
    got = _data(positions, state)
    assert [s["name"] for s in got["series"]] == ["A", "B"]
    assert {s["unit"] for s in got["series"]} == {"steps"}
    assert "<svg" in _draw(level, state).svg


def test_the_day_is_the_site_s_own_day_and_a_new_day_re_scopes_the_chart(site) -> None:
    cfg, state = site
    level = _graph(rg.build_group(cfg), "level")["spec"]
    on = _data(level, state)["series"][0]
    # Site midnight (06:00 UTC), stamped in the site's own offset so the axis reads its clock.
    assert on["x"][0] == "2026-09-10T00:00:00-06:00" and max(v for v in on["y"] if v is not None) == 100.0
    quiet = _data(level, state, day=QUIET.isoformat())["series"][0]
    assert quiet["x"][0] == "2026-09-09T00:00:00-06:00" and max(quiet["y"]) == 0.0


def test_a_time_chart_spans_the_whole_day_as_the_legacy_figure_does(site) -> None:
    cfg, state = site
    for chart in ("positions", "state"):
        got = _data(_graph(rg.build_group(cfg), chart)["spec"], state)
        assert got["x_range"] == ["2026-09-10T00:00:00-06:00", "2026-09-11T00:00:00-06:00"], chart


def test_every_chart_with_a_time_axis_declares_the_replay_the_every_kind_group_declares(site) -> None:
    from axiom.extensions.builtins.charts import kinds_group as kg

    cfg, _ = site
    group = rg.build_group(cfg)
    for chart in ("level", "positions", "temperatures", "estimate", "state"):
        spec = _graph(group, chart)["spec"]
        (play,) = spec["controls"]
        assert play["id"] == kg.PLAY_ID and play["type"] == "playback" and play["loop"] is True, chart
        assert play["bind"] == {"to": "param", "key": kg.PLAY_PARAM}, chart
        # It opens on the last step, the whole day: the full picture, as before there was a replay.
        assert play["value"] == play["max"] == rg.FRAMES - 1, chart
        labels = [o["label"] for o in play["options"]]
        assert labels[0] == "00:30" and labels[-1] == "24:00", "the readout is the site's clock"
        assert DAY.isoformat() not in play["label"], "the day picker names the day; a new day keeps the label true"
        assert us.validate(spec) == [], chart
    # The same declaration, not a second one: only the label and the clock's name differ.
    theirs = kg.playback_control("Replay the day", rg.FRAMES)
    assert _graph(group, "level")["spec"]["controls"] == [theirs]


def test_a_chart_that_is_one_figure_for_the_day_declares_no_replay(site) -> None:
    cfg, _ = site
    group = rg.build_group(cfg)
    for chart in ("at-peak", "total", "peak", "plateau"):
        assert "controls" not in _graph(group, chart)["spec"], chart


def test_an_earlier_moment_draws_fewer_points_on_the_same_whole_day_axis(site) -> None:
    cfg, state = site
    level = _graph(rg.build_group(cfg), "level")["spec"]
    params = level["data"]["verb"]["params"]
    whole = rg.resolve_data(params, state_dir=state)
    assert rg.resolve_data({**params, "at": rg.FRAMES - 1}, state_dir=state) == whole
    # Step 15 of 48 is 08:00 on the site's clock: the ramp has just reached its top.
    early = rg.resolve_data({**params, "at": 15}, state_dir=state)
    assert len(early["series"][0]["x"]) == 8 * 60 < len(whole["series"][0]["x"]) == 24 * 60
    assert early["series"][0]["x"][-1] == "2026-09-10T07:59:00-06:00"
    assert early["x_range"] == whole["x_range"], "the axis is the whole day at every moment"
    # Before the first reading that is not zero the chart is an empty day, not a refusal.
    first = rg.resolve_data({**params, "at": 0}, state_dir=state)
    assert len(first["series"][0]["x"]) == 30
    # The page moves the control; the renderer hands its value to the same read.
    drawn = render_spec(level, state={"replay": 15}, width=600, resolve=rg.resolver(state))
    full = render_spec(level, width=600, resolve=rg.resolver(state))
    assert len(drawn.readout["series"][0]["points"]) == 8 * 60
    assert len(full.readout["series"][0]["points"]) == 24 * 60
    assert next(c for c in drawn.controls if c["id"] == "replay")["value"] == 15
    state_chart = _graph(rg.build_group(cfg), "state")["spec"]["data"]["verb"]["params"]
    assert len(rg.resolve_data({**state_chart, "at": 15}, state_dir=state)["series"][0]["x"]) == 8 * 60


def test_the_day_picker_offers_only_days_with_readings_and_old_enough(site, monkeypatch) -> None:
    cfg, _ = site
    assert [d["date"] for d in rg.build_group(cfg)["days"]] == [QUIET.isoformat(), DAY.isoformat()]
    assert all(d["rows"] > 0 for d in rg.build_group(cfg)["days"])
    monkeypatch.setattr(rg, "_now", lambda: datetime(2026, 9, 11, 12, tzinfo=UTC))
    rg.clear_cache()
    assert [d["date"] for d in rg.build_group(cfg)["days"]] == [QUIET.isoformat()]


def test_a_day_younger_than_the_delay_is_refused_at_draw_time(site) -> None:
    cfg, state = site
    level = _graph(rg.build_group(cfg), "level")["spec"]
    with pytest.raises(rg.RoleGroupError, match="not 24 h old"):
        _data(level, state, day=(NOW.date()).isoformat())


def test_an_estimate_is_its_measurement_s_counterpart(site) -> None:
    cfg, state = site
    got = _data(_graph(rg.build_group(cfg), "estimate")["spec"], state)["series"]
    assert [s["name"] for s in got] == ["Level", "Level estimate"]
    assert got[1]["role"] == "simulated" and got[1]["counterpart_of"] == "Level"


def test_total_integrates_over_hours_and_skips_gaps(site) -> None:
    cfg, state = site
    row = _data(_graph(rg.build_group(cfg), "total")["spec"], state)["series"][0]
    # Ramp 0->100 over 2 h (100 percent h), hold 100 for 4 h (400), then off.
    assert row["unit"] == "percent h" and row["y"] == [pytest.approx(500.0, rel=0.01)]


def test_peak_names_its_value_and_when(site) -> None:
    cfg, state = site
    row = _data(_graph(rg.build_group(cfg), "peak")["spec"], state)["series"][0]
    assert row["y"] == [100.0] and row["unit"] == "percent" and "08:00" in row["name"]


def test_state_buckets_the_role_into_named_states(site) -> None:
    cfg, state = site
    spec = _graph(rg.build_group(cfg), "state")["spec"]
    assert spec["encoding"]["states"] == ["Off", "Changing", "At level"] and "subtitle" not in spec
    s = _data(spec, state)["series"][0]
    assert set(v for v in s["y"] if v is not None) == {0, 1, 2}
    svg = _draw(spec, state).svg
    assert all(name in svg for name in ("Off", "Changing", "At level"))


def test_at_peak_reads_each_channel_when_another_role_peaked(site) -> None:
    cfg, state = site
    s = _data(_graph(rg.build_group(cfg), "at-peak")["spec"], state)["series"][0]
    assert s["x"] == ["A", "B"] and s["y"] == [500.0, 520.0]


def test_median_where_keeps_only_the_moments_the_condition_holds(site) -> None:
    cfg, state = site
    row = _data(_graph(rg.build_group(cfg), "plateau")["spec"], state)["series"][0]
    # Level between 10 and 60 is 06:12..07:12 site time: positions 320..420 and 340..440, mean 380.
    assert row["y"][0] == pytest.approx(380.0, abs=3)


def test_median_where_on_a_day_the_condition_never_held_says_so_and_draws_nothing_else(site) -> None:
    cfg, state = site
    spec = _graph(rg.build_group(cfg), "plateau")["spec"]
    with pytest.raises(rg.RoleGroupError, match="not measured on this day"):
        _data(spec, state, day=QUIET.isoformat())
    drawn = _draw(spec, state, day=QUIET.isoformat())
    assert "not measured on this day" in drawn.svg and "<line" not in drawn.svg


def test_a_registered_role_group_is_a_prebuilt_group(site) -> None:
    _, state = site
    got = [g for g in prebuilt.listing(state) if g["id"] == "loop-day-site-a"]
    assert got and got[0]["prebuilt"] is True and got[0]["day_picker"] is True


def test_the_skill_registers_a_config_and_the_cli_says_what_it_built(site, tmp_path, monkeypatch, capsys) -> None:
    from axiom.extensions.builtins.charts import cli

    _, state = site
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: state)
    code = cli.main(["role-group", "--config", str(tmp_path / "site.toml"), "--dry-run", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["group"] == "Loop day · Site A" and out["registered"] is False
    assert out["omitted"] == ["unmapped"] and "level" in out["charts"]


# --- a range of days ---------------------------------------------------------------------------


def _params(cfg, chart):  # noqa: ANN001, ANN202
    return dict(_graph(rg.build_group(cfg), chart)["spec"]["data"]["verb"]["params"])


def test_one_day_asked_as_a_range_is_the_same_as_that_day(site) -> None:
    cfg, state = site
    for chart in ("level", "positions", "estimate", "total", "peak", "state", "at-peak", "plateau"):
        params = _params(cfg, chart)
        by_day = rg.resolve_data(params, state_dir=state)
        dates = rg.resolve_data({**params, "from": "2026-09-10", "to": "2026-09-10"}, state_dir=state)
        times = rg.resolve_data({**params, "from": "2026-09-10T00:00", "to": "2026-09-11T00:00"}, state_dir=state)
        assert by_day == dates == times, chart
    # from and to win over day when both are there.
    other = rg.resolve_data({**_params(cfg, "level"), "day": QUIET.isoformat(), "from": "2026-09-10",
                             "to": "2026-09-10"}, state_dir=state)
    assert other == rg.resolve_data(_params(cfg, "level"), state_dir=state)


def test_a_range_of_three_days_draws_all_three_with_a_bounded_number_of_points(site) -> None:
    cfg, state = site
    got = rg.resolve_data({**_params(cfg, "level"), "from": "2026-09-08", "to": "2026-09-10"}, state_dir=state)
    assert got["x_range"] == ["2026-09-08T00:00:00-06:00", "2026-09-11T00:00:00-06:00"]
    xs = got["series"][0]["x"]
    assert {x[:10] for x in xs} == {"2026-09-09", "2026-09-10"}, "the 8th has no readings; the others are drawn"
    assert 400 < len(xs) <= rg.MAX_POINTS
    step = (datetime.fromisoformat(xs[1]) - datetime.fromisoformat(xs[0])).total_seconds()
    assert step > 60, "a wider span is read in wider buckets"
    assert max(v for v in got["series"][0]["y"] if v is not None) == 100.0
    assert any("8 to 10 Sep" in n for n in got["notes"])
    drawn = render_spec({**_graph(rg.build_group(cfg), "level")["spec"]}, state=None, width=700,
                        resolve=lambda d, data, st: rg.resolve_data(
                            {**data["verb"]["params"], "from": "2026-09-08", "to": "2026-09-10"}, state_dir=state))
    assert [drawn.readout["from"], drawn.readout["to"]] == got["x_range"]


def test_a_summary_over_a_range_is_computed_over_it_and_says_so(site) -> None:
    cfg, state = site
    span = {"from": "2026-09-09", "to": "2026-09-10"}
    total = rg.resolve_data({**_params(cfg, "total"), **span}, state_dir=state)
    one = rg.resolve_data(_params(cfg, "total"), state_dir=state)
    assert total["title"] == "Level-hours, 9 to 10 Sep" and total["series"][0]["name"] == "Level-hours, 9 to 10 Sep"
    assert total["series"][0]["y"][0] == pytest.approx(one["series"][0]["y"][0], rel=0.02), "the 9th adds nothing"
    assert "title" not in one
    peak = rg.resolve_data({**_params(cfg, "peak"), **span}, state_dir=state)
    assert peak["title"] == "Peak level, 9 to 10 Sep" and peak["series"][0]["y"] == [100.0]
    assert " at 10 Sep 08:" in peak["series"][0]["name"], "when, with its day"
    state_chart = rg.resolve_data({**_params(cfg, "state"), **span}, state_dir=state)
    assert state_chart["x_range"] == ["2026-09-09T00:00:00-06:00", "2026-09-11T00:00:00-06:00"]
    assert {state_chart["series"][0]["levels"][i] for i in state_chart["series"][0]["y"] if i is not None} == {
        "Off", "Changing", "At level"}
    bars = rg.resolve_data({**_params(cfg, "at-peak"), **span}, state_dir=state)
    assert bars["series"][0]["y"] == [500.0, 520.0] and "10 Sep" in bars["notes"][0]
    # The figure and what a page is handed both carry the title the range makes true.
    spec = _graph(rg.build_group(cfg), "total")["spec"]
    drawn = render_spec(spec, width=400, resolve=lambda d, data, st: rg.resolve_data(
        {**data["verb"]["params"], **span}, state_dir=state))
    assert drawn.as_dict()["title"] == "Level-hours, 9 to 10 Sep" and "9 to 10 Sep" in drawn.svg
    assert "title" not in render_spec(spec, width=400, resolve=rg.resolver(state)).as_dict()
    # A range across months and years names both ends in full.
    tz = cfg.zone()
    assert rg.range_words(*rg.day_window(date(2026, 10, 23), tz)[:1], rg.day_window(date(2026, 10, 30), tz)[1],
                          tz) == "23 to 30 Oct"
    assert rg.range_words(rg.day_window(date(2026, 10, 28), tz)[0], rg.day_window(date(2026, 11, 3), tz)[1],
                          tz) == "28 Oct to 3 Nov"
    assert rg.range_words(rg.day_window(date(2025, 12, 30), tz)[0], rg.day_window(date(2026, 1, 2), tz)[1],
                          tz) == "30 Dec 2025 to 2 Jan 2026"


@pytest.mark.parametrize(("span", "why"), [
    ({"from": "2026-09-10", "to": "2026-09-09"}, "ends before it begins"),
    ({"from": "2026-09-10T12:00", "to": "2026-09-10T12:00"}, "ends before it begins"),
    ({"from": "2026-06-01", "to": "2026-09-10"}, "longer than 92 days"),
    ({"from": "2026-09-10"}, "from and to are given together"),
    ({"to": "2026-09-10"}, "from and to are given together"),
    ({"from": "yesterday", "to": "2026-09-10"}, "from: a date"),
    ({"from": "2026-09-10", "to": "2026-09-19"}, "not 24 h old"),
])
def test_a_range_that_cannot_be_drawn_is_refused_in_a_sentence(site, span, why) -> None:
    cfg, state = site
    with pytest.raises(rg.RoleGroupError, match=why):
        rg.resolve_data({**_params(cfg, "level"), **span}, state_dir=state)


def test_the_delay_is_asked_of_the_range_s_end_and_92_days_are_allowed(site) -> None:
    cfg, state = site
    # NOW is the 20th at 00:00 UTC: the 18th ended at 06:00 UTC on the 19th, which is not 24 h ago.
    with pytest.raises(rg.RoleGroupError, match="not 24 h old"):
        rg.resolve_data({**_params(cfg, "level"), "from": "2026-09-09", "to": "2026-09-18"}, state_dir=state)
    got = rg.resolve_data({**_params(cfg, "level"), "from": "2026-06-12", "to": "2026-09-11"}, state_dir=state)
    assert len(got["series"][0]["x"]) <= rg.MAX_POINTS


def test_the_replay_spans_the_range_and_its_readout_names_each_day(site) -> None:
    cfg, state = site
    span = {"from": "2026-09-09", "to": "2026-09-10"}
    params = {**_params(cfg, "level"), **span}
    whole = rg.resolve_data(params, state_dir=state)
    half = rg.resolve_data({**params, "at": rg.FRAMES // 2 - 1}, state_dir=state)
    assert half["x_range"] == whole["x_range"]
    assert {x[:10] for x in half["series"][0]["x"]} == {"2026-09-09"}, "half way through two days is the first"
    assert len(half["series"][0]["x"]) * 2 == len(whole["series"][0]["x"])
    labels = whole["controls"]["replay"]["options"]
    assert labels[0] == "09 Sep 01:00" and labels[rg.FRAMES // 2 - 1] == "10 Sep 00:00" and len(labels) == rg.FRAMES
    assert whole["controls"]["replay"]["label"] == "Replay 9 to 10 Sep"
    spec = _graph(rg.build_group(cfg), "level")["spec"]
    drawn = render_spec(spec, state={"replay": 3}, width=700, resolve=lambda d, data, st: rg.resolve_data(
        {**data["verb"]["params"], **st.params, **span}, state_dir=state))
    (play,) = drawn.controls
    assert play["value"] == 3 and play["label"] == "Replay 9 to 10 Sep"
    assert [o["label"] for o in play["options"]] == labels and play["options"][3]["value"] == 3
    # One day keeps the clock the document declared.
    (day_play,) = render_spec(spec, width=700, resolve=rg.resolver(state)).controls
    assert day_play["options"][0]["label"] == "00:30" and day_play["label"] == "Replay the day"


def test_a_group_can_be_built_for_a_range(site) -> None:
    cfg, state = site
    group = rg.build_group(cfg, start="2026-09-09", end="2026-09-10")
    assert group["from"] == "2026-09-09" and group["to"] == "2026-09-10"
    for g in group["graphs"]:
        p = g["spec"]["data"]["verb"]["params"]
        assert (p["from"], p["to"]) == ("2026-09-09", "2026-09-10") and us.validate(g["spec"]) == []
    with pytest.raises(rg.RoleGroupError, match="ends before it begins"):
        rg.build_group(cfg, start="2026-09-10", end="2026-09-09")
    assert "from" not in rg.build_group(cfg)


class NoCredential:
    """A source whose every read needs a credential this process does not have."""

    WHY = "the secret store needs a token: set EXAMPLE_STORE_TOKEN for this process"
    reads = 0

    def read(self, feed, channel, start, end, step):  # noqa: ANN001
        type(self).reads += 1
        raise ks.SourceError(self.WHY)

    def unit(self, feed, channel):  # noqa: ANN001
        raise ks.SourceError(self.WHY)

    def lineage(self):
        return "gold.signals on the node, through its data door"

    def carries_quality(self):
        return True


@pytest.fixture
def no_credential(site, tmp_path, monkeypatch):
    """The registered site of ``site``, on a process whose source cannot be read at all."""
    _, state = site
    NoCredential.reads = 0
    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, *, base=None: NoCredential())
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: tmp_path / "fresh")
    rg.clear_cache()
    return tmp_path / "fresh"


def test_registering_needs_no_secret_store_and_no_source_read(no_credential, tmp_path, capsys) -> None:
    from axiom.extensions.builtins.charts import cli

    state = no_credential
    code = cli.main(["role-group", "--config", str(tmp_path / "site.toml"), "--dry-run"])
    said = capsys.readouterr()
    assert code == 0, said.err
    assert "dry run: nothing registered" in said.out and "read when the page asks" in said.out
    assert NoCredential.reads == 0 and rg.registered_all(state) == []
    code = cli.main(["role-group", "--config", str(tmp_path / "site.toml"), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["registered"] is True and NoCredential.reads == 0
    assert out["charts"][0] == "level" and out["omitted"] == ["unmapped"] and "days" not in out
    assert [c.site for c in rg.registered_all(state)] == ["site-a"]


def test_a_template_or_role_map_that_is_wrong_is_refused_without_a_source(no_credential, tmp_path, capsys) -> None:
    from axiom.extensions.builtins.charts import cli

    (tmp_path / "bad.toml").write_text(SITE.replace('template = "loop-day"', 'template = "no-such-template"'))
    assert cli.main(["role-group", "--config", str(tmp_path / "bad.toml"), "--dry-run"]) == 1
    assert "no-such-template" in capsys.readouterr().err
    (tmp_path / "none.toml").write_text(SITE.split("[roles]")[0] + '[roles]\nother = ["loop:X"]\n')
    assert cli.main(["role-group", "--config", str(tmp_path / "none.toml"), "--dry-run"]) == 1
    assert "maps none of the roles" in capsys.readouterr().err
    assert NoCredential.reads == 0


def test_check_source_reads_and_says_plainly_what_the_missing_credential_is(no_credential, tmp_path, capsys) -> None:
    from axiom.extensions.builtins.charts import cli

    state = no_credential
    code = cli.main(["role-group", "--config", str(tmp_path / "site.toml"), "--check-source"])
    said = capsys.readouterr()
    assert code == 1 and NoCredential.reads == 1
    assert "EXAMPLE_STORE_TOKEN" in said.err and "Traceback" not in said.err + said.out
    # The registration does not depend on the read: it is written, and the message says so.
    assert "registered" in said.err and [c.site for c in rg.registered_all(state)] == ["site-a"]


def test_check_source_on_a_readable_source_says_the_days(site, tmp_path, monkeypatch, capsys) -> None:
    from axiom.extensions.builtins.charts import cli

    _, state = site
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: state)
    code = cli.main(["role-group", "--config", str(tmp_path / "site.toml"), "--check-source", "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["days"] == [QUIET.isoformat(), DAY.isoformat()] and out["day"] == DAY.isoformat()


def test_a_door_s_key_that_cannot_be_read_is_a_source_error_naming_the_cause(monkeypatch) -> None:
    from axiom.extensions.builtins.scidisplay import node_figure_source as nfs

    def _no_token(ref, **_):  # noqa: ANN001, ANN003, ANN202
        raise ValueError("the store requires a token in config or EXAMPLE_STORE_TOKEN env")

    monkeypatch.setattr(nfs, "key_from_vault", _no_token)
    src = ks.open_source({"door": "http://127.0.0.1:9", "key_ref": "nodes/a/data-key"}, "site-a")
    with pytest.raises(ks.SourceError, match="EXAMPLE_STORE_TOKEN") as caught:
        src.figure_source.door._bearer()
    assert "nodes/a/data-key" in str(caught.value) and "secret store" in str(caught.value)


def test_every_role_group_in_a_directory_is_registered_in_one_call(no_credential, tmp_path, capsys) -> None:
    from axiom.extensions.builtins.charts import cli

    state = no_credential
    folder = tmp_path / "charts"
    folder.mkdir()
    (folder / "a.toml").write_text(SITE)
    (folder / "b.toml").write_text(SITE.replace('site = "site-a"', 'site = "site-b"').replace("Site A", "Site B"))
    (folder / "not-a-group.toml").write_text('[kinds_group]\nsite = "site-a"\n')
    code = cli.main(["role-group", "--config-dir", str(folder), "--json"])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and NoCredential.reads == 0
    assert [(g["file"], g["site"], g["registered"]) for g in out["groups"]] == [
        ("a.toml", "site-a", True), ("b.toml", "site-b", True)]
    assert out["skipped"] == ["not-a-group.toml"] and out["failed"] == []
    assert sorted(c.site for c in rg.registered_all(state)) == ["site-a", "site-b"]
    # One file that is wrong is named and fails the call; the others are still registered.
    (folder / "c.toml").write_text(SITE.replace('template = "loop-day"', 'template = "no-such-template"'))
    code = cli.main(["role-group", "--config-dir", str(folder)])
    said = capsys.readouterr()
    assert code == 1 and "c.toml" in said.err and "no-such-template" in said.err
    assert "a.toml" in said.out and "b.toml" in said.out
    assert cli.main(["role-group", "--config-dir", str(tmp_path / "nowhere")]) == 1
    assert "nowhere" in capsys.readouterr().err


def test_a_kit_snapshot_is_a_gold_source(tmp_path) -> None:
    folder = tmp_path / "data" / "snapshots"
    folder.mkdir(parents=True)
    t0 = datetime(2026, 9, 10, tzinfo=UTC)
    rows = [{"site": "site-a", "feed": "loop", "channel": "T1", "unit": "degC",
             "ts": (t0 + timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%SZ"), "value": float(i)} for i in range(30)]
    (folder / "one.json").write_text(json.dumps({"id": "one", "site": "site-a", "rows": rows}))
    (folder / "other.json").write_text(json.dumps({"id": "other", "site": "site-b", "rows": rows}))
    src = ks.open_source({"kit": str(tmp_path)}, "site-a")
    got = src.read("loop", "T1", t0, t0 + timedelta(minutes=30), 600)
    assert [v for _, v, _ in got] == [4.5, 14.5, 24.5] and src.unit("loop", "T1") == "degC"
    assert "kit snapshot" in src.lineage() and not src.carries_quality()


def test_a_site_map_without_a_gold_source_is_refused() -> None:
    with pytest.raises(rg.RoleGroupError, match="sources.day"):
        rg.RoleGroupConfig.from_mapping({"role_group": {"template": "loop-day", "site": "s"}, "roles": {}})


def test_the_value_axis_is_the_whole_day_s_at_every_replay_moment(site) -> None:
    cfg, state = site
    level = _graph(rg.build_group(cfg), "level")["spec"]
    params = level["data"]["verb"]["params"]
    whole = rg.resolve_data(params, state_dir=state)
    assert whole["y_range"], "the source says the range its whole stretch spans"
    scales = set()
    for at in (None, 3, 15, 30, rg.FRAMES - 1):
        got = rg.resolve_data({**params, **({} if at is None else {"at": at})}, state_dir=state)
        assert got["y_range"] == whole["y_range"]
        drawn = render_spec(level, state={} if at is None else {"replay": at}, width=600, resolve=rg.resolver(state))
        rows = drawn.readout["series"]
        if rows and rows[0].get("scale"):
            scales.add((rows[0]["scale"]["lo"], rows[0]["scale"]["hi"]))
    assert len(scales) == 1, scales


# ---------------------------------------------------------------------------
# The day a group opens on: the latest day with activity, when the template says what that is.
# ---------------------------------------------------------------------------

IDLE = date(2026, 9, 12)
ACTIVE_RULE = '\n[template.active_day]\nrole = "level"\nabove = 50\n'


@pytest.fixture
def idle_after(site, tmp_path, monkeypatch):
    """The site of ``site`` with one more day, after DAY, that has readings and no level; the
    reads of the source are counted."""
    was = FakeGold._value
    reads: list[str] = []

    def _value(self, channel, t):  # noqa: ANN001, ANN202
        if datetime.fromtimestamp(t - self.OFFSET, UTC).date() == IDLE:
            return {"LEVEL": 0.0, "EST": 0.0, "POS_A": 300.0, "POS_B": 320.0, "T1": 20.0, "T2": 21.0}[channel]
        return was(self, channel, t)

    read = FakeGold.read

    def _read(self, feed, channel, start, end, step):  # noqa: ANN001, ANN202
        reads.append(channel)
        return read(self, feed, channel, start, end, step)

    monkeypatch.setattr(FakeGold, "_value", _value)
    monkeypatch.setattr(FakeGold, "read", _read)

    def _with(rule: str = "", head: str = ""):  # noqa: ANN202
        (tmp_path / "extensions" / "loops" / "charts" / "templates" / "loop-day.toml").write_text(TEMPLATE + rule)
        (tmp_path / "site.toml").write_text(SITE + head)
        rg.clear_cache()
        cfg = rg.RoleGroupConfig.load(tmp_path / "site.toml")
        rg.register(cfg, tmp_path / "state")
        return rg.registered("site-a", "loop-day", tmp_path / "state")

    return _with, reads


def test_a_group_opens_on_the_latest_day_with_activity_and_marks_each_day(idle_after) -> None:
    make, _ = idle_after
    group = rg.build_group(make(ACTIVE_RULE))
    assert [(d["date"], d["active"]) for d in group["days"]] == [
        (QUIET.isoformat(), False), (DAY.isoformat(), True), (IDLE.isoformat(), False)]
    assert group["default_day"] == group["day"] == DAY.isoformat()
    assert _graph(group, "level")["spec"]["data"]["verb"]["params"]["day"] == DAY.isoformat()


def test_without_a_rule_a_group_opens_on_the_latest_day_with_readings_and_marks_none(idle_after) -> None:
    make, _ = idle_after
    group = rg.build_group(make())
    assert group["default_day"] == group["day"] == IDLE.isoformat()
    assert all("active" not in d for d in group["days"])


def test_with_no_active_day_a_group_opens_on_the_latest_day_with_readings(idle_after) -> None:
    make, _ = idle_after
    group = rg.build_group(make('\n[template.active_day]\nrole = "level"\nabove = 500\n'))
    assert [d["active"] for d in group["days"]] == [False, False, False]
    assert group["default_day"] == group["day"] == IDLE.isoformat()


def test_a_day_is_active_only_when_the_reading_stays_above_for_as_long_as_the_rule_says(idle_after) -> None:
    make, _ = idle_after
    # On DAY the level passes 50 at 07:00 and falls at 12:00: five hours above.
    rule = '\n[template.active_day]\nrole = "level"\nabove = 50\nfor_at_least = "{}"\n'
    assert rg.build_group(make(rule.format("4h")))["default_day"] == DAY.isoformat()
    assert rg.build_group(make(rule.format("6h")))["default_day"] == IDLE.isoformat()
    assert rg.build_group(make(rule.format("90m")))["default_day"] == DAY.isoformat()


def test_a_site_states_its_own_rule_and_it_is_kept_when_registered(idle_after) -> None:
    make, _ = idle_after
    cfg = make(ACTIVE_RULE, '\n[role_group.active_day]\nrole = "position"\nabove = 1000\n')
    assert cfg.active_day == {"role": "position", "above": 1000.0}
    assert rg.build_group(cfg)["default_day"] == IDLE.isoformat()
    cfg = make("", '\n[role_group.active_day]\nrole = "level"\nabove = 50\n')
    assert rg.build_group(cfg)["default_day"] == DAY.isoformat()


def test_the_days_and_their_activity_are_read_once_and_kept(idle_after) -> None:
    make, reads = idle_after
    cfg = make(ACTIVE_RULE)
    reads.clear()
    rg.build_group(cfg)
    rg.build_group(cfg)
    rg.available_days(cfg, rg.find_template("loop-day"))
    # The rule's role is the day role here: one read answers both, once.
    assert reads == ["LEVEL"]


def test_a_day_pinned_by_the_site_still_wins(idle_after) -> None:
    from dataclasses import replace

    make, _ = idle_after
    group = rg.build_group(replace(make(ACTIVE_RULE), day=QUIET))
    assert group["day"] == group["default_day"] == QUIET.isoformat()


def test_an_asked_day_is_drawn_and_the_default_is_still_said(idle_after) -> None:
    make, _ = idle_after
    group = rg.build_group(make(ACTIVE_RULE), day=IDLE)
    assert (group["day"], group["default_day"]) == (IDLE.isoformat(), DAY.isoformat())


@pytest.mark.parametrize(("rule", "why"), [
    ('above = 5', "role"),
    ('role = "level"', "above"),
    ('role = "level"\nabove = "high"', "above"),
    ('role = "level"\nabove = 5\nfor_at_least = "a while"', "for_at_least"),
])
def test_a_rule_that_cannot_be_read_is_refused_in_a_sentence(idle_after, rule, why) -> None:
    make, _ = idle_after
    with pytest.raises(rg.RoleGroupError, match=why):
        rg.build_group(make(f"\n[template.active_day]\n{rule}\n"))


def test_a_rule_on_a_role_the_site_does_not_map_marks_no_day(idle_after) -> None:
    make, _ = idle_after
    group = rg.build_group(make('\n[template.active_day]\nrole = "pressure"\nabove = 1\n'))
    assert group["default_day"] == IDLE.isoformat()
    assert all("active" not in d for d in group["days"])


# ---------------------------------------------------------------------------
# A chart the site cannot fill yet keeps its place, when the template asks; a chart's size.
# ---------------------------------------------------------------------------

NEEDS = "Needs the flow model's predictions. They are not in the data this site serves yet."
SLOTS = TEMPLATE.replace('day_picker = true', 'day_picker = true\nunmapped = "placeholder"') + textwrap.dedent(
    f"""
    [[chart]]
    id = "predicted"
    title = "Predicted pressure"
    subtitle = "from the flow model"
    kind = "scatter"
    recipe = "placeholder"
    roles = ["pressure"]
    needs = "{NEEDS}"
    span = "full"
    rows = 2
    """
)


@pytest.fixture
def slots(site, tmp_path):
    def _with(template: str = SLOTS):  # noqa: ANN202
        (tmp_path / "extensions" / "loops" / "charts" / "templates" / "loop-day.toml").write_text(template)
        rg.clear_cache()
        return site[0], site[1]

    return _with


def test_by_default_a_chart_the_site_does_not_map_is_still_left_out(site) -> None:
    cfg, _ = site
    group = rg.build_group(cfg)
    assert [o["chart"] for o in group["omitted"]] == ["unmapped"]
    assert not any(g.get("placeholder") for g in group["graphs"])


def test_a_template_can_keep_an_unmapped_chart_s_place_as_a_placeholder(slots) -> None:
    cfg, _ = slots()
    group = rg.build_group(cfg)
    assert group["omitted"] == []
    ids = [g["spec"]["id"].rsplit("-site-a-", 1)[1] for g in group["graphs"]]
    assert ids[-2:] == ["unmapped", "predicted"] and ids[0] == "level"  # its place in the template's order
    slot = _graph(group, "predicted")
    assert slot["placeholder"] is True and slot["kind"] == "scatter" and slot["name"] == "Predicted pressure"
    assert slot["spec"]["subtitle"] == "from the flow model"
    assert "controls" not in slot["spec"]
    assert not any(g.get("placeholder") for g in group["graphs"][:-2])
    assert all("placeholder" not in g for g in group["graphs"][:-2])


def test_a_group_s_chart_count_is_the_charts_it_draws_not_the_places_it_keeps(slots) -> None:
    cfg, state = slots()
    listed = next(g for g in prebuilt.listing(state) if g["id"] == "loop-day-site-a")
    drawn = [g for g in listed["graphs"] if not g.get("placeholder")]
    assert len(drawn) < len(listed["graphs"])  # the fixture keeps two places
    assert listed["drawn"] == len(drawn)


def test_the_cli_says_how_many_charts_a_prebuilt_group_draws(slots, monkeypatch, capsys) -> None:
    import argparse
    import json

    from axiom.extensions.builtins.charts import cli

    _, state = slots()
    listed = {"prebuilt": prebuilt.listing(state)}
    monkeypatch.setattr(cli, "invoke_capability",
                        lambda *a, **k: argparse.Namespace(ok=True, value=listed, errors=[], exit_code=0))
    group = next(g for g in listed["prebuilt"] if g["id"] == "loop-day-site-a")
    for as_json in (True, False):
        assert cli.main(["groups", *(["--json"] if as_json else [])]) == 0
        out = capsys.readouterr().out
        if as_json:
            assert next(g for g in json.loads(out) if g["id"] == "loop-day-site-a")["charts"] == group["drawn"]
        else:
            assert f"{group['drawn']} charts" in next(ln for ln in out.splitlines() if "loop-day-site-a" in ln)


def test_a_placeholder_draws_an_empty_frame_that_says_what_it_needs(slots) -> None:
    cfg, state = slots()
    group = rg.build_group(cfg)
    drawn = _draw(_graph(group, "predicted")["spec"], state)
    assert 'data-placeholder="true"' in drawn.svg and 'data-kind="scatter"' in drawn.svg
    assert "Predicted pressure" in drawn.svg and "from the flow model" in drawn.svg
    said = " ".join(re.findall(r'<tspan[^>]*class="axk-placeholder-line"[^>]*>([^<]*)</tspan>', drawn.svg))
    assert html.unescape(said) == NEEDS
    assert 'text-anchor="middle"' in drawn.svg
    assert "<path" not in drawn.svg and "<circle" not in drawn.svg
    assert drawn.controls == [] and drawn.readout is None
    assert _data(_graph(group, "predicted")["spec"], state) == {"placeholder": NEEDS}


def test_a_placeholder_without_its_own_words_names_the_roles_it_lacks(slots) -> None:
    cfg, state = slots()
    group = rg.build_group(cfg)
    # The template describes no "pressure" role, so the role is said by its name.
    assert _data(_graph(group, "unmapped")["spec"], state) == {"placeholder": "No source is mapped for: pressure"}
    described = SLOTS.replace('temperature = "a temperature"', 'temperature = "a temperature"\npressure = "the loop\'s pressure"')
    cfg, state = slots(described)
    assert _data(_graph(rg.build_group(cfg), "unmapped")["spec"], state) == {
        "placeholder": "No source is mapped for: the loop's pressure"}


def test_a_chart_drawn_with_real_data_carries_no_placeholder_mark(slots) -> None:
    cfg, state = slots()
    assert "data-placeholder" not in _draw(_graph(rg.build_group(cfg), "level")["spec"], state).svg


def test_a_chart_s_span_and_rows_are_passed_to_the_group_as_written(slots) -> None:
    cfg, _ = slots(SLOTS.replace('id = "positions"', 'id = "positions"\nspan = 2\nrows = 1'))
    group = rg.build_group(cfg)
    assert (_graph(group, "predicted")["span"], _graph(group, "predicted")["rows"]) == ("full", 2)
    assert (_graph(group, "positions")["span"], _graph(group, "positions")["rows"]) == (2, 1)
    assert "span" not in _graph(group, "level") and "rows" not in _graph(group, "level")


@pytest.mark.parametrize(("line", "why"), [
    ('span = 0', "span"), ('span = "wide"', "span"), ('span = 1.5', "span"),
    ('rows = 3', "rows"), ('rows = "2"', "rows"), ('needs = 4', "needs"),
])
def test_a_size_or_a_need_that_cannot_be_read_is_refused(slots, line, why) -> None:
    cfg, _ = slots(SLOTS.replace('id = "positions"', f'id = "positions"\n{line}'))
    with pytest.raises(rg.RoleGroupError, match=why):
        rg.build_group(cfg)


def test_a_chart_no_recipe_draws_yet_is_a_placeholder_of_any_kind_or_left_out(slots, site) -> None:
    nothing_yet = SLOTS.replace('roles = ["pressure"]\nneeds', 'roles = ["level"]\nneeds')
    cfg, state = slots(nothing_yet)
    slot = _graph(rg.build_group(cfg), "predicted")
    assert slot["placeholder"] is True and _data(slot["spec"], state) == {"placeholder": NEEDS}
    cfg, _ = slots(nothing_yet.replace('unmapped = "placeholder"', 'unmapped = "omit"'))
    assert [o["chart"] for o in rg.build_group(cfg)["omitted"]] == ["unmapped", "predicted"]


def test_unmapped_is_omit_or_placeholder(slots) -> None:
    cfg, _ = slots(SLOTS.replace('unmapped = "placeholder"', 'unmapped = "hide"'))
    with pytest.raises(rg.RoleGroupError, match="unmapped"):
        rg.build_group(cfg)


def test_an_estimate_the_site_does_not_map_is_said_under_the_measurement(slots) -> None:
    extra = textwrap.dedent(
        """
        [[chart]]
        id = "with-forecast"
        title = "Level and its forecast"
        roles = ["level"]
        estimates = ["level_forecast"]
        """
    )
    described = SLOTS.replace('temperature = "a temperature"', 'temperature = "a temperature"\nlevel_forecast = "forecast level"')
    cfg, state = slots(described + extra)
    group = rg.build_group(cfg)
    chart = _graph(group, "with-forecast")
    assert "placeholder" not in chart
    data = _data(chart["spec"], state)
    assert [s["name"] for s in data["series"]] == ["Level"]
    assert "forecast level: no source mapped" in data["notes"]
    # A chart whose estimate is mapped says nothing of the kind.
    assert not any("no source mapped" in n for n in _data(_graph(group, "estimate")["spec"], state)["notes"])


# ---------------------------------------------------------------------------
# Nothing is shaded that the site did not declare a range for.
# ---------------------------------------------------------------------------


def test_an_estimate_with_no_sigma_is_a_line_and_one_with_sigma_has_one_named_band(site, tmp_path, monkeypatch) -> None:
    """Seen live: a model beside its measurement drew a filled block between the two lines, on
    charts whose site declared no uncertainty. A band is a declared sigma, and is named."""
    cfg, state = site
    spec = _graph(rg.build_group(cfg), "estimate")["spec"]
    plain = _draw(spec, state)
    assert re.findall(r"<polygon\b", plain.svg) == []
    assert not any("band" in s for s in plain.readout["series"])

    class WithSigma(FakeGold):
        def _value(self, channel, t):  # noqa: ANN001
            return 2.0 if channel == "EST_SIGMA" else super()._value(channel, t)

    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, *, base=None: WithSigma())
    rg.clear_cache()
    (tmp_path / "sigma.toml").write_text(SITE.replace(
        'level_estimate = [ { ref = "model:EST", label = "Level estimate" } ]',
        'level_estimate = [ { ref = "model:EST", label = "Level estimate", sigma = "model:EST_SIGMA" } ]'))
    banded = rg.RoleGroupConfig.load(tmp_path / "sigma.toml")
    rg.register(banded, state)
    drawn = _draw(_graph(rg.build_group(banded), "estimate")["spec"], state)
    assert len(re.findall(r"<polygon\b", drawn.svg)) == 1 and 'class="axk-band"' in drawn.svg
    row = next(s for s in drawn.readout["series"] if s.get("band"))
    assert row["band_label"] == "±1σ"
    lo, hi = next(b for b in row["band"] if b[0] is not None)
    assert round(hi - lo, 3) == 4.0


# ---------------------------------------------------------------------------
# The window a day opens on: its active span, not midnight to midnight.
# ---------------------------------------------------------------------------


def _at(cfg, day, clock: str) -> str:  # noqa: ANN001
    """A site-clock time on *day* as the ISO instant the group says."""
    h, m = (int(v) for v in clock.split(":"))
    return (datetime.combine(day, datetime.min.time(), tzinfo=cfg.zone()) + timedelta(hours=h, minutes=m)).isoformat()


def _spans(group) -> dict:  # noqa: ANN001
    return {d["date"]: d.get("span") for d in group["days"]}


def test_a_day_opens_on_its_active_span_with_one_bucket_each_side(idle_after) -> None:
    """The level is above 50 from 07:00 to 12:00 site time: the window is 06:50 to 12:10."""
    make, _ = idle_after
    cfg = make(ACTIVE_RULE)
    group = rg.build_group(cfg)
    assert group["day"] == DAY.isoformat()
    assert group["window"] == {"from": _at(cfg, DAY, "06:50"), "to": _at(cfg, DAY, "12:10")}
    assert group["extent"] == {"from": _at(cfg, DAY, "00:00"), "to": _at(cfg, DAY, "24:00")}
    assert _spans(group) == {QUIET.isoformat(): None, DAY.isoformat(): group["window"], IDLE.isoformat(): None}


def test_a_margin_of_nothing_is_the_first_to_the_last_active_bucket(idle_after) -> None:
    make, _ = idle_after
    cfg = make(ACTIVE_RULE + 'margin = "0"\n')
    assert rg.build_group(cfg)["window"] == {"from": _at(cfg, DAY, "07:00"), "to": _at(cfg, DAY, "12:00")}


def test_the_span_is_rounded_outward_to_five_minutes_and_kept_inside_the_day(idle_after) -> None:
    make, _ = idle_after
    cfg = make(ACTIVE_RULE + 'margin = "7m"\n')
    assert rg.build_group(cfg)["window"] == {"from": _at(cfg, DAY, "06:50"), "to": _at(cfg, DAY, "12:10")}
    cfg = make(ACTIVE_RULE + 'margin = "8h"\n')
    assert rg.build_group(cfg)["window"] == {"from": _at(cfg, DAY, "00:00"), "to": _at(cfg, DAY, "20:00")}


def test_two_runs_in_a_day_are_one_span_from_the_first_start_to_the_last_end(idle_after, monkeypatch) -> None:
    make, _ = idle_after
    was = FakeGold._value

    def _value(self, channel, t):  # noqa: ANN001, ANN202
        local = t - self.OFFSET
        if channel == "LEVEL" and datetime.fromtimestamp(local, UTC).date() == DAY:
            h = (local % 86400) / 3600.0
            return 80.0 if 8 <= h < 9 or 15 <= h < 16.5 else 0.0
        return was(self, channel, t)

    monkeypatch.setattr(FakeGold, "_value", _value)
    cfg = make(ACTIVE_RULE)
    assert rg.build_group(cfg)["window"] == {"from": _at(cfg, DAY, "07:50"), "to": _at(cfg, DAY, "16:40")}


def test_an_idle_day_and_a_group_with_no_rule_have_no_window(idle_after) -> None:
    make, _ = idle_after
    cfg = make(ACTIVE_RULE)
    idle = rg.build_group(cfg, day=IDLE)
    assert idle["window"] is None and idle["extent"] == {"from": _at(cfg, IDLE, "00:00"), "to": _at(cfg, IDLE, "24:00")}
    plain = rg.build_group(make())
    assert plain["window"] is None and all("span" not in d for d in plain["days"])


def test_a_site_widens_the_margin_and_keeps_the_template_s_rule(idle_after) -> None:
    make, _ = idle_after
    cfg = make(ACTIVE_RULE, '\n[role_group.active_day]\nmargin = "1h"\n')
    group = rg.build_group(cfg)
    assert group["default_day"] == DAY.isoformat()
    assert group["window"] == {"from": _at(cfg, DAY, "06:00"), "to": _at(cfg, DAY, "13:00")}
    assert cfg.active_day == {"margin": "1h", "margin_s": 3600.0}  # kept when registered


def test_the_span_comes_from_the_day_list_s_own_read(idle_after) -> None:
    make, reads = idle_after
    cfg = make(ACTIVE_RULE)
    reads.clear()
    rg.build_group(cfg)
    rg.build_group(cfg, day=QUIET)
    assert reads == ["LEVEL"]


@pytest.mark.parametrize("margin", ['"soon"', "true", '"-5m"'])
def test_a_margin_that_is_not_a_duration_is_refused(idle_after, margin) -> None:
    make, _ = idle_after
    with pytest.raises(rg.RoleGroupError, match="margin"):
        rg.build_group(make(ACTIVE_RULE + f"margin = {margin}\n"))


def test_a_template_asks_for_the_divergence_between_an_estimate_and_its_measurement(site, tmp_path) -> None:
    """Off unless the chart says so: on an idle day the fill is a solid block that reads as data."""
    cfg, state = site
    assert "compare" not in (_graph(rg.build_group(cfg), "estimate")["spec"].get("encoding") or {})
    path = tmp_path / "extensions" / "loops" / "charts" / "templates" / "loop-day.toml"
    path.write_text(TEMPLATE.replace('estimates = ["level_estimate"]', 'estimates = ["level_estimate"]\ndivergence = true'))
    rg.clear_cache()
    spec = _graph(rg.build_group(cfg), "estimate")["spec"]
    assert spec["encoding"]["compare"] is True and us.validate(spec) == []
    drawn = _draw(spec, state)
    assert len(re.findall(r'<polygon class="axk-divergence"', drawn.svg)) == 1
    path.write_text(TEMPLATE.replace('estimates = ["level_estimate"]', 'estimates = ["level_estimate"]\ndivergence = "yes"'))
    rg.clear_cache()
    with pytest.raises(rg.RoleGroupError, match="divergence"):
        rg.build_group(cfg)


def test_a_window_s_value_range_is_the_window_s_not_the_whole_day_s(site) -> None:
    """A page that plays or zooms a stretch of the day sends it as from and to: the fixed value
    range is then that stretch's, so idle hours do not flatten it."""
    cfg, state = site
    base = {"site": "site-a", "template": "loop-day", "chart": "positions"}
    whole = rg.resolve_data({**base, "day": DAY.isoformat()}, state_dir=state)["y_range"]["steps"]
    assert whole[:2] == [300.0, 520.0]
    part = rg.resolve_data({**base, "from": f"{DAY}T06:00:00-06:00", "to": f"{DAY}T07:00:00-06:00"},
                           state_dir=state)
    lo, hi = part["y_range"]["steps"][:2]
    assert lo >= 300.0 and hi < 430.0
    assert part["x_range"][0].startswith(f"{DAY}T06:00") and part["x_range"][1].startswith(f"{DAY}T07:00")
