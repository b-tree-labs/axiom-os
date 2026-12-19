# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A reader finds a channel to lay over a chart by typing part of its name.

The channels are what a group's own source can serve (an export's manifests say which, with
no reading read) joined to the node's published catalogue. A match is on the channel, the
label the site gave it, its feed or its unit; a name that starts with what was typed comes
before one with a word that does, before one that merely contains it. A site outside the
caller's scope answers nothing.
"""

from __future__ import annotations

import json
import textwrap
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.charts import channel_search as cs
from axiom.extensions.builtins.charts import kinds_sources as ks
from axiom.extensions.builtins.charts import role_groups as rg

pa = pytest.importorskip("pyarrow")  # an optional dependency: the smoke job installs without it
pq = pytest.importorskip("pyarrow.parquet")

CHANNELS = {"plant": {"TANK_LEVEL": "percent", "TANK_TEMP": "degC", "INLET_FLOW": "L/s", "PUMP_TEMP": "degC"},
            "model": {"LEVEL_EST": "percent"}}
TEMPLATE = textwrap.dedent(
    """
    [template]
    id = "plant-day"
    name = "Plant day"

    [template.roles]
    level = "the tank's level"
    level_estimate = "a model's estimate of the level"

    [[chart]]
    id = "level"
    title = "Level"
    roles = ["level"]
    estimates = ["level_estimate"]
    """
)


def _export(root, days=("2026-03-10", "2026-03-11")) -> None:  # noqa: ANN001
    for day in days:
        start = datetime.fromisoformat(day).replace(tzinfo=UTC)
        stamps = [start + timedelta(minutes=10 * k) for k in range(144)]
        folder = root / f"site-a_{day}"
        folder.mkdir(parents=True)
        files, said = {}, {}
        for name, feed in (("measured", "plant"), ("estimated", "model")):
            names = list(CHANNELS[feed])
            if day != days[0]:
                names = [n for n in names if n != "PUMP_TEMP"]  # one channel stops after the first day
            pq.write_table(pa.table({
                "channel": [n for n in names for _ in stamps],
                "ts": pa.array(stamps * len(names), type=pa.timestamp("us", tz="UTC")),
                "value": [1.0] * (len(names) * len(stamps)),
                "unit": [CHANNELS[feed][n] for n in names for _ in stamps],
                "quality": ["good"] * (len(names) * len(stamps))}), folder / f"{name}.parquet")
            files[name] = {"feed": feed}
            said[name] = {n: CHANNELS[feed][n] for n in names}
        (folder / "window.json").write_text(json.dumps({
            "source": "site-a", "start": stamps[0].isoformat(), "end": stamps[-1].isoformat(),
            "files": files, "channels": said}))


@pytest.fixture
def site(tmp_path, monkeypatch):
    rg.clear_cache()
    cs.clear_cache()
    ext = tmp_path / "extensions" / "plants" / "charts" / "templates"
    ext.mkdir(parents=True)
    (ext / "plant-day.toml").write_text(TEMPLATE)
    monkeypatch.setattr(rg, "template_dirs", lambda: [tmp_path / "extensions"])
    monkeypatch.setattr(rg, "_now", lambda: datetime(2026, 3, 20, tzinfo=UTC))
    monkeypatch.setattr(cs, "_catalogue", lambda site: [])
    _export(tmp_path / "export")
    (tmp_path / "site.toml").write_text(textwrap.dedent(
        """
        [role_group]
        template = "plant-day"
        site = "site-a"
        label = "Site A"
        timezone = "UTC"

        [sources.day]
        export = "export"

        [roles]
        level = [ { ref = "plant:TANK_LEVEL", label = "Tank level", short = "Level" } ]
        level_estimate = [ { ref = "model:LEVEL_EST", label = "Level estimate" } ]
        """))
    state = tmp_path / "state"
    rg.register(rg.RoleGroupConfig.load(tmp_path / "site.toml"), state)
    yield state
    rg.clear_cache()
    cs.clear_cache()


def _refs(found: dict) -> list[str]:
    return [c["ref"] for c in found["channels"]]


def test_an_export_says_which_channels_it_holds_without_reading_one(tmp_path, monkeypatch) -> None:
    _export(tmp_path / "export")
    src = ks.ExportSource(tmp_path / "export", "site-a")
    monkeypatch.setattr(ks.ExportSource, "_raw", lambda *a: pytest.fail("a listing reads no rows"))
    got = {(c["feed"], c["channel"]): c for c in src.channels()}
    assert set(got) == {(f, c) for f, names in CHANNELS.items() for c in names}
    assert got[("plant", "TANK_TEMP")] == {
        "feed": "plant", "channel": "TANK_TEMP", "unit": "degC",
        "last_seen": "2026-03-11T23:50:00+00:00", "days": ["2026-03-10", "2026-03-11"]}
    # A channel only the first window holds was last seen at that window's end.
    assert got[("plant", "PUMP_TEMP")]["last_seen"] == "2026-03-10T23:50:00+00:00"
    assert got[("plant", "PUMP_TEMP")]["days"] == ["2026-03-10"]


def test_every_channel_the_groups_source_serves_is_found_with_what_the_site_calls_it(site) -> None:
    found = cs.search("site-a", state_dir=site)
    assert found["site"] == "site-a" and len(found["channels"]) == 5 and found["total"] == 5
    by = {c["ref"]: c for c in found["channels"]}
    assert by["plant:TANK_LEVEL"] == {
        "ref": "plant:TANK_LEVEL", "feed": "plant", "channel": "TANK_LEVEL", "label": "Tank level",
        "short": "Level", "unit": "percent", "kind": "measured",
        "last_seen": "2026-03-11T23:50:00+00:00", "days": ["2026-03-10", "2026-03-11"]}
    # What the group draws as an estimate is modelled; a channel no role names is its own name.
    assert by["model:LEVEL_EST"]["kind"] == "modelled" and by["model:LEVEL_EST"]["label"] == "Level estimate"
    assert (by["plant:INLET_FLOW"]["label"], by["plant:INLET_FLOW"]["kind"]) == ("INLET_FLOW", "measured")


def test_a_name_that_starts_with_the_text_comes_before_a_word_before_a_substring(site) -> None:
    # "te": TANK_TEMP and PUMP_TEMP have a word that starts with it; "Level estimate" has one too;
    # nothing starts with it. "tank" starts two names.
    assert _refs(cs.search("site-a", "tank", state_dir=site)) == ["plant:TANK_LEVEL", "plant:TANK_TEMP"]
    assert _refs(cs.search("site-a", "lev", state_dir=site)) == ["model:LEVEL_EST", "plant:TANK_LEVEL"]
    # A substring only ("ump" in PUMP_TEMP) is found, after any better match.
    assert _refs(cs.search("site-a", "ump", state_dir=site)) == ["plant:PUMP_TEMP"]
    assert _refs(cs.search("site-a", "temp", state_dir=site))[:2] == ["plant:PUMP_TEMP", "plant:TANK_TEMP"]
    # The unit and the feed are matched too, and every word typed must be found.
    assert _refs(cs.search("site-a", "degc", state_dir=site)) == ["plant:PUMP_TEMP", "plant:TANK_TEMP"]
    assert _refs(cs.search("site-a", "model", state_dir=site)) == ["model:LEVEL_EST"]
    assert _refs(cs.search("site-a", "tank degc", state_dir=site)) == ["plant:TANK_TEMP"]
    assert _refs(cs.search("site-a", "nothing-like-it", state_dir=site)) == []


def test_the_answer_is_bounded_and_says_how_many_there_were(site) -> None:
    found = cs.search("site-a", limit=2, state_dir=site)
    assert len(found["channels"]) == 2 and found["total"] == 5
    assert len(cs.search("site-a", limit=10_000, state_dir=site)["channels"]) == 5
    assert cs.MAX_LIMIT == 200


def test_a_group_narrows_to_what_its_own_source_serves(site, monkeypatch) -> None:
    monkeypatch.setattr(cs, "_catalogue", lambda s: [
        {"feed": "plant", "channel": "TANK_LEVEL", "unit": "percent", "last": datetime(2026, 3, 19, tzinfo=UTC)},
        {"feed": "other", "channel": "NODE_ONLY", "unit": "V", "last": None}])
    cs.clear_cache()
    everything = cs.search("site-a", state_dir=site)
    assert "other:NODE_ONLY" in _refs(everything)
    # The catalogue's later reading wins for a channel both hold.
    by = {c["ref"]: c for c in everything["channels"]}
    assert by["plant:TANK_LEVEL"]["last_seen"] == "2026-03-19T00:00:00+00:00"
    # A group can only draw what its own source reads: the node-only channel is not offered.
    cs.clear_cache()
    assert "other:NODE_ONLY" not in _refs(cs.search("site-a", group="plant-day-site-a", state_dir=site))
    assert cs.search("site-a", group="no-such-group", state_dir=site)["channels"] == []


def test_a_site_outside_the_callers_scope_answers_nothing(site, monkeypatch) -> None:
    from axiom.infra import site_scope

    monkeypatch.setattr(site_scope, "resolve", lambda **_: site_scope.SiteScope(sites=frozenset({"site-b"})))
    with pytest.raises(cs.ChannelSearchRefused, match="site-a"):
        cs.search("site-a", state_dir=site)


def test_a_found_channel_is_one_the_chart_will_add(site) -> None:
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

    ref = _refs(cs.search("site-a", "tank temp", group="plant-day-site-a", state_dir=site))[0]
    cfg = rg.registered_all(site)[0]
    spec = rg.build_group(cfg)["graphs"][0]["spec"]
    verb = spec["data"]["verb"]
    spec = {**spec, "data": {"verb": {**verb, "params": {**verb["params"], "day": "2026-03-10"}}}}
    drawn = render_spec(spec, width=700, resolve=rg.resolver(site), add=[{"ref": ref}, {"ref": "plant:NO_SUCH"}])
    assert f"add:{ref}" in {r["id"] for r in drawn.readout["series"]}
    assert drawn.refused == [{"ref": "plant:NO_SUCH",
                              "reason": "Site A's source has no channel plant:NO_SUCH that can be read here."}]


def test_the_skill_answers_somebody_signed_in_and_refuses_a_site_out_of_scope(site, monkeypatch) -> None:
    import logging

    from axiom.extensions.builtins.charts import skills
    from axiom.infra import site_scope
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skills import SkillContext, SkillRegistry

    def ctx(who: str = "someone@example.org") -> SkillContext:
        more = {"principal": PrincipalContext(handle=who)} if who else {}
        return SkillContext(registry=SkillRegistry(), state_dir=site, logger=logging.getLogger("t"), **more)

    got = skills.channels({"site": "site-a", "q": "tank", "limit": "1"}, ctx())
    assert got.ok and [c["ref"] for c in got.value["channels"]] == ["plant:TANK_LEVEL"] and got.value["total"] == 2
    monkeypatch.setattr(site_scope, "resolve", lambda **_: site_scope.SiteScope(sites=frozenset({"site-b"})))
    refused = skills.channels({"site": "site-a"}, ctx())
    assert not refused.ok and "site-a is not a site this account may read" in refused.errors[0]


def test_the_short_name_a_role_map_states_is_what_the_chart_calls_the_series(site) -> None:
    from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

    cfg = rg.registered_all(site)[0]
    assert cfg.roles["level"][0].short == "Level", "kept through registration"
    spec = rg.build_group(cfg)["graphs"][0]["spec"]
    verb = spec["data"]["verb"]
    spec = {**spec, "data": {"verb": {**verb, "params": {**verb["params"], "day": "2026-03-10"}}}}
    for more in ({}, {"hide": ["model:LEVEL_EST"]}):
        drawn = render_spec(spec, width=700, resolve=rg.resolver(site), **more)
        row = next(r for r in drawn.readout["series"] if r["id"] == "plant:TANK_LEVEL")
        assert (row["name"], row["short"]) == ("Tank level", "Level")
