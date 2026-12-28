# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A table group's scatter sets several columns of one filed table against each other.

One table holds, per row, a day, two estimates and the two readings they estimate. A group
draws the four against the day, their differences under them on the same day axis, and each
reading against its estimate with the line of equal values, all from configuration.

- CC-1  a chart lists its series: each a column (and its own x, or the chart's), a name,
        a role and a marker shape; what cannot be drawn is refused when the config is read
- CC-2  a day column is a time axis, and every series is drawn in its own shape
- CC-3  ``colour_by = "role"`` gives the estimates one hue and the readings another
- CC-4  a derived column is the difference of two columns, drawn like any column
- CC-5  reference lines: a value of zero, and the line of equal values
- CC-6  the node works out each series' n, min, max, rms, mean and standard error, shows
        the ones asked for, and says the standard error is the plain one
- CC-7  panels of one chart share the x axis, stretch for stretch and pixel for pixel
- CC-8  ``equal_axes`` gives both axes one range
- CC-9  a title says how many rows the filter left
"""

from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import pytest

from axiom.extensions.builtins.charts import prebuilt
from axiom.extensions.builtins.charts import table_groups as tg
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
from axiom.extensions.builtins.scidisplay.unified_spec import validate

COLUMNS = [
    {"id": "step_day", "name": "step_day", "type": "str", "label": "Day"},
    {"id": "load_kw", "name": "load_kw", "type": "float", "unit": "kW", "label": "Load"},
    {"id": "estimate_a", "name": "estimate_a", "type": "float", "unit": "K", "label": "Estimate A"},
    {"id": "reading_a", "name": "reading_a", "type": "float", "unit": "K", "label": "Reading A"},
    {"id": "estimate_b", "name": "estimate_b", "type": "float", "unit": "K", "label": "Estimate B"},
    {"id": "reading_b", "name": "reading_b", "type": "float", "unit": "K", "label": "Reading B"},
]
ROWS = [
    {"step_day": "2026-01-05", "load_kw": 900.0, "estimate_a": 300.0, "reading_a": 310.0, "estimate_b": 250.0, "reading_b": 251.0},
    {"step_day": "2026-02-10", "load_kw": 950.0, "estimate_a": 302.0, "reading_a": 316.0, "estimate_b": 252.0, "reading_b": 249.0},
    {"step_day": "2026-03-15", "load_kw": 500.0, "estimate_a": 200.0, "reading_a": 204.0, "estimate_b": 180.0, "reading_b": 181.0},
    {"step_day": "2026-04-20", "load_kw": 940.0, "estimate_a": 298.0, "reading_a": 304.0, "estimate_b": 248.0, "reading_b": 252.0},
    {"step_day": "2026-06-01", "load_kw": 960.0, "estimate_a": 305.0, "reading_a": 315.0, "estimate_b": 255.0, "reading_b": 257.0},
]
KEPT = [r for r in ROWS if r["load_kw"] >= 700]
TABLE = {"ref": "library:item-7", "item_id": "item-7", "name": "steps", "title": "steps",
         "row_count": len(ROWS), "filed_by": "@alice:alpha", "filed_at": "2026-06-02T10:00:00Z",
         "version": {"number": 1, "sha256": "cd" * 32}}

CONFIG = """
[table_group]
id = "steps-alpha"
name = "Steps · Alpha"
site = "alpha"

[tables]
s = "steps"

[[charts]]
id = "by-day"
kind = "scatter"
table = "s"
title = "Estimates and readings by day"
title_count = "n={n}"
x = "step_day"
x_type = "time"
colour_by = "role"
where = ["load_kw >= 700"]
reference_lines = [{ line = "y=0", panel = "gap" }]
stats = { panel = "gap", show = ["min", "max", "rms"] }
span = "full"

[[charts.panels]]
id = "value"
title = "Estimates and readings"

[[charts.panels]]
id = "gap"
title = "Reading minus estimate"

[[charts.series]]
y = "estimate_a"
role = "model"
shape = "circle"
panel = "value"

[[charts.series]]
y = "reading_a"
role = "measured"
shape = "square"
panel = "value"

[[charts.series]]
y = "estimate_b"
role = "model"
shape = "triangle"
panel = "value"

[[charts.series]]
y = "reading_b"
role = "measured"
shape = "diamond"
panel = "value"

[[charts.series]]
y = "gap_a"
name = "A"
shape = "circle"
panel = "gap"

[[charts.series]]
y = "gap_b"
name = "B"
shape = "triangle"
panel = "gap"

[charts.derived.gap_a]
subtract = ["reading_a", "estimate_a"]
label = "Reading minus estimate, A"

[charts.derived.gap_b]
subtract = ["reading_b", "estimate_b"]

[[charts]]
id = "equal"
kind = "scatter"
table = "s"
title = "Reading against estimate"
where = ["load_kw >= 700"]
x_title = "Estimate"
y_title = "Reading"
equal_axes = true
reference_lines = ["y=x"]
stats = { of = "difference", show = ["mean"] }

[[charts.series]]
x = "estimate_a"
y = "reading_a"
name = "A"
shape = "circle"

[[charts.series]]
x = "estimate_b"
y = "reading_b"
name = "B"
shape = "triangle"
"""


def _catalog(_principal: str) -> list[dict[str, Any]]:
    return [{**TABLE, "columns": COLUMNS}]


class _Reader:
    """Stands in for ``data.table``: the gold envelope, the one filter these charts use applied."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def __call__(self, params: dict[str, Any], principal: str, context: Any = None) -> dict[str, Any]:
        self.calls.append(dict(params))
        rows = KEPT if params.get("where") == ["load_kw >= 700"] else ROWS
        wanted = params.get("columns") or [c["name"] for c in COLUMNS]
        cols = [c for c in COLUMNS if c["name"] in wanted]
        return {"data": {"table": TABLE, "columns": cols,
                         "rows": [{c["name"]: r[c["name"]] for c in cols} for r in rows]},
                "units": {c["name"]: c["unit"] for c in cols if c.get("unit")},
                "provenance": {"tier": "gold", "version": TABLE["version"]}}


def _config(tmp_path: Path, text: str = CONFIG) -> Path:
    p = tmp_path / "group.toml"
    p.write_text(text)
    return p


@pytest.fixture
def state(tmp_path):
    tg.register(tg.TableGroupConfig.load(_config(tmp_path)), tmp_path, principal="@alice:alpha", catalog=_catalog)
    return tmp_path


def _spec(state_dir: Path, gid: str) -> dict[str, Any]:
    group = next(g for g in prebuilt.listing(state_dir) if g["id"] == "steps-alpha")
    return next(g for g in group["graphs"] if g["id"] == gid)["spec"]


def _resolved(state_dir: Path, gid: str, reader: _Reader | None = None) -> dict[str, Any]:
    spec = _spec(state_dir, gid)
    return dict(tg.resolver(read=reader or _Reader(), principal="@bob:alpha")(spec, spec["data"], None))


def _draw(state_dir: Path, gid: str, reader: _Reader | None = None):
    return render_spec(_spec(state_dir, gid), width=900,
                       resolve=tg.resolver(read=reader or _Reader(), principal="@bob:alpha"))


def _children(svg: str) -> list[str]:
    """The opening tag of each panel's own drawing."""
    return re.findall(r"<svg x=[^>]*>", svg)


def _attr(tag: str, name: str) -> str:
    got = re.search(rf'{name}="([^"]*)"', tag)
    return got.group(1) if got else ""


def _refused(tmp_path: Path, old: str, new: str, match: str, *, register: bool = False) -> None:
    assert old in CONFIG
    with pytest.raises(tg.TableGroupError, match=match):
        cfg = tg.TableGroupConfig.load(_config(tmp_path, CONFIG.replace(old, new, 1)))
        if register:
            tg.register(cfg, tmp_path, principal="@alice:alpha", catalog=_catalog)


def test_cc1_a_chart_lists_its_series_and_what_cannot_be_drawn_is_refused(tmp_path, state):
    for gid in ("by-day", "equal"):
        assert validate(_spec(state, gid)) == [], validate(_spec(state, gid))
    _refused(tmp_path, 'shape = "diamond"', 'shape = "star"', "shape 'star'")
    _refused(tmp_path, 'role = "measured"', 'role = "guess"', "role 'guess'")
    _refused(tmp_path, 'x = "step_day"\n', 'x = "step_day"\ny = "reading_a"\n', "either y or series")
    _refused(tmp_path, 'panel = "gap"\n\n[[charts.series]]', 'panel = "nope"\n\n[[charts.series]]', "no panel 'nope'")
    _refused(tmp_path, 'x = "estimate_a"\n', "", "names its x")
    _refused(tmp_path, 'y = "reading_b"\nrole', 'y = "reading_z"\nrole', "no column 'reading_z'", register=True)
    names = [s["name"] for s in _resolved(state, "by-day")["series"]]
    assert names == ["Estimate A", "Reading A", "Estimate B", "Reading B", "A", "B"]


def test_cc2_a_day_column_is_a_time_axis_and_every_series_has_its_own_shape(state):
    spec = _spec(state, "by-day")
    assert spec["axes"]["x"]["type"] == "time"
    svg = _draw(state, "by-day").svg
    assert "no pairs" not in svg
    value = _children(svg)[0]
    lo, hi = _attr(value, "data-time").split()
    assert lo < "2026-01-05" and hi > "2026-06-01"  # the first and last day sit inside the frame
    for shape in ("circle", "square", "triangle", "diamond"):
        assert svg.count(f'data-shape="{shape}"') >= len(KEPT), shape
    assert "2026-03-15" not in svg  # the row the filter left out is not drawn


def test_cc3_colour_by_role_gives_the_estimates_one_hue_and_the_readings_another(state):
    assert _spec(state, "by-day")["encoding"]["colour_by"] == "role"
    svg = _draw(state, "by-day").svg

    def hue(shape: str) -> str:
        return _attr(re.search(rf'<[^>]*data-shape="{shape}"[^>]*>', svg).group(0), "fill")

    assert hue("circle") == hue("triangle")  # the two estimates, drawn in the first panel first
    assert hue("square") == hue("diamond")
    assert hue("circle") != hue("square")


def test_cc4_a_derived_column_is_the_difference_of_two_columns(tmp_path, state):
    reader = _Reader()
    by = {s["name"]: s for s in _resolved(state, "by-day", reader)["series"]}
    assert by["A"]["y"] == [10.0, 14.0, 6.0, 10.0] and by["B"]["y"] == [1.0, -3.0, 4.0, 2.0]
    assert by["A"]["unit"] == "K"
    asked = reader.calls[-1]["columns"]
    assert {"reading_a", "estimate_a", "step_day"} <= set(asked) and "gap_a" not in asked
    _refused(tmp_path, "[charts.derived.gap_b]", "[charts.derived.load_kw]", "already a column", register=True)
    _refused(tmp_path, 'subtract = ["reading_b", "estimate_b"]', 'subtract = ["reading_b", "nope"]',
             "no column 'nope'", register=True)
    _refused(tmp_path, 'subtract = ["reading_b", "estimate_b"]', 'subtract = ["reading_b"]', "two columns")


def test_cc5_reference_lines_are_zero_and_the_line_of_equal_values(tmp_path, state):
    by_day = _spec(state, "by-day")
    assert {"type": "rule", "axis": "y", "value": 0, "panel": "gap"} in by_day["marks"]
    svg = _draw(state, "by-day").svg
    assert svg.count('class="axk-rule"') == 1
    equal = _spec(state, "equal")
    assert equal["encoding"]["identity"] is True
    drawn = _draw(state, "equal").svg
    line = re.search(r'<line class="axk-identity"[^>]*>', drawn).group(0)
    assert _attr(line, "x1") != _attr(line, "x2") and _attr(line, "y1") != _attr(line, "y2")
    _refused(tmp_path, 'reference_lines = ["y=x"]', 'reference_lines = ["y=2x"]', "y=0 or y=x")


def test_cc6_the_node_works_out_each_series_statistics_and_says_what_they_are(state):
    out = _resolved(state, "by-day")
    stats = {s["series"]: s for s in out["stats"]}
    assert set(stats) == {"A", "B"}  # the panel asked for, not the four value series
    a = stats["A"]
    assert (a["n"], a["min"], a["max"], a["mean"]) == (4, 6.0, 14.0, 10.0)
    assert a["rms"] == pytest.approx(math.sqrt((100 + 196 + 36 + 100) / 4))
    sd = math.sqrt(((0) ** 2 + 4**2 + 4**2 + 0) / 3)
    assert a["standard_error"] == pytest.approx(sd / 2)
    assert a["unit"] == "K" and a["show"] == ["min", "max", "rms"]
    drawn = _draw(state, "by-day")
    said = re.findall(r'<text class="axk-stats"[^>]*>([^<]*)</text>', drawn.svg)
    assert len(said) == 2 and said[0].startswith("A: min 6") and "rms 10.4" in said[0] and "n 4" in said[0]

    equal = _resolved(state, "equal")
    b = {s["series"]: s for s in equal["stats"]}["B"]
    assert b["of"] == "difference" and b["mean"] == 1.0 and b["n"] == 4
    drawn = _draw(state, "equal")
    said = re.findall(r'<text class="axk-stats"[^>]*>([^<]*)</text>', drawn.svg)
    assert said[0].startswith("A: mean of Reading − Estimate +10 ± 1.6") and said[1].startswith("B: mean of Reading − Estimate +1 ± 1.5")
    assert any("standard error" in n and "not corrected for autocorrelation" in n for n in drawn.notes), drawn.notes
    # A chart that shows no standard error does not explain one.
    assert not any("standard error" in n for n in _draw(state, "by-day").notes)


def test_cc7_panels_of_one_chart_share_the_x_axis(state):
    spec = _spec(state, "by-day")
    assert spec["layout"] == {"panels": [{"id": "value", "title": "Estimates and readings"},
                                         {"id": "gap", "title": "Reading minus estimate"}],
                              "columns": 1, "share_x": True}
    value, gap = _children(_draw(state, "by-day").svg)
    assert _attr(value, "data-time") == _attr(gap, "data-time")
    left = [_attr(t, "data-plot").split()[0] for t in (value, gap)]
    width = [_attr(t, "data-plot").split()[2] for t in (value, gap)]
    assert left[0] == left[1] and width[0] == width[1]


def test_cc8_equal_axes_gives_both_axes_one_range(state):
    assert _spec(state, "equal")["encoding"]["equal_axes"] is True
    root = _draw(state, "equal").svg
    root = root[: root.index(">")]
    assert _attr(root, "data-x-domain") == _attr(root, "data-y-domain") != ""
    lo, hi = (float(v) for v in _attr(root, "data-x-domain").split()[1:])
    assert lo < 248.0 and hi > 316.0


def test_cc9_a_title_says_how_many_rows_the_filter_left(state):
    drawn = _draw(state, "by-day")
    assert "Estimates and readings by day, n=4" in drawn.svg and "{n}" not in drawn.svg
    assert _spec(state, "by-day")["title"] == "Estimates and readings by day"  # the listing has no count yet
    assert _resolved(state, "equal").get("title") is None


def test_cc_the_render_skill_draws_a_compared_chart_as_the_reader(state, monkeypatch):
    """charts.render reads the table as the signed-in reader and answers the same picture."""
    import logging

    from axiom.extensions.builtins.charts import skills
    from axiom.infra.principal import PrincipalContext
    from axiom.infra.skills import SkillContext, SkillRegistry

    reader = _Reader()
    monkeypatch.setattr(tg, "read_table", reader)
    ctx = SkillContext(registry=SkillRegistry(), state_dir=state, logger=logging.getLogger("t"),
                       principal=PrincipalContext(handle="@bob:alpha"))
    res = skills.render({"spec": _spec(state, "by-day")}, ctx)
    assert res.ok, res.errors
    assert reader.calls and reader.calls[-1]["where"] == ["load_kw >= 700"]
    assert "n=4" in res.value["svg"] and 'data-shape="diamond"' in res.value["svg"]


def test_cc_a_chart_of_one_y_column_is_drawn_as_it_was(state, tmp_path):
    """The new keys change nothing for a chart that names x and y: no shape, no encoding, no layout."""
    old = CONFIG[: CONFIG.index("[[charts]]")] + """
[[charts]]
id = "plain"
kind = "scatter"
table = "s"
title = "Reading against load"
x = "load_kw"
y = "reading_a"
"""
    cfg = tg.TableGroupConfig.load(_config(tmp_path, old))
    tg.register(cfg, tmp_path, principal="@alice:alpha", catalog=_catalog)
    spec = _spec(tmp_path, "plain")
    assert not {"encoding", "marks", "layout"} & set(spec)
    svg = render_spec(spec, width=900, resolve=tg.resolver(read=_Reader(), principal="@bob:alpha")).svg
    assert "data-shape" not in svg and "axk-stats" not in svg and svg.count("<circle") == len(ROWS)
    with pytest.raises(tg.TableGroupError, match="need the chart to list its series"):
        tg.TableGroupConfig.load(_config(tmp_path, old + 'x_type = "time"\n'))
