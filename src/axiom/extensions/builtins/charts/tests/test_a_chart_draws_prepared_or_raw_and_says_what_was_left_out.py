# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A chart of readings draws them Prepared (the default) or Raw, and says what it left out.

ADR-20261207-1924, amendment of 2026-12-09. Prepared leaves out a reading marked ``bad``, and a
reading inside an event whose family declares that its kind confers ``bad``. The gap stays a gap.
Raw draws everything. Both say what Prepared leaves out, as counts and spans, and write
"not recorded" for a fact nobody stored. The time axis reads the site's clock, or UTC when asked.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from axiom.extensions.builtins.charts import event_families as ef
from axiom.extensions.builtins.charts import kinds_sources as ks
from axiom.extensions.builtins.charts import prepared as pp
from axiom.extensions.builtins.charts import role_groups as rg
from axiom.extensions.builtins.charts import timeline_events as te
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

from .test_role_groups import DAY, SITE, FakeGold, _graph, site  # noqa: F401

#: A check from 07:00 to 07:20 site time on DAY (the site is UTC-6), and a run that confers nothing.
CHECK = (datetime(2026, 9, 10, 13, 0, tzinfo=UTC), datetime(2026, 9, 10, 13, 20, tzinfo=UTC))
FAMILY = """
event_layers = ["site-a.modes"]

[[timeline_events.families]]
id = "site-a.modes"
title = "Modes"
source = "site-a.modes_view"
[timeline_events.families.roles]
check = "notable"
run = "steady"
[timeline_events.families.labels]
check = "Instrument check"
[timeline_events.families.confers]
check = "bad"
"""


def _rows(site_id, start, end, principal):  # noqa: ANN001
    base = {"site": "site-a", "open": False, "feed": None, "channels": None, "group_id": None, "label": "",
            "confidence": None, "basis": None, "attributes": {}}
    return [{**base, "event_id": "c1", "kind": "check", "start_at": CHECK[0], "end_at": CHECK[1]},
            {**base, "event_id": "r1", "kind": "run", "start_at": CHECK[1],
             "end_at": datetime(2026, 9, 10, 18, 0, tzinfo=UTC)}]


@pytest.fixture
def checked(site, tmp_path, monkeypatch):  # noqa: F811
    """The site of the role-group tests, with a family whose ``check`` kind confers ``bad`` and
    three readings of the level marked bad at 09:00 site time."""
    _cfg, state = site
    head, rest = SITE.split("[sources.day]", 1)
    (tmp_path / "site.toml").write_text(head.rstrip() + "\n" + FAMILY.replace(
        'event_layers = ["site-a.modes"]\n', "") + "\n[sources.day]" + rest)
    text = (tmp_path / "site.toml").read_text().replace("days_back = 30", 'days_back = 30\nevent_layers = ["site-a.modes"]')
    (tmp_path / "site.toml").write_text(text)

    class Marked(FakeGold):
        def read(self, feed, channel, start, end, step):  # noqa: ANN001
            got = super().read(feed, channel, start, end, step)
            lo = datetime(2026, 9, 10, 15, 0, tzinfo=UTC).timestamp()
            return [(t, v, "bad" if channel == "LEVEL" and lo <= t < lo + 3 * step else q) for t, v, q in got]

    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, base=None: Marked())
    rg.clear_cache()
    cfg = rg.RoleGroupConfig.load(tmp_path / "site.toml")
    rg.register(cfg, state)
    te.register_source("site-a.modes_view", _rows)
    yield cfg, state
    te.unregister_source("site-a.modes_view")
    rg.clear_cache()


def _data(checked, chart="level", **params):  # noqa: ANN001
    cfg, state = checked
    spec = _graph(rg.build_group(cfg), chart)["spec"]
    return rg.resolve_data({**spec["data"]["verb"]["params"], "day": DAY.isoformat(), **params}, state_dir=state)


def _level(data):  # noqa: ANN001
    s = data["series"][0]
    return dict(zip(s["x"], s["y"], strict=True))


def test_a_family_declares_which_kinds_confer_a_verdict() -> None:
    fam = ef.EventFamily.from_mapping({"id": "s.modes", "title": "Modes", "source": "s.v",
                                       "roles": {"check": "notable"}, "confers": {"check": "bad"}},
                                      origin="site", owner="s")
    assert fam.confers == {"check": "bad"} and fam.as_mapping()["confers"] == {"check": "bad"}
    assert "confers" not in ef.EventFamily.from_mapping(
        {"id": "s.m", "title": "M", "source": "s.v"}, origin="site", owner="s").as_mapping()
    with pytest.raises(ef.FamilyError, match="confers 'gone'.*one of bad, suspect"):
        ef.EventFamily.from_mapping({"id": "s.modes", "title": "Modes", "source": "s.v",
                                     "confers": {"check": "gone"}}, origin="site", owner="s")


def test_prepared_is_the_default_and_leaves_a_gap_where_a_check_or_a_bad_reading_was(checked) -> None:
    got, raw = _data(checked), _data(checked, data="raw")
    step = datetime.fromisoformat(got["series"][0]["x"][1]) - datetime.fromisoformat(got["series"][0]["x"][0])
    a, b = _level(got), _level(raw)
    assert list(a) == list(b), "the same instants either way: a gap is a missing value, not a missing point"
    inside = [x for x in a if CHECK[0] <= datetime.fromisoformat(x) < CHECK[1]]
    assert inside and all(a[x] is None for x in inside) and all(b[x] is not None for x in inside)
    bad = [x for x in a if datetime(2026, 9, 10, 15, 0, tzinfo=UTC) <= datetime.fromisoformat(x)
           < datetime(2026, 9, 10, 15, 0, tzinfo=UTC) + 3 * step]
    assert len(bad) == 3 and all(a[x] is None for x in bad) and all(b[x] is not None for x in bad)
    # Nothing else differs, and the run (which confers nothing) is drawn.
    assert {x for x in a if a[x] != b[x]} == set(inside) | set(bad)
    assert got["prepared"]["view"] == "prepared" and raw["prepared"]["view"] == "raw"


def test_both_views_say_what_prepared_leaves_out_from_what_was_read(checked) -> None:
    got, raw = _data(checked), _data(checked, data="raw")
    said = got["prepared"]
    by = {(b["series"], b["because"]): b for b in said["left_out"]["by"]}
    check, own = by[("Level", "inside Instrument check")], by[("Level", "marked bad")]
    assert own["points"] == 3 and len(own["spans"]) == 1
    assert check["spans"][0][0] == CHECK[0].isoformat() and check["spans"][0][1] == CHECK[1].isoformat()
    assert said["left_out"] == {"applied": True, "points": check["points"] + 3, "by": said["left_out"]["by"]}
    assert said["events"] == [{"family": "site-a.modes", "kind": "check", "label": "Instrument check",
                               "verdict": "bad", "from": CHECK[0].isoformat(), "to": CHECK[1].isoformat(),
                               "provisional": pp.NOT_RECORDED}]
    assert said["source"] == "gold.signals (fake)" and said["reduction"]["bucket_seconds"] > 0
    assert {said[k] for k in ("time_base", "flag_rules", "conform_version")} == {pp.NOT_RECORDED}
    assert raw["prepared"]["left_out"] == {**said["left_out"], "applied": False}
    n = said["left_out"]["points"]
    assert f"Prepared: {n} points left out" in " ".join(got["notes"])
    assert f"Raw: every point drawn; Prepared would leave out {n}" in " ".join(raw["notes"])


def test_the_value_axis_is_the_prepared_readings_own(checked, monkeypatch) -> None:
    class Spiked(FakeGold):
        def read(self, feed, channel, start, end, step):  # noqa: ANN001
            return [(t, 9000.0 if CHECK[0].timestamp() <= t < CHECK[0].timestamp() + step else v, q)
                    for t, v, q in super().read(feed, channel, start, end, step)]

    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, base=None: Spiked())
    rg.clear_cache()
    assert _data(checked)["y_range"]["percent"][1] == 100.0
    assert _data(checked, data="raw")["y_range"]["percent"][1] == 9000.0


def test_a_view_that_is_not_one_is_refused_by_name(checked) -> None:
    with pytest.raises(rg.RoleGroupError, match="data: one of prepared, raw; not 'clean'"):
        _data(checked, data="clean")


def test_a_family_that_cannot_be_read_is_said_and_nothing_is_left_out_for_it(checked) -> None:
    te.unregister_source("site-a.modes_view")
    te.register_source("site-a.modes_view", lambda *a: (_ for _ in ()).throw(RuntimeError("view is away")))
    got = _data(checked)
    assert got["prepared"]["events"] == [] and got["prepared"]["left_out"]["points"] == 3
    assert got["prepared"]["unread"] == ["event family site-a.modes could not be read: view is away"]
    assert any("could not be read" in n for n in got["notes"])


def test_the_axis_reads_the_sites_clock_or_utc_when_asked(checked) -> None:
    site_clock, utc = _data(checked), _data(checked, clock="utc")
    assert site_clock["x_range"][0] == "2026-09-10T00:00:00-06:00" and site_clock["series"][0]["x"][0].endswith("-06:00")
    assert utc["x_range"] == ["2026-09-10T06:00:00+00:00", "2026-09-11T06:00:00+00:00"]
    assert utc["series"][0]["x"][0].endswith("+00:00")
    assert [datetime.fromisoformat(x) for x in utc["series"][0]["x"]] == [
        datetime.fromisoformat(x) for x in site_clock["series"][0]["x"]]
    assert any(n.endswith("times on this chart are UTC") for n in utc["notes"])
    with pytest.raises(rg.RoleGroupError, match="clock: one of site, utc; not 'moon'"):
        _data(checked, clock="moon")


def test_the_drawn_figure_carries_the_account(checked) -> None:
    cfg, state = checked
    spec = _graph(rg.build_group(cfg), "level")["spec"]
    verb = spec["data"]["verb"]
    spec = {**spec, "data": {"verb": {**verb, "params": {**verb["params"], "day": DAY.isoformat()}}}}
    drawn = render_spec(spec, width=700, resolve=rg.resolver(state))
    assert drawn.prepared["view"] == "prepared" and drawn.as_dict()["prepared"] == drawn.prepared
    assert any("left out" in n for n in drawn.notes)


class _Held(FakeGold):
    """A source as the real ones answer: bucketing withholds a reading marked bad (the bucket
    arrives with no value), and step 0 hands back every reading with its own value and verdict."""

    LO = datetime(2026, 9, 10, 15, 0, tzinfo=UTC).timestamp()

    def read(self, feed, channel, start, end, step):  # noqa: ANN001
        raw = [(t, 555.0 if channel == "LEVEL" and self.LO <= t < self.LO + 600 else v,
                "bad" if channel == "LEVEL" and self.LO <= t < self.LO + 600 else q)
               for t, v, q in super().read(feed, channel, start, end, 0)]
        return ks.bucket(raw, start.timestamp(), end.timestamp(), step)


def test_a_reading_the_source_withheld_is_counted_and_raw_draws_it(checked, monkeypatch) -> None:
    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, base=None: _Held())
    rg.clear_cache()
    got, raw = _data(checked), _data(checked, data="raw")
    a, b = _level(got), _level(raw)
    held = [x for x in a if _Held.LO <= datetime.fromisoformat(x).timestamp() < _Held.LO + 600]
    assert held and all(a[x] is None for x in held), "Prepared: the withheld stretch is a gap"
    assert all(b[x] == 555.0 for x in held), "Raw: the readings marked bad are drawn at their own values"
    own = {(e["series"], e["because"]): e for e in got["prepared"]["left_out"]["by"]}[("Level", "marked bad")]
    assert own["points"] == len(held)
    assert raw["prepared"]["left_out"]["points"] == got["prepared"]["left_out"]["points"]
    assert raw["y_range"]["percent"][1] == 555.0 and got["y_range"]["percent"][1] == 100.0


def test_a_source_that_cannot_hand_back_withheld_readings_says_so_in_raw(checked, monkeypatch) -> None:
    class Means(_Held):
        def read(self, feed, channel, start, end, step):  # noqa: ANN001
            if step <= 0:
                raise ks.SourceError("this source answers bucket means only")
            return super().read(feed, channel, start, end, step)

    monkeypatch.setattr(rg, "open_source", lambda spec, site_id, base=None: Means())
    rg.clear_cache()
    raw = _data(checked, data="raw")
    assert any("have no value in this source, so Raw cannot draw them" in line for line in raw["prepared"]["unread"])
    assert raw["prepared"]["left_out"]["points"] > 0
