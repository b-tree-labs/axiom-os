# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A chart in a chat answer carries what the shared chart card needs.

The card on the Charts page says what a stored reading is, zooms its value axis and lays event
layers over its time. A chart in a chat answer is the same card, so the node hands it the same
facts, from the same functions:

- FF-1  ``reading``: the stored interval (measured from the drawn window when nothing declares
        it, and flagged), the cadence in plain words, the derivation as the feed declares it
- FF-2  a chart that carries its own points says the same value axes as a group chart, and the
        render verb draws a requested value range for it exactly as for a group chart
- FF-3  a chat chart suggestion carries ``event_layers`` for its site and channels
- FF-4  an event carries ``details`` and a boolean ``attributes.candidate`` when its family says
- FF-5  the facts are small, carry no readings, and follow the reader's access
- FF-6  one source: the Charts page and the chat path call the same functions
- FF-7  the specs say all of it
- FF-8  the emitted names and nesting are the ones the page's typed fields read

Made-up sites and a made-up bakery only; nothing reads a developer's state or database.
"""

from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from axiom.extensions.builtins.charts import answer, block
from axiom.extensions.builtins.charts import event_families as ef
from axiom.extensions.builtins.charts import role_groups as rg
from axiom.extensions.builtins.charts import timeline_events as te
from axiom.extensions.builtins.charts.skills import render as render_verb
from axiom.extensions.builtins.scidisplay import figure_facts as fx
from axiom.extensions.builtins.scidisplay import suggest as sg
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

from .test_role_groups import DAY, FakeGold, _graph, site  # noqa: F401
from .test_timeline_events import _at, _family, _row

REPO = Path(__file__).resolve().parents[6]
T0 = datetime(2026, 9, 10, 12, tzinfo=UTC)


class Described(FakeGold):
    """A source that says what a stored reading of a channel is: its derivation as declared, and
    the instants of the stored readings in the stretch (it declares no interval)."""

    declared: dict = {}

    def reading_of(self, feed, channel, start, end, step):  # noqa: ANN001
        times = [start.timestamp() + 60 * k for k in range(int((end - start).total_seconds() // 60))]
        return {"derivation": "peak", "times": times[:500], **self.declared}


@pytest.fixture
def described(site, monkeypatch):  # noqa: F811
    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, *, base=None: Described())
    rg.clear_cache()
    return site


def _group_spec(site, chart="level", **params):  # noqa: ANN001, F811
    cfg, state = site
    spec = _graph(rg.build_group(cfg), chart)["spec"]
    verb = spec["data"]["verb"]
    return {**spec, "data": {"verb": {**verb, "params": {**verb["params"], "day": DAY.isoformat(), **params}}}}, state


def _series_read(channel="LEVEL", n=30, bucket="1 minute", per_point=1, derivation=("peak",), site_id="site-a",
                 unit="percent"):
    """One ``data.series`` tool result as the chat loop keeps it: (tool, args, envelope)."""
    points = [{"t": (T0 + timedelta(minutes=k)).isoformat(), "value": float(k)} for k in range(n)]
    comp = {"unit": {unit: n * per_point}}
    if derivation:
        comp["derivation"] = {d: n * per_point // len(derivation) for d in derivation}
    env = {"data": {"table": "readings", "column": "value", "bucket": bucket, "fn": "mean", "series": points},
           "provenance": {"source": "gold.readings", "method": "mean(value) by 1 minute", "composition": comp},
           "unit": {"value": unit}}
    return ("data__series", {"site": site_id, "channel": channel, "feed": "loop"}, env)


def _axes(svg: str) -> list[dict]:
    said = re.search(r'data-y-axes="([^"]*)"', svg)
    assert said, "the figure says its value axes on its root"
    return json.loads(html.unescape(said.group(1)))


# ---------------------------------------------------------------------------
# FF-1: what a reading is.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("FF-1")
def test_a_group_chart_says_what_a_stored_reading_is(described) -> None:
    spec, state = _group_spec(described)
    drawn = render_spec(spec, width=700, resolve=rg.resolver(state)).as_dict()
    # The source declared no interval, so it is measured from the drawn stretch and says so.
    assert drawn["reading"] == {"interval_s": 60, "measured": True, "cadence": "1 reading a minute",
                                "derivation": "peak"}


@pytest.mark.acceptance("FF-1")
def test_a_declared_interval_is_not_flagged_as_measured(described, monkeypatch) -> None:
    monkeypatch.setattr(Described, "declared", {"interval_s": 0.1})
    spec, state = _group_spec(described)
    reading = render_spec(spec, width=700, resolve=rg.resolver(state)).as_dict()["reading"]
    assert reading == {"interval_s": 0.1, "cadence": "10 readings a second", "derivation": "peak"}


@pytest.mark.acceptance("FF-1")
def test_the_chat_chart_says_the_same_reading_as_the_charts_page(described) -> None:
    spec, state = _group_spec(described)
    page = render_spec(spec, width=700, resolve=rg.resolver(state)).as_dict()["reading"]
    blk = answer.block_for_turn("how did the level change", [_series_read()], state_dir=state)
    first = blk["suggestions"][0]
    assert first["reading"] == page
    # Drawn again by the render verb (another kind, a zoom): the document still says it.
    again = render_verb({"spec": sg.spec_of(blk, first["id"])}).value
    assert again["reading"] == page


@pytest.mark.acceptance("FF-1")
def test_channels_that_differ_are_said_one_by_one() -> None:
    got = fx.reading_facts([
        {"name": "a", "interval_s": 60, "derivation": "peak"},
        {"name": "b", "times": [0, 1, 2, 3], "derivation": "mean"},
    ])
    assert got == {"channels": [
        {"name": "a", "interval_s": 60, "cadence": "1 reading a minute", "derivation": "peak"},
        {"name": "b", "interval_s": 1, "measured": True, "cadence": "1 reading a second", "derivation": "mean"},
    ]}


@pytest.mark.acceptance("FF-1")
@pytest.mark.parametrize(("interval", "words"), [
    (1, "1 reading a second"), (0.05, "20 readings a second"), (60, "1 reading a minute"),
    (300, "1 reading every 5 minutes"), (3600, "1 reading an hour"), (86400, "1 reading a day"),
    (90, "1 reading every 90 seconds"), (2.5, "1 reading every 2.5 seconds"), (59.98, "1 reading a minute"),
])
def test_a_cadence_is_said_in_plain_words(interval, words) -> None:
    assert fx.cadence_words(interval) == words


@pytest.mark.acceptance("FF-1")
def test_nothing_is_guessed(described) -> None:
    # Points that are each several stored readings: the gap between points is not the cadence.
    means = fx.reading_facts([{"name": "a", "times": [0, 300, 600], "bucket_s": 300}])
    assert means is None
    # ... unless how many readings each point holds is known: five a point, one a minute.
    counted = fx.reading_facts([{"name": "a", "bucket_s": 300, "per_bucket": [2, 5, 5, 5, 1]}])
    assert counted == {"interval_s": 60, "measured": True, "cadence": "1 reading a minute"}
    # Two derivations in one read cannot be told apart by channel: none is said.
    mixed = answer.block_for_turn("how did it change", [_series_read(derivation=("peak", "mean"))])
    assert "derivation" not in mixed["suggestions"][0]["reading"]
    # A computed value (a day's total) and a grouped aggregate draw no stored readings.
    spec, state = _group_spec(described, "total")
    assert "reading" not in render_spec(spec, width=700, resolve=rg.resolver(state)).as_dict()
    agg = ("data__aggregate", {"site": "site-a"}, {"data": {"fn": "mean", "group_by": ["feed"], "groups": [
        {"feed": "a", "value": 1.0}, {"feed": "b", "value": 2.0}, {"feed": "c", "value": 3.0}]},
        "provenance": {"composition": {"derivation": {"peak": 9}}}})
    got = answer.block_for_turn("mean by feed", [agg])
    assert got is None or all("reading" not in s for s in got["suggestions"])


class _Door:
    """A node's data door that counts readings: five a five-minute stretch, labelled ``peak``."""

    def __init__(self, labelled: bool = True) -> None:
        self.labelled, self.asked = labelled, []

    def query(self, verb, params):  # noqa: ANN001
        self.asked.append((verb, dict(params)))
        if params.get("group_by") and not self.labelled:
            raise LookupError("no column 'derivation'")
        points = [{"t": f"2026-09-10T12:{5 * k:02d}:00Z", "value": n} for k, n in enumerate([2, 5, 5, 5, 3])]
        series = [{"key": {"derivation": "peak"}, "points": points}] if params.get("group_by") else points
        return {"data": {"series": series}}


@pytest.mark.acceptance("FF-1")
@pytest.mark.parametrize("labelled", [True, False])
def test_a_nodes_gold_says_what_a_reading_is_from_one_counted_read(labelled, monkeypatch) -> None:
    from axiom.extensions.builtins.charts import kinds_sources as ks

    monkeypatch.setattr(ks, "_readings", {})
    door = _Door(labelled)
    from axiom.extensions.builtins.scidisplay.node_figure_source import NodeFigureSource

    source = ks.DoorSource(figure_source=NodeFigureSource(door), site="site-a")
    got = source.reading_of("loop", "LEVEL", T0, T0 + timedelta(minutes=25), 300)
    said = fx.reading_facts([{"name": "Level", **got}])
    want = {"interval_s": 60, "measured": True, "cadence": "1 reading a minute"}
    assert said == ({**want, "derivation": "peak"} if labelled else want)
    assert all(verb == "data.series" and p["fn"] == "count" for verb, p in door.asked), "a gold verb, counted"
    # Kept: the next chart of the same channel asks the node nothing.
    asked = len(door.asked)
    assert source.reading_of("loop", "LEVEL", T0, T0 + timedelta(minutes=25), 300) == got
    assert len(door.asked) == asked


# ---------------------------------------------------------------------------
# FF-2: the value axes of a chart that carries its own points.
# ---------------------------------------------------------------------------


def _both_ways(site, value_range=None):  # noqa: ANN001, F811
    """The level chart drawn as the group draws it, and the same series written into a document."""
    spec, state = _group_spec(site)
    data = rg.resolve_data(spec["data"]["verb"]["params"], state_dir=state)
    from axiom.extensions.builtins.scidisplay import unified_spec as us

    inline = {**spec, "data": {"series": [{k: v for k, v in s.items() if k in us.SERIES_KEYS}
                                          for s in data["series"]]}}
    as_group = render_spec(spec, width=700, resolve=rg.resolver(state), value_range=value_range)
    as_inline = render_spec(inline, width=700, value_range=value_range)
    return as_group, as_inline


@pytest.mark.acceptance("FF-2")
def test_an_inline_chart_says_the_same_value_axes_as_a_group_chart(site) -> None:  # noqa: F811
    as_group, as_inline = _both_ways(site)
    assert _axes(as_inline.svg) == _axes(as_group.svg)
    assert as_inline.as_dict()["value_axes"] == as_group.as_dict()["value_axes"]
    axis = as_inline.as_dict()["value_axes"][0]
    # By unit: what the axis spans, what the data spans, and whether a log axis could draw it.
    assert axis["unit"] == "percent" and axis["kind"] in ("linear", "log")
    assert axis["data"] == [0.0, 100.0] and axis["log"] is False
    # The level reaches zero, so a log axis cannot draw all of it and the page can say so.
    assert axis["high"] >= axis["data"][1]


@pytest.mark.acceptance("FF-2")
def test_a_requested_value_range_is_drawn_the_same_both_ways(site) -> None:  # noqa: F811
    as_group, as_inline = _both_ways(site, value_range={"percent": [20, 60]})
    for drawn in (as_group, as_inline):
        axis = drawn.as_dict()["value_axes"][0]
        assert (axis["low"], axis["high"]) == (20.0, 60.0), "no margin is added to a range somebody chose"
        assert any("Value axis zoomed to 20 to 60 percent" in n for n in drawn.notes)
    assert as_inline.as_dict()["value_axes"] == as_group.as_dict()["value_axes"]
    # The plot itself: the same marks in the same place (the group adds its own day line).
    marks = lambda svg: re.findall(r'<(?:path|polyline)[^>]*\sd(?:ata-series)?="[^"]*"[^>]*>', svg)  # noqa: E731
    assert marks(as_inline.svg) == marks(as_group.svg) and marks(as_inline.svg)


@pytest.mark.acceptance("FF-2")
def test_the_render_verb_and_route_take_a_value_range_for_a_chat_chart() -> None:
    blk = answer.block_for_turn("how did the level change", [_series_read()])
    spec = sg.spec_of(blk, blk["suggestions"][0]["id"])
    got = render_verb({"spec": spec, "value_range": {"percent": [5, 10]}}).value
    assert [(a["low"], a["high"]) for a in got["value_axes"]] == [(5.0, 10.0)]
    # Reset: no range asked for is the axis as the data has it.
    whole = render_verb({"spec": spec}).value["value_axes"][0]
    assert whole["low"] < 5 and whole["high"] > 10
    # A range that cannot be an axis is said and not applied, as on a group chart.
    bad = render_verb({"spec": spec, "value_range": {"percent": [10, 5]}}).value
    assert any(n.startswith("Value range not applied") for n in bad["notes"])
    assert bad["value_axes"] == render_verb({"spec": spec}).value["value_axes"]
    from axiom.extensions.builtins.charts import api

    assert "value_range" in api.render_fields(), "POST /charts/render takes value_range"


# ---------------------------------------------------------------------------
# FF-3: event layers on a chat chart suggestion.
# ---------------------------------------------------------------------------

SITE_WITH_LAYERS = """
[[timeline_events.families]]
id = "site-a.shifts"
title = "Shifts"
source = "site-a.shift_events"
[timeline_events.families.roles]
baking = "steady"
oven_trip = "fault"

[[timeline_events.families]]
id = "site-a.deliveries"
title = "Deliveries"
source = "site-a.deliveries"
[timeline_events.families.scope]
feeds = ["dock"]
[timeline_events.families.roles]
loading = "notable"

[[timeline_events.families]]
id = "site-a.secret"
title = "Held back"
source = "site-a.secret_events"
visibility = "hidden"
"""


@pytest.fixture
def layered(site, tmp_path, monkeypatch):  # noqa: F811
    """The site's group declares three families and turns one on by default."""
    from .test_role_groups import SITE

    text = SITE.replace('visibility = "shown"', 'visibility = "shown"\nevent_layers = ["site-a.shifts"]', 1)
    (tmp_path / "layered.toml").write_text(text + SITE_WITH_LAYERS)
    cfg = rg.RoleGroupConfig.load(tmp_path / "layered.toml")
    state = site[1]
    rg.register(cfg, state)
    ef.declare_site_families(cfg.event_families(), state, principal="@admin:site-a")
    for source in ("site-a.shift_events", "site-a.deliveries", "site-a.secret_events"):
        te.register_source(source, lambda s, a, b, p: [])
    monkeypatch.setattr(ef, "extension_families", lambda *a, **k: [])
    yield cfg, state
    for source in ("site-a.shift_events", "site-a.deliveries", "site-a.secret_events"):
        te.unregister_source(source)


@pytest.mark.acceptance("FF-3")
def test_a_chat_chart_suggestion_carries_its_sites_event_layers(layered) -> None:
    cfg, state = layered
    blk = answer.block_for_turn("how did the level change", [_series_read()], state_dir=state,
                                principal="@reader:site-a")
    layers = blk["event_layers"]
    # The group payload's shape; the hidden family and the one scoped to another feed are not offered.
    assert layers == {"max": 2, "default": ["site-a.shifts"], "available": [
        {"id": "site-a.shifts", "title": "Shifts", "label": "Shifts", "origin": "site", "state": "active",
         "roles": ["fault", "steady"], "shown": True}]}
    # A chart of the dock's feed is offered the dock's family too, off until somebody turns it on.
    dock = answer.block_for_turn("how did it change", [_series_read()[:1] + ({"site": "site-a", "feed": "dock",
                                                                               "channel": "LEVEL"}, _series_read()[2])],
                                 state_dir=state, principal="@reader:site-a")
    offered = {a["id"]: a["shown"] for a in dock["event_layers"]["available"]}
    assert offered == {"site-a.deliveries": False, "site-a.shifts": True}
    # The group on the Charts page says the same of the same family, from the same function.
    page = {a["id"]: a for a in rg.event_layers(cfg, state)["available"]}
    assert page["site-a.shifts"] == layers["available"][0]


@pytest.mark.acceptance("FF-3")
def test_no_layers_is_no_key_and_no_error(site, monkeypatch) -> None:  # noqa: F811
    _cfg, state = site
    monkeypatch.setattr(ef, "extension_families", lambda *a, **k: [])  # this node declares none of its own
    other = answer.block_for_turn("how did it change", [_series_read(site_id="site-b")], state_dir=state)
    assert other is not None and "event_layers" not in other
    # A chart that names no site, or two, has no site to ask families of.
    two = answer.block_for_turn("compare", [_series_read(), _series_read(channel="T1", site_id="site-b")],
                                state_dir=state)
    assert two is not None and "event_layers" not in two


# ---------------------------------------------------------------------------
# FF-4: an event's details and whether it is a candidate.
# ---------------------------------------------------------------------------


@pytest.fixture
def bakery():
    rows = [
        _row("r1", "baking", 1, 2, details={"href": "#/library/item-7", "label": "Statistics"},
             attributes={"candidate": True, "batch": 12}),
        _row("r2", "baking", 3, 4, details={"verb": "data.stats", "params": {"channel": "oven"}},
             attributes={"candidate": False}),
        _row("r3", "baking", 5, 6),
    ]
    te.register_source("bakery.shift_events", lambda s, a, b, p: [r for r in rows if r["site"] == s])
    reg = ef.Registry()
    reg.add(_family())
    yield reg, rows
    te.unregister_source("bakery.shift_events")


def _events(reg):
    return te.read_events({"site": "bakery-east", "from": _at(0).isoformat(), "to": _at(24).isoformat(),
                           "families": ["bakery.shifts"]}, registry=reg, principal="@baker:bakery-east")


@pytest.mark.acceptance("FF-4")
def test_an_event_carries_its_details_and_whether_it_is_a_candidate(bakery) -> None:
    reg, _rows = bakery
    got = _events(reg)
    assert got["refused"] is None
    one, two, three = got["items"]
    assert one["details"] == {"href": "#/library/item-7", "label": "Statistics"}
    assert one["attributes"] == {"candidate": True, "batch": 12}
    assert two["details"] == {"verb": "data.stats", "params": {"channel": "oven"}}
    assert two["attributes"]["candidate"] is False
    # A family that says neither: no details key, attributes as they were.
    assert "details" not in three and three["attributes"] == {}
    assert "details" in {c.name for c in te.CONTRACT} and not next(
        c for c in te.CONTRACT if c.name == "details").required


@pytest.mark.acceptance("FF-4")
@pytest.mark.parametrize("bad", [
    {"details": {"href": "javascript:alert(1)"}}, {"details": {"href": "//elsewhere.example/x"}},
    {"details": "#/somewhere"}, {"details": {"label": "nowhere to go"}},
    {"details": {"verb": "not a verb"}}, {"details": {"href": "#/x", "note": "x" * 600}},
    {"attributes": {"candidate": "yes"}}, {"attributes": {"candidate": 1}},
])
def test_details_and_candidate_are_validated_not_trusted(bakery, bad) -> None:
    reg, rows = bakery
    rows.append(_row("r9", "baking", 7, 8, **bad))
    got = _events(reg)
    assert got["refused"] and "bakery.shifts" in got["refused"]["reason"] and got["items"] == []


@pytest.mark.acceptance("FF-4")
def test_no_family_is_named_in_the_platforms_event_code() -> None:
    for name in ("timeline_events.py", "event_families.py"):
        text = (Path(te.__file__).parent / name).read_text()
        code = re.sub(r'""".*?"""', "", text, flags=re.S)
        # ``candidate`` and ``details`` are fields a family fills; no kind or family id is read for them.
        assert not re.search(r'kind\s*==\s*"|family\.id\s*==\s*"|fid\s*==\s*"', code)


# ---------------------------------------------------------------------------
# FF-5: bounded and safe.
# ---------------------------------------------------------------------------


def _size(doc) -> int:
    return len(json.dumps(doc, separators=(",", ":")).encode())


@pytest.mark.acceptance("FF-5")
def test_the_facts_are_small_whatever_they_are_given(layered) -> None:
    _cfg, state = layered
    many = [{"name": f"channel {k} " + "x" * 400, "interval_s": 1 + k, "derivation": "d" * 4000} for k in range(500)]
    assert _size(fx.reading_facts(many)) <= fx.READING_MAX_BYTES == 2048
    wide = [{"unit": "u" * 300 + str(k), "kind": "linear", "low": 0, "high": 1} for k in range(50)]
    svg = f'<svg data-y-axes="{html.escape(json.dumps(wide))}" font-family="x">'
    assert _size(fx.value_axes(svg, {})) <= fx.AXES_MAX_BYTES == 1024
    reg = ef.Registry()
    for k in range(200):
        reg.add(ef.EventFamily.from_mapping({"id": f"bakery.f{k}", "title": "t" * 300, "source": "bakery.x",
                                             "roles": {"a": "steady"}}, origin="extension", owner="bakery"))
    layers = ef.layers_payload(reg, site="anywhere", group=None, default=[], cap=2)
    assert _size(layers) <= fx.LAYERS_MAX_BYTES == 2048
    assert fx.FACTS_MAX_BYTES == 5120 and fx.DETAILS_MAX_BYTES == 512
    # On a real block: everything added beside the picture and the data is under the bound.
    blk = answer.block_for_turn("how did the level change", [_series_read(n=400)], state_dir=state,
                                principal="@reader:site-a")
    first = blk["suggestions"][0]
    added = {"reading": first["reading"], "value_axes": first["value_axes"], "event_layers": blk["event_layers"]}
    assert _size(added) <= fx.FACTS_MAX_BYTES


@pytest.mark.acceptance("FF-5")
def test_the_facts_carry_no_readings(layered) -> None:
    _cfg, state = layered
    read = _series_read(n=120)
    blk = answer.block_for_turn("how did the level change", [read], state_dir=state, principal="@reader:site-a")
    first = blk["suggestions"][0]
    said = json.dumps([first["reading"], first["value_axes"], blk["event_layers"]])
    assert "times" not in said and "per_bucket" not in said and "points" not in said
    instants = [p["t"] for p in read[2]["data"]["series"]]
    assert not any(t in said for t in instants)
    # The axis says the two ends of the data and nothing between them.
    assert first["value_axes"][0]["data"] == [0.0, 119.0]


@pytest.mark.acceptance("FF-5")
def test_a_reader_who_cannot_read_a_familys_events_is_offered_no_layer_for_it(layered, monkeypatch) -> None:
    _cfg, state = layered
    te.unregister_source("site-a.shift_events")

    def door(verb, params, principal):  # noqa: ANN001
        if str(principal) != "@insider:site-a":
            raise LookupError("this key may not read that table")
        return {"rows": []}

    monkeypatch.setattr(te, "_gold_door", door)
    args = dict(state_dir=state)
    insider = answer.block_for_turn("how did it change", [_series_read()], principal="@insider:site-a", **args)
    visitor = answer.block_for_turn("how did it change", [_series_read()], principal="@visitor:site-b", **args)
    nobody = answer.block_for_turn("how did it change", [_series_read()], **args)
    assert [a["id"] for a in insider["event_layers"]["available"]] == ["site-a.shifts"]
    assert "event_layers" not in visitor and "event_layers" not in nobody
    # The chart itself is drawn all the same.
    assert visitor["suggestions"][0]["svg"]


# ---------------------------------------------------------------------------
# FF-6: one source.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("FF-6")
def test_the_charts_page_and_the_chat_path_call_the_same_functions(described, layered, monkeypatch) -> None:
    cfg, state = layered
    rg.clear_cache()
    calls: dict[str, list[str]] = {"reading": [], "axes": [], "layers": [], "range": []}
    path = {"now": ""}

    def spy(name, fn):  # noqa: ANN001
        def _spied(*a, **k):  # noqa: ANN002, ANN003
            calls[name].append(path["now"])
            return fn(*a, **k)
        return _spied

    monkeypatch.setattr(fx, "reading_facts", spy("reading", fx.reading_facts))
    monkeypatch.setattr(fx, "value_axes", spy("axes", fx.value_axes))
    monkeypatch.setattr(fx, "value_range_of", spy("range", fx.value_range_of))
    monkeypatch.setattr(ef, "layers_payload", spy("layers", ef.layers_payload))

    path["now"] = "page"
    spec, _ = _group_spec((cfg, state), value_range={"percent": [20, 60]})
    render_spec(spec, width=700, resolve=rg.resolver(state))
    rg.event_layers(cfg, state)
    path["now"] = "chat"
    blk = answer.block_for_turn("how did the level change", [_series_read()], state_dir=state,
                                principal="@reader:site-a")
    render_verb({"spec": sg.spec_of(blk, blk["suggestions"][0]["id"]), "value_range": {"percent": [5, 10]}})
    for name, seen in calls.items():
        assert {"page", "chat"} <= set(seen), f"{name}: both paths go through the one function, saw {set(seen)}"


@pytest.mark.acceptance("FF-6")
def test_the_chat_path_words_nothing_itself() -> None:
    """The chat path hands over what it read; the words and the numbers are made in one place."""
    for module in (answer, block):
        code = re.sub(r'""".*?"""|#[^\n]*', "", Path(module.__file__).read_text(), flags=re.S)
        assert not re.search(r"readings? (a|an|every) ", code), f"{module.__name__} words a cadence itself"
        assert "data-y-axes" not in code and '"available"' not in code and "statistics.median" not in code


# ---------------------------------------------------------------------------
# FF-7: the specs say it.
# ---------------------------------------------------------------------------


@pytest.mark.acceptance("FF-7")
@pytest.mark.parametrize(("doc", "says"), [
    ("docs/prds/prd-chart-surface.md", ["CF-179", "CF-180", "CF-181", "`reading`", "`value_range`", "`event_layers`"]),
    ("docs/specs/spec-scientific-displays.md", ["`reading`", "`interval_s`", "`measured`", "`value_axes`",
                                                 "`value_range`", "`details`", "`attributes.candidate`",
                                                 "`event_layers`", "axiom.chart_suggestions/1"]),
])
def test_the_specs_say_it(doc, says) -> None:
    text = (REPO / doc).read_text()
    missing = [s for s in says if s not in text]
    assert not missing, f"{doc} does not say {missing}"


# ---------------------------------------------------------------------------
# FF-8: against the consumer's typed fields.
# ---------------------------------------------------------------------------

#: What the page's typed fields read, field by field (appkit ``figure/types.ts`` FigureReading,
#: ``figure/valueAxis.ts`` ValueAxis and ValueRange, ``charts/events.ts`` EventLayers,
#: EventLayerChoice and TimelineEvent). A name here is a name the page reads.
PAGE_READS = {
    "reading": {"cadence": str, "derivation": str, "interval_s": (int, float)},
    "y_axis": {"unit": str, "kind": str, "low": (int, float), "high": (int, float)},
    "event_layers": {"max": int, "default": list, "available": list},
    "layer_choice": {"id": str, "title": str, "origin": str, "state": str},
    "details": {"href": str, "label": str},
}


def _reads(shape: dict, got: dict) -> None:
    for name, kind in shape.items():
        assert name in got, f"the page reads {name!r}; the node did not send it in {sorted(got)}"
        assert isinstance(got[name], kind) and not isinstance(got[name], bool), f"{name}: {got[name]!r}"


@pytest.mark.acceptance("FF-8")
def test_what_the_node_emits_is_what_the_page_reads(layered, bakery) -> None:
    _cfg, state = layered
    blk = answer.block_for_turn("how did the level change", [_series_read()], state_dir=state,
                                principal="@reader:site-a")
    first = blk["suggestions"][0]
    drawn = render_verb({"spec": sg.spec_of(blk, first["id"]), "value_range": {"percent": [5, 10]}}).value
    # ``reading`` rides the render answer (RenderedSpec.reading) and the suggestion's first drawing.
    _reads(PAGE_READS["reading"], drawn["reading"])
    _reads(PAGE_READS["reading"], first["reading"])
    # The value axes are read off the figure's root, JSON in ``data-y-axes``; a range is asked by unit.
    for axis in _axes(drawn["svg"]):
        _reads(PAGE_READS["y_axis"], axis)
        assert axis["kind"] in ("linear", "log")
    # The suggestions block's ``event_layers`` is the group payload's shape.
    _reads(PAGE_READS["event_layers"], blk["event_layers"])
    for choice in blk["event_layers"]["available"]:
        _reads(PAGE_READS["layer_choice"], choice)
    # An event's details as a link, and its candidate flag where the page looks for it.
    reg, _rows = bakery
    linked = _events(reg)["items"][0]
    _reads(PAGE_READS["details"], linked["details"])
    assert linked["attributes"]["candidate"] is True
