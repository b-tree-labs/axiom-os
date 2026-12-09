# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Each chart of each group in the Charts navigation is found by typing the start of its name.

A chart is matched on its title, and on what it draws: the labels the site gives its
channels, its roles. A word typed is the start of a word (typeahead). A group whose name
matches comes before its charts; a chart that only keeps its place comes last and says so;
a group hidden from the navigation offers none of its charts; the answer is bounded.
"""

from __future__ import annotations

import json
import textwrap
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.charts import prebuilt_match, saved
from axiom.extensions.builtins.charts import role_groups as rg
from axiom.extensions.builtins.search import engine

pa = pytest.importorskip("pyarrow")  # an optional dependency: the smoke job installs without it
pq = pytest.importorskip("pyarrow.parquet")

TEMPLATE = textwrap.dedent(
    """
    [template]
    id = "plant-day"
    name = "Plant day"
    unmapped = "placeholder"

    [template.roles]
    level = "the tank's level"
    flow = "a flow into the tank"
    xylene = "the xylene inventory"

    [[chart]]
    id = "tank"
    title = "Tank level"
    roles = ["level"]

    [[chart]]
    id = "inflow"
    title = "Inflow"
    subtitle = "What enters the tank"
    roles = ["flow"]

    [[chart]]
    id = "xylene-inventory"
    title = "Xylene inventory"
    roles = ["xylene"]

    [[chart]]
    id = "xylene-rate"
    title = "Xylene use"
    roles = ["flow"]
    """
)
SITE = textwrap.dedent(
    """
    [role_group]
    template = "plant-day"
    site = "{site}"
    label = "{label}"
    timezone = "UTC"
    visibility = "{visibility}"

    [sources.day]
    export = "export"

    [roles]
    level = [ {{ ref = "plant:LEVEL", label = "Level gauge" }} ]
    flow = [ {{ ref = "plant:FLOW", label = "Feed pump" }} ]
    """
)


@pytest.fixture
def node(tmp_path, monkeypatch):
    rg.clear_cache()
    prebuilt_match.clear_cache()
    engine._groups_kept.clear()
    ext = tmp_path / "extensions" / "plants" / "charts" / "templates"
    ext.mkdir(parents=True)
    (ext / "plant-day.toml").write_text(TEMPLATE)
    monkeypatch.setattr(rg, "template_dirs", lambda: [tmp_path / "extensions"])
    monkeypatch.setattr(rg, "_now", lambda: datetime(2026, 3, 20, tzinfo=UTC))
    state = tmp_path / "state"
    for site, label, visibility in (("site-a", "Site A", "shown"), ("site-b", "Site B", "hidden")):
        start = datetime(2026, 3, 10, tzinfo=UTC)
        stamps = [start + timedelta(minutes=10 * k) for k in range(144)]
        folder = tmp_path / site / "export" / "w1"
        folder.mkdir(parents=True)
        pq.write_table(pa.table({"channel": ["LEVEL"] * 144 + ["FLOW"] * 144,
                                 "ts": pa.array(stamps * 2, type=pa.timestamp("us", tz="UTC")),
                                 "value": [1.0] * 288, "unit": ["percent"] * 144 + ["L/s"] * 144,
                                 "quality": ["good"] * 288}), folder / "measured.parquet")
        (folder / "window.json").write_text(json.dumps({
            "source": site, "start": stamps[0].isoformat(), "end": stamps[-1].isoformat(),
            "files": {"measured": {"feed": "plant"}}, "channels": {"measured": {"LEVEL": "percent", "FLOW": "L/s"}}}))
        (tmp_path / site / "site.toml").write_text(SITE.format(site=site, label=label, visibility=visibility))
        rg.register(rg.RoleGroupConfig.load(tmp_path / site / "site.toml"), state)
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: state)
    monkeypatch.setattr(saved, "listing", lambda principal: [])
    from axiom.extensions.builtins.charts import prebuilt

    monkeypatch.setattr(prebuilt, "PROVIDERS", [prebuilt._roles])
    yield state
    rg.clear_cache()
    prebuilt_match.clear_cache()


def _hits(query: str, limit: int = 20, who: str = "someone@example.org") -> list[engine.Hit]:
    return engine.charts(query, engine.Scope(principal=who), limit)


def test_the_start_of_a_word_finds_the_charts_named_with_it(node) -> None:
    hits = _hits("xyl")
    assert [h.title for h in hits] == ["Xylene use", "Xylene inventory"]
    use = hits[0].to_dict()
    assert use["kind"] == "chart" and use["matched"] == "name"
    assert use["url"] == f"#/chart?open=plant-day-site-a&fg={use['meta']['graph']}"
    assert use["snippet"] == "Plant day · Site A · Feed pump"
    assert use["meta"] == {"group": "plant-day-site-a", "group_name": "Plant day · Site A", "chart": "xylene-rate",
                           "graph": use["meta"]["graph"], "chart_kind": "line", "placeholder": False}
    # One letter more or fewer is still the start of the word; the middle of a word is not.
    assert [h.title for h in _hits("xylene")] == [h.title for h in hits]
    assert _hits("lene") == []


def test_a_chart_that_only_keeps_its_place_comes_last_and_says_so(node) -> None:
    last = _hits("xyl")[-1]
    assert last.meta["placeholder"] is True and last.title == "Xylene inventory"
    assert last.snippet == "Plant day · Site A · not drawn yet"
    assert last.score < _hits("xyl")[0].score


def test_a_chart_is_found_by_what_it_draws(node) -> None:
    # "Feed pump" is the label the site gives the flow channel: both charts that draw it are found,
    # after nothing (no title says it), as a match on contents.
    hits = _hits("feed pu")
    assert {h.title for h in hits} == {"Inflow", "Xylene use"}
    assert all(h.matched == "contents" for h in hits)
    assert next(h for h in hits if h.title == "Inflow").snippet == "Plant day · Site A · What enters the tank"
    # A title match outranks a label match.
    assert [h.title for h in _hits("level")][0] == "Tank level"


def test_a_group_comes_before_its_charts_when_its_name_matches(node) -> None:
    hits = _hits("plant")
    assert hits[0].title == "Plant day · Site A" and hits[0].url == "#/chart?open=plant-day-site-a"
    assert hits[0].score > max((h.score for h in hits if "chart" in h.meta), default=0)
    # "tank" names a chart and no group.
    assert [h.title for h in _hits("tank")][0] == "Tank level"


def test_a_hidden_groups_charts_are_not_offered_and_nobody_is_offered_none(node) -> None:
    assert all(h.meta["group"] == "plant-day-site-a" for h in _hits("xyl"))
    # The hidden group itself is still found by its name, as before.
    assert any(h.title == "Plant day · Site B" for h in _hits("site b"))
    with pytest.raises(engine._Skip):
        _hits("xyl", who="")


def test_the_answer_is_bounded(node) -> None:
    assert len(_hits("t", limit=2)) <= 2 and len(_hits("xyl", limit=1)) == 1
    assert _hits("xyl", limit=1)[0].meta["placeholder"] is False
