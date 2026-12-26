# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A time chart says, on its picture, the clock its axis is on and where its hours count from.

A page that lays a zoomed stretch over the picture, or reads a moment under a pointer, has to
say that moment on the chart's own clock. It used to read the clock off the first tick's
"HH:MM", which an axis labelled in hours does not have, so the page fell back to UTC and one
chart spoke two clocks. The picture now says both, and a stack of panels says them once.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone

from axiom.extensions.builtins.charts import role_groups as rg
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
from axiom.extensions.builtins.scidisplay.chart_svg import Series, render_svg

from .test_a_role_group_draws_a_run_from_its_first_reading import study  # noqa: F401
from .test_role_groups import DAY

FIVE_BEHIND = timezone(timedelta(hours=-5))


def _root(svg: str) -> str:
    return svg[: svg.index(">")]


def _points(zone):  # noqa: ANN001, ANN202
    a = datetime(2026, 9, 10, 11, 7, 30, tzinfo=zone)
    return a, [(a + timedelta(minutes=30 * k), 20.0 + k) for k in range(13)]


def test_the_picture_says_the_clock_its_axis_is_on() -> None:
    _, pts = _points(FIVE_BEHIND)
    assert 'data-clock="-300"' in _root(render_svg([Series(name="T", points=pts, unit="degC")]))
    _, utc = _points(UTC)
    assert 'data-clock="0"' in _root(render_svg([Series(name="T", points=utc, unit="degC")]))


def test_an_axis_in_hours_says_where_they_count_from_and_still_says_its_clock() -> None:
    a, pts = _points(FIVE_BEHIND)
    root = _root(render_svg([Series(name="T", points=pts, unit="degC")], elapsed_from=a))
    assert 'data-clock="-300"' in root
    assert f'data-elapsed-from="{a.isoformat()}"' in root
    plain = _root(render_svg([Series(name="T", points=pts, unit="degC")]))
    assert "data-elapsed-from" not in plain


def test_a_stack_of_panels_says_its_clock_once_on_the_chart(study) -> None:  # noqa: F811
    cfg, state = study
    spec = next(g["spec"] for g in rg.build_group(cfg, day=DAY, state_dir=state)["graphs"]
                if g["spec"]["id"].endswith("-stacked"))
    svg = render_spec(spec, resolve=rg.resolver(state)).svg
    said = re.findall(r'<svg [^>]*data-clock="(-?\d+)"', svg)
    assert len(said) == 3 and len(set(said)) == 1  # the chart, then its two panels
    assert f'data-clock="{said[0]}"' in _root(svg)


def test_a_table_writes_its_unit_as_the_rest_of_the_page_does(study) -> None:  # noqa: F811
    cfg, state = study
    g = next(g for g in rg.build_group(cfg, day=DAY, state_dir=state)["graphs"] if g["spec"]["id"].endswith("-table"))
    svg = render_spec(g["spec"], resolve=rg.resolver(state)).svg
    assert "degC" not in svg and "°C" in svg


def test_a_run_is_found_from_the_first_channel_that_has_readings(study, monkeypatch) -> None:  # noqa: F811, ANN001
    """A chart whose first channel is silent that day still counts from the run's first reading.

    It used to look at the first channel only, so one silent channel put the whole chart on the
    whole day, with its hours counted from midnight."""
    from .test_a_role_group_draws_a_run_from_its_first_reading import Run

    class FirstSilent(Run):
        def _value(self, channel, t):  # noqa: ANN001, ANN202
            return None if channel == "T1" else super()._value(channel, t)

    cfg, state = study
    rg.clear_cache()
    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, *, base=None: FirstSilent())
    got = rg.resolve_data({"site": cfg.site, "template": "run-study", "chart": "from-the-start",
                           "day": DAY.isoformat()}, state_dir=state)
    assert got["elapsed_from"].startswith(f"{DAY.isoformat()}T10:07:30")
    assert got["x_range"][0].startswith(f"{DAY.isoformat()}T10:07:30")


def test_the_note_of_where_windows_count_from_is_on_the_charts_clock(study) -> None:  # noqa: F811
    cfg, state = study
    ask = {"site": cfg.site, "template": "run-study", "chart": "from-the-start", "day": DAY.isoformat()}
    site = rg.resolve_data(ask, state_dir=state)
    utc = rg.resolve_data({**ask, "clock": "utc"}, state_dir=state)
    assert any(n.endswith("first reading, 10:07:30") for n in site["notes"])
    # The site is six hours behind UTC: the same instant, said on the clock the axis is on.
    assert any(n.endswith("first reading, 16:07:30 UTC") for n in utc["notes"])
