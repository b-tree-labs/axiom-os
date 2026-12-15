# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A role group draws a run as a study of it does: counted from its first reading.

A run that starts at seven minutes past the hour and lasts six hours is twelve half-hour
windows to the person who studied it, and thirteen to a clock. A template chart that states
``starts = "first_reading"`` has its means counted from the day's first reading; ``time_as =
"hours"`` labels the time axis in hours from there; ``panels`` stacks several readings of the
same channels on one time axis; the ``summary`` recipe is the table of each channel's first
and last window; and ``repeat`` draws one chart per channel of a role. Temp-dir fixtures only.
"""

from __future__ import annotations

import textwrap
from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.charts import role_groups as rg

from .test_role_groups import DAY, NOW, FakeGold

TEMPLATE = textwrap.dedent(
    """
    [template]
    id = "run-study"
    name = "Run study"

    [template.roles]
    temperature = "a temperature"
    room = "the room"

    [[chart]]
    id = "by-the-clock"
    title = "Temperatures"
    roles = ["temperature"]
    step_s = 1800

    [[chart]]
    id = "from-the-start"
    title = "Temperatures"
    roles = ["temperature"]
    step_s = 1800
    starts = "first_reading"
    time_as = "hours"

    [[chart]]
    id = "stacked"
    title = "Against the room"
    roles = ["temperature"]
    step_s = 1800
    starts = "first_reading"

    [[chart.panels]]
    id = "minus"
    title = "Minus the room"
    relative = { role = "room" }

    [[chart.panels]]
    id = "from-first"
    title = "Change from the first mean"
    roles = ["temperature", "room"]
    relative = "first"

    [[chart]]
    id = "table"
    title = "First and last half hour"
    recipe = "summary"
    roles = ["room", "temperature"]
    window_s = 1800
    starts = "first_reading"
    minus = { role = "room" }

    [[chart]]
    id = "each"
    title = "One temperature"
    roles = ["temperature"]
    step_s = 1800
    starts = "first_reading"
    repeat = { role = "temperature" }
    follows = { role = "room" }
    """
)

SITE = textwrap.dedent(
    """
    [role_group]
    template = "run-study"
    site = "site-a"
    label = "Site A"
    timezone = "Etc/GMT+6"
    visibility = "shown"

    [sources.day]
    fake = "day"

    [roles]
    temperature = [ "loop:T1", { ref = "loop:T2", label = "Second" } ]
    room = [ { ref = "loop:ROOM", label = "Room" } ]
    """
)

#: The run: from 10:07:30 for six hours, site time, a reading a minute.
BEGAN = 10 * 3600 + 7 * 60 + 30
LASTED = 6 * 3600


class Run(FakeGold):
    """T1 climbs a degree an hour from 20, T2 from 21, the room a tenth of a degree an hour from 19."""

    def _value(self, channel: str, t: float) -> float | None:
        local = t - self.OFFSET
        if datetime.fromtimestamp(local, UTC).date() != DAY:
            return None
        s = local % 86400 - BEGAN
        if not 0 <= s < LASTED:
            return None
        return {"T1": 20.0, "T2": 21.0, "ROOM": 19.0}[channel] + (0.1 if channel == "ROOM" else 1.0) * s / 3600

    def read(self, feed, channel, start, end, step):  # noqa: ANN001
        from axiom.extensions.builtins.charts import kinds_sources as ks

        day0 = datetime(DAY.year, DAY.month, DAY.day, tzinfo=UTC).timestamp() + self.OFFSET
        raw = [(day0 + BEGAN + 60 * k, self._value(channel, day0 + BEGAN + 60 * k), "good")
               for k in range(LASTED // 60)]
        return ks.bucket(raw, start.timestamp(), end.timestamp(), step)

    def unit(self, feed, channel):  # noqa: ANN001
        return "degC"


@pytest.fixture
def study(tmp_path, monkeypatch):
    rg.clear_cache()
    ext = tmp_path / "extensions" / "loops" / "charts" / "templates"
    ext.mkdir(parents=True)
    (ext / "run-study.toml").write_text(TEMPLATE)
    (tmp_path / "site.toml").write_text(SITE)
    monkeypatch.setattr(rg, "template_dirs", lambda: [tmp_path / "extensions"])
    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, *, base=None: Run())
    monkeypatch.setattr(rg, "_now", lambda: NOW)
    cfg = rg.RoleGroupConfig.load(tmp_path / "site.toml")
    rg.register(cfg, tmp_path / "state")
    yield cfg, tmp_path / "state"
    rg.clear_cache()


def _ask(study, chart, **more):  # noqa: ANN001
    cfg, state = study
    return rg.resolve_data({"site": cfg.site, "template": "run-study", "chart": chart, "day": DAY.isoformat(),
                            **more}, state_dir=state)


def test_by_the_clock_a_six_hour_run_is_thirteen_half_hours(study) -> None:
    got = _ask(study, "by-the-clock")
    assert len([v for v in got["series"][0]["y"] if v is not None]) == 13


def test_counted_from_its_first_reading_it_is_twelve(study) -> None:
    got = _ask(study, "from-the-start")
    t1 = got["series"][0]
    assert len(t1["y"]) == 12 and None not in t1["y"]
    # The first window is the run's first half hour: 20 rising a degree an hour, a reading a minute.
    assert t1["y"][0] == pytest.approx(20.0 + (29 / 2) / 60, abs=1e-4)
    assert t1["x"][0].startswith(f"{DAY.isoformat()}T10:07:30")
    # The axis is the run's, not the whole day's with eighteen idle hours either side.
    assert got["x_range"][0].startswith(f"{DAY.isoformat()}T10:07:30")
    assert any("first reading" in n for n in got["notes"])


def test_a_zoomed_stretch_keeps_the_runs_windows(study) -> None:
    whole = _ask(study, "from-the-start")["series"][0]
    part = _ask(study, "from-the-start", **{"from": f"{DAY.isoformat()}T12:00", "to": f"{DAY.isoformat()}T14:00"})
    xs = part["series"][0]["x"]
    assert xs and set(xs) <= set(whole["x"])  # the same windows, fewer of them
    assert dict(zip(whole["x"], whole["y"], strict=True))[xs[0]] == part["series"][0]["y"][0]


def test_time_as_hours_says_where_the_hours_count_from(study) -> None:
    got = _ask(study, "from-the-start")
    assert got["elapsed_from"].startswith(f"{DAY.isoformat()}T10:07:30")
    assert _ask(study, "by-the-clock").get("elapsed_from") is None


def test_the_axis_is_labelled_in_hours_from_the_start() -> None:
    from datetime import timedelta

    from axiom.extensions.builtins.scidisplay.chart_svg import Series, render_svg

    a = datetime(2026, 9, 10, 16, 7, 30, tzinfo=UTC)
    pts = [(a + timedelta(minutes=30 * k), 20.0 + k) for k in range(13)]
    plain = render_svg([Series(name="T", points=pts, unit="degC")])
    hours = render_svg([Series(name="T", points=pts, unit="degC")], elapsed_from=a)
    assert ">16:07<" in plain and ">16:07<" not in hours
    for label in ("0 h", "2 h", "4 h", "6 h"):
        assert f">{label}<" in hours


def test_panels_stack_readings_of_the_same_channels_on_one_time_axis(study) -> None:
    cfg, state = study
    got = _ask(study, "stacked")
    by_panel: dict[str, list[str]] = {}
    for s in got["series"]:
        by_panel.setdefault(s["panel"], []).append(s["name"])
    assert by_panel == {"minus": ["T1", "Second"], "from-first": ["T1", "Second", "Room"]}
    first = next(s for s in got["series"] if s["panel"] == "from-first" and s["name"] == "T1")
    assert first["y"][0] == 0.0 and len(first["y"]) == 12
    minus = next(s for s in got["series"] if s["panel"] == "minus" and s["name"] == "T1")
    assert minus["y"][0] == pytest.approx(1.0 + 0.9 * (29 / 2) / 60, abs=1e-4)
    # The document says the panels, stacked on one shared x axis.
    spec = next(g["spec"] for g in rg.build_group(cfg, day=DAY, state_dir=state)["graphs"]
                if g["spec"]["id"].endswith("-stacked"))
    assert spec["layout"] == {"panels": [{"id": "minus", "title": "Minus the room"},
                                         {"id": "from-first", "title": "Change from the first mean"}],
                              "columns": 1, "share_x": True}
    assert any(n.startswith("Minus the room: ") for n in got["notes"])


def test_the_stacked_chart_draws_every_panel(study) -> None:
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

    cfg, state = study
    spec = next(g["spec"] for g in rg.build_group(cfg, day=DAY, state_dir=state)["graphs"]
                if g["spec"]["id"].endswith("-stacked"))
    svg = render_spec(spec, resolve=rg.resolver(state)).svg
    assert "Minus the room" in svg and "Change from the first mean" in svg
    # One instant is one place in every panel, and the whole stack is one plot to a page: its
    # rectangle and its stretch are said once, on the chart, so a zoom or a pan moves them all.
    import re

    plots = re.findall(r'<svg [^>]*data-plot="(\S+) \S+ (\S+) \S+"[^>]*data-time="([^"]+)"', svg)
    assert len(plots) == 3  # the chart, then its two panels
    (_, width, when), inner = plots[0], plots[1:]
    assert len({(left, w) for left, w, _ in inner}) == 1 and inner[0][1] == width
    assert {t for _, _, t in inner} == {when}


def test_the_summary_is_each_channels_first_and_last_window(study) -> None:
    got = _ask(study, "table")
    table = got["table"]
    assert [c["name"] for c in table["columns"]] == ["channel", "first", "last", "change", "minus"]
    rows = {r["channel"]: r for r in table["rows"]}
    assert list(rows) == ["Room", "T1", "Second"]
    # First half hour from the first reading; last half hour up to the last reading.
    assert rows["T1"]["first"] == pytest.approx(20.0 + (29 / 2) / 60, abs=1e-4)
    assert rows["T1"]["last"] == pytest.approx(20.0 + (359 - 29 / 2) / 60, abs=1e-4)
    assert rows["T1"]["change"] == pytest.approx(rows["T1"]["last"] - rows["T1"]["first"], abs=1e-4)
    assert rows["Room"]["minus"] == 0.0
    assert rows["T1"]["minus"] == pytest.approx(1.0 + 0.9 * (359 / 2) / 60, abs=1e-4)
    assert next(c for c in table["columns"] if c["name"] == "minus")["label"] == "Mean minus Room"
    assert next(c for c in table["columns"] if c["name"] == "first")["unit"] == "degC"


def test_the_summary_is_drawn_as_a_table(study) -> None:
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

    cfg, state = study
    g = next(g for g in rg.build_group(cfg, day=DAY, state_dir=state)["graphs"] if g["spec"]["id"].endswith("-table"))
    assert g["kind"] == "table"
    svg = render_spec(g["spec"], resolve=rg.resolver(state)).svg
    assert "Mean minus Room" in svg and "Second" in svg


def test_repeat_draws_one_chart_for_each_channel_of_the_role(study) -> None:
    cfg, state = study
    graphs = [g for g in rg.build_group(cfg, day=DAY, state_dir=state)["graphs"] if "-each" in g["spec"]["id"]]
    assert [g["name"] for g in graphs] == ["T1", "Second"]
    ids = [g["spec"]["data"]["verb"]["params"]["chart"] for g in graphs]
    assert len(set(ids)) == 2
    got = _ask(study, ids[1])
    assert [s["name"] for s in got["series"]] == ["Second", "Second, had it only followed Room"]
    seen, follows = got["series"]
    assert follows["y"][0] == seen["y"][0]
    # The room rose a tenth of a degree an hour: over five and a half hours of windows, 0.55.
    assert follows["y"][-1] == pytest.approx(seen["y"][0] + 0.55, abs=1e-4)
    assert seen["y"][-1] == pytest.approx(seen["y"][0] + 5.5, abs=1e-4)


@pytest.mark.parametrize("chart, match", [
    ({"id": "c", "roles": ["x"], "starts": "noon"}, "starts"),
    ({"id": "c", "roles": ["x"], "time_as": "days"}, "time_as"),
    ({"id": "c", "roles": ["x"], "panels": [{"title": "no id"}]}, "panels"),
    ({"id": "c", "roles": ["x"], "panels": [{"id": "a"}, {"id": "a"}]}, "panels"),
    ({"id": "c", "roles": ["x"], "repeat": "x"}, "repeat"),
    ({"id": "c", "roles": ["x"], "recipe": "summary", "columns": ["median"]}, "columns"),
])
def test_a_template_that_misstates_any_of_these_is_refused_in_words(chart, match) -> None:  # noqa: ANN001
    with pytest.raises(rg.RoleGroupError, match=match):
        rg.Template.from_mapping({"template": {"id": "t"}, "chart": [chart]})
