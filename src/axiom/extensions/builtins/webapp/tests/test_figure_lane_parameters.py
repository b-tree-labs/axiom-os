# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The platform figure lane takes every parameter a site's own lane took.

A site carried a second chart lane, beside the platform's, with about thirty figure
parameters to the platform's nine. The browser used one lane or the other by serving mode,
so zoom, rebasing, a second axis, a palette or a plot's name worked in one mode and not the
other. These rows port that lane's tests to the platform's lane, so the site's copy can go.

Acceptance rows:

- FP-1: ``nudge=in|out`` zooms by the platform's arithmetic; ``factor`` and ``at`` steer it.
- FP-2: ``nudge=left|right`` pans by half the window.
- FP-3: a dragged window (``exact``) is taken as given.
- FP-4: a typed window is brought inside the readings, and says so.
- FP-5: ``bucket`` sets the bucket by the spec grammar; a bucket outside it is refused.
- FP-6: ``log`` draws that unit's axis on a log scale.
- FP-7: ``secondary`` names which of the other units takes the second axis, so the
  one left out of three is the reader's choice, and is named.
- FP-8: ``rebase_to=percent`` puts every unit on one axis and says what it is measured from;
  ``base`` sets a series' base; an unknown rebase is refused by name.
- FP-9: ``hold`` with explicit extents holds those; any hold draws a sweep past the right
  edge while the axis still ends at the window.
- FP-10: ``pin`` labels a held axis at given values.
- FP-11: ``palette`` colours plots in pick order from the one registry; unknown is refused.
- FP-12: ``labels`` (and the old ``labels_given``) names this graph's plots.
- FP-13: ``title`` and ``reserve`` are taken.
- FP-14: ``fixtures`` hides channels matching the declared fixture patterns by default, says
  which, and ``include`` / ``only`` show them; hiding everything asked is refused.
- FP-15: ``accept=svg`` answers the picture itself, so a link works.
- FP-16: the old ``stream`` spelling still means ``feed``; ``feed`` wins when both are given.
- FP-17: a parameter the lane does not take is refused, naming the near miss and listing
  what it takes.
- FP-18: ``figure.svg`` is the same figure as a flattened file, carrying every figure
  parameter; an unknown format is 404.
- FP-19: ``series`` takes the site lane's ``bucket`` text and ``stream``, and refuses a
  window that ends before it begins, naming both ends.
- FP-20: ``series.csv`` names the quantity in each heading (a mean over the bucket, in its
  unit, or "unit not declared") and leaves a missing reading empty.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from axiom.extensions.builtins.scidisplay.tests import (  # noqa: E402
    test_a_figure_is_drawn_from_a_nodes_gold as gold,
)

T0 = gold.T0


def _iso(dt) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def lane(monkeypatch, tmp_path):
    from axiom.extensions.builtins.scidisplay import figure_fixtures
    from axiom.extensions.builtins.scidisplay.node_figure_source import NodeFigureSource
    from axiom.extensions.builtins.webapp import bound_web
    from axiom.extensions.builtins.webapp.api import catalog

    source = NodeFigureSource(gold.FakeDoor(), dates_cache_path=str(tmp_path / "days.json"))
    monkeypatch.setattr(bound_web, "forwarding", lambda: True)
    def forwarded(read, call, key=()):
        # The lane answered in-process, with its refusals mapped exactly as a forwarded read's.
        try:
            return {"value": call(source), "served": {}}
        except Exception as exc:
            said = bound_web.lane_refusal(exc)
            if said is None:
                raise
            raise fastapi.HTTPException(said.status, str(said)) from None

    monkeypatch.setattr(catalog, "_forwarded", forwarded)
    patterns: list[str] = []
    monkeypatch.setattr(figure_fixtures, "declared_patterns", lambda: list(patterns))

    app = fastapi.FastAPI()
    router = fastapi.APIRouter(prefix="/api/v1")
    catalog.register_catalog_routes(router)
    app.include_router(router)
    return TestClient(app), source, patterns


def _fig(client, **params):
    params.setdefault("channels", "loop:T1")
    return client.get("/api/v1/sites/site-a/figure", params=params)


def _window(body):
    return body["window"]["from"][:19], body["window"]["to"][:19]


def _reads(source):
    return [p for v, p in source.door.calls if v == "data.series"]


# FP-1
def test_zoom_is_the_servers_arithmetic(lane):
    client, _, _ = lane
    a, b = T0 + timedelta(days=2), T0 + timedelta(days=4)
    body = _fig(client, t_from=_iso(a), t_to=_iso(b), nudge="in").json()
    assert _window(body) == ((a + timedelta(hours=12)).isoformat()[:19],
                             (b - timedelta(hours=12)).isoformat()[:19])
    wide = _fig(client, t_from=_iso(a), t_to=_iso(b), nudge="in", factor=4).json()
    assert _window(wide) == ((a + timedelta(hours=18)).isoformat()[:19],
                             (b - timedelta(hours=18)).isoformat()[:19])
    anchored = _fig(client, t_from=_iso(a), t_to=_iso(b), nudge="in", at=_iso(a)).json()
    assert _window(anchored)[0] == a.isoformat()[:19]


# FP-2
def test_pan_moves_half_a_window(lane):
    client, _, _ = lane
    a, b = T0 + timedelta(days=2), T0 + timedelta(days=4)
    body = _fig(client, t_from=_iso(a), t_to=_iso(b), nudge="right").json()
    assert _window(body) == ((a + timedelta(days=1)).isoformat()[:19],
                             (b + timedelta(days=1)).isoformat()[:19])


# FP-3
def test_a_dragged_window_is_taken_as_given(lane):
    client, _, _ = lane
    a, b = T0 + timedelta(days=9, hours=20), T0 + timedelta(days=10, hours=20)
    body = _fig(client, t_from=_iso(a), t_to=_iso(b), exact="1").json()
    assert _window(body) == (a.isoformat()[:19], b.isoformat()[:19])


# FP-4
def test_a_typed_window_is_brought_inside_the_readings(lane):
    client, _, _ = lane
    a, b = T0 + timedelta(days=30), T0 + timedelta(days=31)
    body = _fig(client, t_from=_iso(a), t_to=_iso(b)).json()
    lo, hi = _window(body)
    assert hi <= (T0 + timedelta(days=10)).isoformat()[:19]
    assert body["notes"], "a moved window must say it moved"


# FP-5
def test_a_bucket_follows_the_grammar(lane):
    client, source, _ = lane
    body = _fig(client, last="1d", bucket="5m").json()
    assert body["served"]["bucket"] == "5 minutes"
    assert {p["bucket"] for p in _reads(source)} == {"5 minutes"}
    refused = _fig(client, last="1d", bucket="5 minutes")
    assert refused.status_code == 422 and "bucket" in refused.json()["detail"]


# FP-6
def test_a_unit_can_be_drawn_on_a_log_scale(lane):
    client, _, _ = lane
    body = _fig(client, channels="loop:P1", last="1d", log="kPa").json()
    assert body["log"] == ["kPa"]


# FP-7
def test_the_second_axis_is_the_one_named(lane, monkeypatch):
    client, _, _ = lane
    monkeypatch.setattr(gold, "CATALOGUE", [
        *gold.CATALOGUE, ("site-a", "loop", "F1", "L/s", 86_400, T0, T0 + timedelta(days=10))])
    three = "loop:T1,loop:P1,loop:F1"
    default = _fig(client, channels=three, last="1d").json()
    assert default["axes"] == {"leading": "degC", "secondary": "kPa"}
    named = _fig(client, channels=three, last="1d", secondary="L/s").json()
    assert named["axes"] == {"leading": "degC", "secondary": "L/s"}
    assert any("P1" in n for n in named["notes"]), "the unit left out is named"


# FP-8
def test_rebasing_puts_every_unit_on_one_axis_and_says_from_what(lane):
    client, _, _ = lane
    body = _fig(client, channels="loop:T1,loop:P1", last="1d", rebase_to="percent",
                base="T1=10").json()
    assert body["rebased"] == "percent" and body["reference"]
    assert body["rebase_bases"]["T1"] == 10.0
    refused = _fig(client, last="1d", rebase_to="ratio")
    assert refused.status_code == 422 and "ratio" in refused.json()["detail"]


# FP-9
def test_explicit_extents_are_held_and_a_sweep_draws_past_the_edge(lane):
    client, source, _ = lane
    a, b = T0 + timedelta(days=2), T0 + timedelta(days=3)
    body = _fig(client, t_from=_iso(a), t_to=_iso(b), exact="1", hold="degC:0/100").json()
    assert body["held"] == {"degC": [0.0, 100.0]}
    assert not [p for v, p in source.door.calls if v == "data.aggregate"
                and p.get("table") == "signals" and p.get("fn") in ("min", "max")], \
        "explicit extents need no record scan"
    read_to = max(p["window"]["end"] for p in _reads(source))
    assert read_to > _iso(b), "a sweep reads past the right edge"
    assert _window(body)[1] == b.isoformat()[:19], "the axis still ends at the window"


# FP-10
def test_a_held_axis_can_be_pinned(lane):
    client, _, _ = lane
    body = _fig(client, last="1d", hold="degC:0/100", pin="0:42.5").json()
    assert body["pinned"] == {"0": 42.5}


# FP-11
def test_a_palette_colours_plots_in_pick_order(lane):
    from axiom.extensions.builtins.scidisplay import palettes

    client, _, _ = lane
    body = _fig(client, channels="loop:T1,loop:T2", last="1d", palette="earth").json()
    colours = palettes.registry()["categorical"]["earth"]
    assert colours[0].lower() in body["svg"].lower() and colours[1].lower() in body["svg"].lower()
    refused = _fig(client, last="1d", palette="plaid")
    assert refused.status_code == 422 and "earth" in refused.json()["detail"]


# FP-12
def test_a_graph_may_name_its_plots(lane):
    client, _, _ = lane
    body = _fig(client, channels="loop:T1,loop:T2", last="1d", labels="loop:T1=Inlet").json()
    assert [s["name"] for s in body["readout"]["series"]] == ["Inlet", "T2"]
    old = _fig(client, channels="loop:T1", last="1d", labels_given="loop:T1=Outlet").json()
    assert [s["name"] for s in old["readout"]["series"]] == ["Outlet"]


# FP-13
def test_a_title_and_its_reserve_are_taken(lane):
    client, _, _ = lane
    response = _fig(client, last="1d", title="Loop warm-up", reserve=40)
    assert response.status_code == 200 and "Loop warm-up" in response.json()["svg"]


# FP-14
def test_fixtures_are_hidden_by_default_and_said(lane):
    client, _, patterns = lane
    patterns.append("loop:P*")
    hidden = _fig(client, channels="loop:T1,loop:P1", last="1d").json()
    assert [s["name"] for s in hidden["readout"]["series"]] == ["T1"]
    assert hidden["fixtures"] == {"shown": "exclude", "withheld": ["P1"]}
    assert any("P1" in n for n in hidden["notes"])
    shown = _fig(client, channels="loop:T1,loop:P1", last="1d", fixtures="include").json()
    assert {s["name"] for s in shown["readout"]["series"]} == {"T1", "P1"}
    only = _fig(client, channels="loop:T1,loop:P1", last="1d", fixtures="only").json()
    assert [s["name"] for s in only["readout"]["series"]] == ["P1"]
    nothing = _fig(client, channels="loop:P1", last="1d")
    assert nothing.status_code == 422 and "P1" in nothing.json()["detail"]


# FP-15
def test_the_svg_can_be_asked_for_directly(lane):
    client, _, _ = lane
    response = _fig(client, last="1d", accept="svg")
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert response.text.lstrip().startswith("<svg")


# FP-16
def test_the_old_stream_spelling_still_means_feed(lane):
    client, _, _ = lane
    assert _fig(client, channels="T1", stream="loop", last="1d").status_code == 200
    both = _fig(client, channels="T1", stream="nope", feed="loop", last="1d")
    assert both.status_code == 200


# FP-17
def test_a_parameter_the_lane_does_not_take_is_refused_by_name(lane):
    client, _, _ = lane
    response = _fig(client, last="1d", **{"from": _iso(T0)})
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert "'from'" in detail and "t_from" in detail and "palette" in detail


# FP-18
def test_a_figure_file_carries_every_figure_parameter(lane):
    client, _, _ = lane
    response = client.get("/api/v1/sites/site-a/figure.svg",
                          params={"channels": "loop:T1", "last": "1d", "title": "For the paper"})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
    assert "attachment" in response.headers["content-disposition"]
    assert "For the paper" in response.text and "var(--" not in response.text
    assert client.get("/api/v1/sites/site-a/figure.gif",
                      params={"channels": "loop:T1"}).status_code == 404


# FP-19
def test_series_takes_the_bucket_text_and_refuses_a_backwards_window(lane):
    client, _, _ = lane
    a, b = T0 + timedelta(days=2), T0 + timedelta(days=2, hours=1)
    ok = client.get("/api/v1/sites/site-a/series",
                    params={"channels": "T1", "stream": "loop", "bucket": "5m",
                            "t_from": _iso(a), "t_to": _iso(b)})
    assert ok.status_code == 200 and ok.json()["series"]
    backwards = client.get("/api/v1/sites/site-a/series",
                           params={"channels": "T1", "feed": "loop", "bucket": "5m",
                                   "t_from": _iso(b), "t_to": _iso(a)})
    assert backwards.status_code == 422
    assert _iso(a) in backwards.json()["detail"] and _iso(b) in backwards.json()["detail"]


# FP-20
def test_the_csv_heading_names_the_quantity_and_leaves_gaps_empty(lane):
    client, _, _ = lane
    a, b = T0 + timedelta(days=2), T0 + timedelta(days=2, minutes=30)
    response = client.get("/api/v1/sites/site-a/series.csv",
                          params={"channels": "loop:T1,loop:P1", "bucket": "10m",
                                  "t_from": _iso(a), "t_to": _iso(b)})
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/csv")
    head, *rows = response.text.strip().splitlines()
    assert head == ("time (first reading in each 10m bucket),T1 mean over 10m (degC),"
                    "P1 mean over 10m (kPa)")
    assert len(rows) == 3 and all(r.count(",") == 2 for r in rows)
    undeclared = client.get("/api/v1/sites/site-b/series.csv",
                            params={"channels": "daq:flow", "bucket": "10m",
                                    "t_from": _iso(T0), "t_to": _iso(T0 + timedelta(minutes=20))})
    assert "flow mean over 10m (unit not declared)" in undeclared.text.splitlines()[0]
