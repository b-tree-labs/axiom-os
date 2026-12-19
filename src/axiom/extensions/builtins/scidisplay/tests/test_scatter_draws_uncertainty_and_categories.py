# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A scatter draws what was measured: error bars, a category axis, padded extents, a named y axis.

And the suggester offers it first when a question sets one column against another.
"""

from __future__ import annotations

import re

from axiom.extensions.builtins.scidisplay import suggest as sg
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
from axiom.extensions.builtins.scidisplay.unified_spec import validate

DAYS = ("2026-03-02", "2026-03-03", "2026-03-04")


def _spec(**over):
    doc = {
        "schema_version": "2.0", "kind": "scatter", "title": "Change against load",
        "data": {"series": [
            {"name": "2026-03-02", "unit": "cents", "x": [10.0, 200.0, 400.0], "y": [-3.0, -60.0, -120.0],
             "low": [-4.0, -62.0, -125.0], "high": [-2.0, -58.0, -115.0]},
            {"name": "2026-03-03", "unit": "cents", "x": [20.0, 300.0, 900.0], "y": [-6.0, -90.0, -270.0],
             "low": [-7.0, None, -280.0], "high": [-5.0, None, -260.0]},
        ]},
        "axes": {"x": {"type": "linear", "title": "Load kw", "unit": "kW"}, "y": {"title": "change_cents", "unit": "cents"}},
    }
    doc.update(over)
    return doc


def _box(svg: str) -> tuple[float, float, float, float]:
    m = re.search(r'<clipPath id="axk-plot-[^"]+"><path d="M([\d.]+),([\d.]+) h([\d.]+) v([\d.]+)', svg)
    assert m, "no plot box"
    return tuple(float(g) for g in m.groups())  # type: ignore[return-value]


def _circles(svg: str) -> list[tuple[float, float]]:
    return [(float(a), float(b)) for a, b in re.findall(r'<circle[^>]*cx="([\d.]+)" cy="([\d.]+)"', svg)]


def test_low_and_high_are_drawn_as_error_bars_one_per_point_that_has_them():
    assert validate(_spec()) == []
    svg = render_spec(_spec(), width=720).svg
    bars = re.findall(r'<line class="axk-errbar"[^>]*x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)"', svg)
    assert len(bars) == 5  # six points, one with no reported uncertainty: no bar, never a zero-length one
    assert all(x1 == x2 and float(y1) != float(y2) for x1, y1, x2, y2 in bars)  # vertical, with extent
    assert len(_circles(svg)) == 6
    assert "±" in svg or "to" in svg  # the readout names the interval


def test_x_error_bars_are_drawn_from_x_low_and_x_high():
    doc = _spec()
    doc["data"]["series"][0]["x_low"] = [5.0, 190.0, 390.0]
    doc["data"]["series"][0]["x_high"] = [15.0, 210.0, 410.0]
    assert validate(doc) == []
    svg = render_spec(doc, width=720).svg
    horizontal = [b for b in re.findall(r'<line class="axk-errbar"[^>]*x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)"', svg)
                  if b[1] == b[3]]
    assert len(horizontal) == 3


def test_no_point_or_bar_sits_on_the_frame():
    svg = render_spec(_spec(), width=720).svg
    left, top, width, height = _box(svg)
    for cx, cy in _circles(svg):
        assert left + 6 <= cx <= left + width - 6, (cx, left, width)
        assert top + 6 <= cy <= top + height - 6, (cy, top, height)


def test_the_y_axis_title_names_the_quantity_with_its_unit():
    svg = render_spec(_spec(), width=720).svg
    m = re.search(r'<text class="axk-ytitle"[^>]*>([^<]+)</text>', svg)
    assert m and m.group(1) == "change_cents (cents)"
    # With no title, the unit stands alone as before.
    doc = _spec()
    del doc["axes"]["y"]
    assert "axk-ytitle" not in render_spec(doc, width=720).svg


def test_a_categorical_x_is_evenly_spaced_and_labelled():
    doc = _spec(axes={"x": {"type": "category", "title": "day"}, "y": {"title": "change_cents", "unit": "cents"}})
    doc["data"]["series"] = [{"name": "change_cents", "unit": "cents", "x": list(DAYS), "y": [-3.0, -60.0, -120.0],
                              "low": [-4.0, -62.0, -125.0], "high": [-2.0, -58.0, -115.0]}]
    assert validate(doc) == []
    svg = render_spec(doc, width=720).svg
    xs = sorted(cx for cx, _ in _circles(svg))
    assert len(xs) == 3 and abs((xs[1] - xs[0]) - (xs[2] - xs[1])) < 0.2
    from axiom.extensions.builtins.scidisplay.chart_kinds import _cat_label

    for day in DAYS:  # labelled as every category axis labels a day
        assert f">{_cat_label(day)}</text>" in svg
    assert len(re.findall(r'class="axk-errbar"', svg)) == 3


# --- the suggester ---------------------------------------------------------------


def _rows(n: int = 36):
    out = []
    for i in range(n):
        load = 10 + i * 7.5
        out.append({"day": DAYS[i % 3], "load_kw": load, "change_cents": -0.3 * load + (i % 5),
                    "change_cents_sigma": 0.5 + (i % 4) * 0.25, "temp_delta_c": load / 40})
    return out


COLUMNS = [
    {"id": "day", "name": "day", "type": "datetime"},
    {"id": "load_kw", "name": "load_kw", "type": "float", "unit": "kW"},
    {"id": "change_cents", "name": "change_cents", "type": "float", "unit": "cents",
     "uncertainty": {"sigma": "change_cents_sigma"}},
    {"id": "change_cents_sigma", "name": "change_cents_sigma", "type": "float", "unit": "cents",
     "uncertainty_of": "change_cents"},
    {"id": "temp_delta_c", "name": "temp_delta_c", "type": "float"},
]


def test_a_against_b_over_a_table_is_a_scatter_first_grouped_by_the_low_cardinality_column():
    s = sg.suggest({"rows": _rows(), "columns": COLUMNS}, "plot change cents against load kw for the three days")
    assert s.suggestions[0].chip == "scatter", [x.chip for x in s.suggestions]
    spec = s.suggestions[0].spec
    assert validate(spec) == []
    series = spec["data"]["series"]
    assert [x["name"] for x in series] == list(DAYS)  # the day column is the series
    assert all(len(x["x"]) == 12 and x["unit"] == "cents" for x in series)
    first = series[0]
    assert first["x"][0] == 10.0 and first["y"][0] == -3.0
    assert first["low"][0] == -3.5 and first["high"][0] == -2.5  # value -/+ its sigma
    assert spec["axes"]["x"] == {"type": "linear", "title": "Load kw", "unit": "kW"}
    assert spec["axes"]["y"] == {"title": "Change cents", "unit": "cents"}
    svg = render_spec(spec, width=720).svg
    assert len(re.findall(r'class="axk-errbar"', svg)) == 36
    assert "Change cents (cents)" in svg and "Load kw (kW)" in svg


def test_two_numeric_columns_named_in_the_question_are_the_axes_whatever_their_order_in_the_file():
    s = sg.suggest({"rows": _rows(), "columns": COLUMNS}, "how does temp delta c depend on change cents?")
    assert s.suggestions[0].chip == "scatter"
    spec = s.suggestions[0].spec
    assert spec["axes"]["x"]["title"] == "Change cents" and spec["axes"]["y"]["title"] == "Temp delta c"
    # "x vs y" and "y against x" both put the second-named column on x.
    s = sg.suggest({"rows": _rows(), "columns": COLUMNS}, "load_kw vs temp_delta_c")
    assert s.suggestions[0].spec["axes"]["x"]["title"] == "Temp delta c"


def test_an_explicit_choice_of_axes_wins_over_the_question():
    s = sg.suggest({"rows": _rows(), "columns": COLUMNS, "x": "temp_delta_c", "y": "load_kw", "group_by": ""},
                   "plot change cents against load kw")
    spec = s.suggestions[0].spec
    assert s.suggestions[0].chip == "scatter"
    assert spec["axes"]["x"]["title"] == "Temp delta c" and spec["axes"]["y"]["title"] == "Load kw"
    assert [x["name"] for x in spec["data"]["series"]] == ["Load kw"]  # group_by "" asks for no grouping


def test_a_table_whose_question_names_no_columns_is_read_as_before():
    rows = [{"day": d, "load_kw": 1.0 + i} for i, d in enumerate(DAYS)]
    before = sg.normalise({"rows": rows})
    after = sg.normalise({"rows": rows}, question="what happened?")
    assert (before.form, before.x_role, [s.name for s in before.series]) == \
        (after.form, after.x_role, [s.name for s in after.series])


def test_one_series_set_against_another_offers_the_scatter_first():
    t = [f"2026-03-02T{h:02d}:00:00Z" for h in range(24)]
    result = {"series": [{"name": "load", "unit": "kW", "x": t, "y": [float(i) for i in range(24)]},
                         {"name": "change", "unit": "cents", "x": t, "y": [-0.3 * i for i in range(24)]}]}
    for question in ("plot change against load", "change vs load", "change versus load today"):
        assert sg.suggest(result, question).suggestions[0].chip == "scatter", question
    # Naming both without setting one against the other stays what it was.
    assert sg.suggest(result, "show change and load").suggestions[0].chip != "scatter"


# --- what a reader sees: colours, names, units, numbers -------------------------


def _grouped(unit: str = "", **axes):
    doc = _spec(axes=axes or {"x": {"type": "linear", "title": "Load kw"}, "y": {"title": "Change cents"}})
    doc["data"]["series"] = [
        {"name": day, **({"unit": unit} if unit else {}), "x": [10.0 + i, 500000.0, 1000000.0 - i],
         "y": [-3.0, -60.0 - i, -120.0]} for i, day in enumerate(DAYS)]
    return doc


def test_groups_take_the_categorical_order_the_line_kinds_take():
    import re

    from axiom.extensions.builtins.scidisplay import chart_kinds as ck

    for unit in ("", "cents"):  # with or without a stated unit
        doc = _grouped(unit)
        svg = render_spec(doc, width=720).svg
        fills = list(dict.fromkeys(re.findall(r'<circle[^>]* fill="([^"]+)" fill-opacity', svg)))
        assert fills == ck._category_colours(3, doc), unit
    line = {**_grouped("cents"), "kind": "line"}
    assert ck._series_colours(line["data"]["series"], line, None) == ck._category_colours(3, line)


def test_a_declared_colour_still_wins_over_the_order():
    doc = _grouped()
    doc["series_colours"] = {DAYS[1]: "#123456"}
    assert "#123456" in render_spec(doc, width=720).svg


def test_no_unit_is_left_out_of_the_axis_titles_and_a_stated_one_is_shown():
    bare = render_spec(_grouped(), width=720).svg
    assert '<text class="axk-ytitle"' in bare and ">Change cents</text>" in bare
    assert "no unit)</text>" not in bare.split("<circle")[0] and "not declared" not in bare.split("<circle")[0]
    said = render_spec(_grouped("cents", x={"type": "linear", "title": "Load kw", "unit": "kW"},
                                y={"title": "Change cents", "unit": "cents"}), width=720).svg
    assert ">Change cents (cents)</text>" in said and ">Load kw (kW)</text>" in said


def test_one_axis_writes_its_numbers_one_way():
    import re

    svg = render_spec(_grouped(), width=720).svg
    ticks = re.findall(r'<g class="axk-xticks">(.*?)</g>', svg, re.S)[0]
    labels = re.findall(r">([^<]+)</text>", ticks)
    assert "1,000,000" in labels and "500,000" in labels and "500000" not in labels


def test_a_column_id_is_never_the_title_or_an_axis_label():
    s = sg.suggest({"rows": _rows(), "columns": COLUMNS}, "plot change cents against load kw for the three days")
    spec = s.suggestions[0].spec
    assert spec["title"] == "Change cents against load kw"
    assert spec["axes"]["x"]["title"] == "Load kw" and spec["axes"]["y"]["title"] == "Change cents"
    assert sg.display_name("temp_delta_c") == "Temp delta c"
    assert sg.display_name("temp_delta_c", {"title": "Temperature difference"}) == "Temperature difference"
