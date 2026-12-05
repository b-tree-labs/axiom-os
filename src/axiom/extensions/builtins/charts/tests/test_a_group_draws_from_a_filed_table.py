# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A prebuilt group whose charts read a filed table through the served table verb.

A site writes a group of ChartSpec charts, each naming a filed table by its name and the
columns it draws; registering resolves the name to the table the registering reader can
read, and every chart's data is ``data.verb = {name: "data.table", params: {...}}``, read
from gold at draw time by whoever is looking at it.

- TG-1  a config names tables by name, never by an item id; registration resolves the name
- TG-2  a name nobody can read, or two tables of one name, refuse registration and say why
- TG-3  the registered group is offered as a prebuilt group, its charts verb-backed specs
- TG-4  a scatter draws one series per group, each point with its reported interval
- TG-5  the footer cites the filed table and its version; the subtitle is the config's
- TG-6  a table chart draws one row per row, quantities with their uncertainty, labels
        and units in the header, and the emphasised rows marked
- TG-7  the read is the reader's: no principal, no rows; the verb is called as the reader
- TG-8  group values can be named (a flag's true and false read as words)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from axiom.extensions.builtins.charts import prebuilt
from axiom.extensions.builtins.charts import table_groups as tg
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
from axiom.extensions.builtins.scidisplay.unified_spec import validate

COLUMNS = [
    {"id": "day", "name": "day", "type": "str", "label": "Day"},
    {"id": "load_kw", "name": "load_kw", "type": "float", "unit": "kW", "label": "Load"},
    {"id": "change", "name": "change", "type": "float", "unit": "cents", "label": "Change",
     "uncertainty": {"sigma": "change_sigma"}},
    {"id": "change_sigma", "name": "change_sigma", "type": "float", "unit": "cents", "uncertainty_of": "change"},
    {"id": "first", "name": "first", "type": "bool", "label": "First of the day"},
]
ROWS = [
    {"day": "2026-03-02", "load_kw": 100.0, "change": -30.0, "change_sigma": 1.5, "first": True},
    {"day": "2026-03-02", "load_kw": 200.0, "change": -61.0, "change_sigma": 2.0, "first": False},
    {"day": "2026-03-03", "load_kw": 150.0, "change": -44.5, "change_sigma": 1.0, "first": True},
]
TABLE = {"ref": "library:item-1", "item_id": "item-1", "name": "measurements", "title": "measurements",
         "row_count": 3, "filed_by": "@alice:alpha", "filed_at": "2026-03-04T10:00:00Z",
         "version": {"number": 2, "sha256": "ab" * 32}}

CONFIG = """
[table_group]
id = "measurements-alpha"
name = "Measurements · Alpha"
site = "alpha"
kind = "site"
visibility = "shown"

[tables]
m = "measurements"

[[charts]]
id = "rows"
kind = "table"
table = "m"
title = "Every measurement"
subtitle = "One row per measurement, as filed"
columns = ["day", "load_kw", "change", "first"]
emphasis = "first"

[[charts]]
id = "change-vs-load"
kind = "scatter"
table = "m"
title = "Change against load"
subtitle = "Each point one measurement, one sigma bars"
x = "load_kw"
y = "change"
group_by = "day"

[[charts]]
id = "first-vs-rest"
kind = "scatter"
table = "m"
title = "First against the rest"
subtitle = "The first of each day, against the others"
x = "load_kw"
y = "change"
group_by = "first"
names = { "True" = "First of the day", "False" = "Later" }
"""


def _catalog(*tables: dict[str, Any]):
    def lookup(_principal: str) -> list[dict[str, Any]]:
        return [{**t, "columns": COLUMNS} for t in tables]

    return lookup


def _config(tmp_path: Path, text: str = CONFIG) -> Path:
    p = tmp_path / "group.toml"
    p.write_text(text)
    return p


class _Reader:
    """Stands in for ``data.table``: answers the gold envelope, and records who asked."""

    def __init__(self) -> None:
        self.calls: list[tuple[dict[str, Any], str]] = []

    def __call__(self, params: dict[str, Any], principal: str, context: Any = None) -> dict[str, Any]:
        self.calls.append((dict(params), principal))
        if not principal:
            raise LookupError("sign in to read a filed table")
        wanted = params.get("columns") or [c["name"] for c in COLUMNS]
        cols = [c for c in COLUMNS if c["name"] in wanted or c.get("uncertainty_of") in wanted]
        return {"data": {"table": TABLE, "columns": cols,
                         "rows": [{c["name"]: r[c["name"]] for c in cols} for r in ROWS]},
                "units": {c["name"]: c["unit"] for c in cols if c.get("unit")},
                "provenance": {"tier": "gold", "version": TABLE["version"]}}


@pytest.fixture
def registered(tmp_path):
    cfg = tg.TableGroupConfig.load(_config(tmp_path))
    out = tg.register(cfg, tmp_path, principal="@alice:alpha", catalog=_catalog(TABLE))
    return tmp_path, out


def _graph(state_dir: Path, gid: str) -> dict[str, Any]:
    group = next(g for g in prebuilt.listing(state_dir) if g["id"] == "measurements-alpha")
    return next(g for g in group["graphs"] if g["id"] == gid)


def _draw(state_dir: Path, gid: str, reader: _Reader, principal: str = "@bob:alpha"):
    spec = _graph(state_dir, gid)["spec"]
    return render_spec(spec, width=900, resolve=tg.resolver(read=reader, principal=principal))


def test_tg1_a_config_names_its_tables_by_name_and_registration_resolves_them(tmp_path, registered):
    assert "item-1" not in _config(tmp_path).read_text()
    _, out = registered
    assert out["tables"] == {"m": {"name": "measurements", "ref": "library:item-1", "version": 2}}
    with pytest.raises(tg.TableGroupError, match="not a valid"):
        tg.TableGroupConfig.load(_config(tmp_path, CONFIG.replace('kind = "scatter"', 'kind = "nope"', 1)))
    with pytest.raises(tg.TableGroupError, match="no table 'z'"):
        tg.TableGroupConfig.load(_config(tmp_path, CONFIG.replace('table = "m"', 'table = "z"', 1)))


def test_tg2_a_name_nobody_can_read_or_two_tables_of_one_name_refuse(tmp_path):
    cfg = tg.TableGroupConfig.load(_config(tmp_path))
    with pytest.raises(tg.TableGroupError, match="no filed table named 'measurements'"):
        tg.register(cfg, tmp_path, principal="@alice:alpha", catalog=_catalog())
    other = {**TABLE, "item_id": "item-2", "ref": "library:item-2"}
    with pytest.raises(tg.TableGroupError, match="two filed tables"):
        tg.register(cfg, tmp_path, principal="@alice:alpha", catalog=_catalog(TABLE, other))
    with pytest.raises(tg.TableGroupError, match="no column 'nope'"):
        bad = tg.TableGroupConfig.load(_config(tmp_path, CONFIG.replace('x = "load_kw"', 'x = "nope"', 1)))
        tg.register(bad, tmp_path, principal="@alice:alpha", catalog=_catalog(TABLE))
    assert not any(g["id"] == "measurements-alpha" for g in prebuilt.listing(tmp_path))


def test_tg3_the_registered_group_is_prebuilt_and_its_charts_are_verb_backed_specs(registered):
    state_dir, _ = registered
    group = next(g for g in prebuilt.listing(state_dir) if g["id"] == "measurements-alpha")
    assert group["name"] == "Measurements · Alpha" and group["kind"] == "site" and group["prebuilt"]
    assert [g["id"] for g in group["graphs"]] == ["rows", "change-vs-load", "first-vs-rest"]
    for g in group["graphs"]:
        assert validate(g["spec"]) == [], (g["id"], validate(g["spec"]))
        verb = g["spec"]["data"]["verb"]
        assert verb["name"] == "data.table" and verb["params"]["dataset"] == "library:item-1"
    scatter = _graph(state_dir, "change-vs-load")["spec"]
    assert scatter["axes"]["x"] == {"title": "Load", "unit": "kW"}
    assert scatter["axes"]["y"] == {"title": "Change", "unit": "cents"}
    assert json.loads(json.dumps(group)) == group  # a plain document, as the page stores it


def test_tg4_a_scatter_draws_one_series_per_group_with_each_points_interval(registered):
    state_dir, _ = registered
    out = _draw(state_dir, "change-vs-load", _Reader())
    assert out.svg.startswith("<svg") and "no pairs" not in out.svg
    assert "2026-03-02" in out.svg and "2026-03-03" in out.svg
    from axiom.extensions.builtins.charts.table_groups import series_for

    series = series_for(_Reader()({}, "@bob:alpha"), x="load_kw", y="change", group_by="day")
    by = {s["name"]: s for s in series}
    assert by["2026-03-02"]["x"] == [100.0, 200.0] and by["2026-03-02"]["low"] == [-31.5, -63.0]
    assert by["2026-03-03"]["high"] == [-43.5]


def test_tg5_the_footer_cites_the_filed_table_and_its_version(registered):
    state_dir, _ = registered
    out = _draw(state_dir, "change-vs-load", _Reader())
    assert any("measurements" in n and "version 2" in n and "library:item-1" in n for n in out.notes), out.notes
    assert "Each point one measurement, one sigma bars" in out.svg


def test_tg6_a_table_chart_draws_rows_with_uncertainty_labels_units_and_emphasis(registered):
    state_dir, _ = registered
    out = _draw(state_dir, "rows", _Reader())
    svg = out.svg
    assert 'data-kind="table"' in svg
    assert "Load (kW)" in svg and "Change (cents)" in svg and "First of the day" in svg
    assert "change_sigma" not in svg  # an uncertainty is shown with its quantity, not as a column
    assert "−30.0 ± 1.5" in svg or "-30.0 ± 1.5" in svg
    assert svg.count('data-axk-row=""') == 3
    assert svg.count('data-emphasis=""') == 2


def test_tg7_the_read_is_the_readers(registered):
    state_dir, _ = registered
    reader = _Reader()
    _draw(state_dir, "change-vs-load", reader, principal="@bob:alpha")
    assert reader.calls[-1][1] == "@bob:alpha"
    assert reader.calls[-1][0]["dataset"] == "library:item-1"
    refused = _draw(state_dir, "change-vs-load", reader, principal="")
    assert "sign in" in refused.svg and "-30" not in refused.svg


def test_tg8_group_values_can_be_named(registered):
    state_dir, _ = registered
    svg = _draw(state_dir, "first-vs-rest", _Reader()).svg
    assert "First of the day" in svg and "Later" in svg and ">True<" not in svg


def test_tg_the_verbs_a_group_calls_are_registered_skills():
    """Registration and drawing call real data verbs: each name must be one the data platform binds."""
    from axiom.extensions.builtins.data_platform.skills import bind
    from axiom.infra.skills import SkillRegistry

    registry = SkillRegistry()
    bind(registry)
    for name in (tg.CATALOG_VERB, tg.VERB):
        assert registry.has(name), name


def test_tg_the_figure_source_answers_the_table_verb_as_the_signed_in_reader(registered, monkeypatch):
    """charts.render's figure source routes data.table to this reader, with the caller's principal."""
    from axiom.extensions.builtins.charts import skills
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skills import SkillContext, SkillRegistry

    state_dir, _ = registered
    reader = _Reader()
    monkeypatch.setattr(tg, "read_table", reader)
    ctx = SkillContext(registry=SkillRegistry(), state_dir=state_dir, logger=logging.getLogger("t"),
                       principal=PrincipalContext(handle="@bob:alpha"))
    res = skills.render({"spec": _graph(state_dir, "change-vs-load")["spec"]}, ctx)
    assert res.ok, res.errors
    assert reader.calls and reader.calls[-1][1] == "@bob:alpha"
