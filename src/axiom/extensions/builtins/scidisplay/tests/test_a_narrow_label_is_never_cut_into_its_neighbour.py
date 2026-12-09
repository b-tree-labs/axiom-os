# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""On a narrow chart two labels are never cut to the same text.

A label too wide for its share of the width was cut at a letter count with an ellipsis, so
"Inlet 1" and "Inlet 2" both became "Inle…". A name too wide now takes a shorter form that
still tells it from every other label of the chart: fewer of its leading words with its
number kept, then the initials of the words it shares, and an ellipsis only on a single
word, and only when the cut is still the only label that reads so. The whole name stays in
``data-full`` and the readout.
"""

from __future__ import annotations

import re

from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
from axiom.extensions.builtins.scidisplay.chart_svg import fit_labels, squeeze_names

X = [f"2026-03-01T0{h}:00:00+00:00" for h in range(6)]


def test_names_that_share_their_start_keep_what_tells_them_apart() -> None:
    assert squeeze_names(["Inlet 1", "Inlet 2", "Outlet"], 4) == ["I 1", "I 2", "Out…"]
    assert squeeze_names(["Loop Avg", "Loop Peak"], 5) == ["L Avg", "L Peak"]
    assert squeeze_names(["Loop Avg", "Loop Peak"], 3) == ["LA", "LP"]
    # Leading words first, with the number kept: nothing is abbreviated that need not be.
    assert squeeze_names(["Inlet Temp 1", "Inlet Temp 2"], 8) == ["Inlet 1", "Inlet 2"]
    # A name that fits is left alone, and nobody is cut to a name another label already has.
    assert squeeze_names(["Flow", "Flowmeter", "Flowmetre"], 4) == ["Flow", "Flo…", "Flo…e"]


def test_no_two_labels_are_ever_the_same_however_narrow() -> None:
    names = ["Inlet 1", "Inlet 2", "Inlet 3", "Outlet 1", "Outlet 2", "Pool", "Pressure", "Pressures"]
    for keep in range(2, 12):
        cut = squeeze_names(names, keep)
        assert len({c.lower() for c in cut}) == len(names), (keep, cut)
        assert all(c for c in cut)


def test_fit_labels_cuts_to_distinct_names() -> None:
    cut_somewhere = False
    for width in range(40, 400, 20):
        names, _readings, _said = fit_labels(["Inlet 1", "Inlet 2"], {0: "12.5 kPa", 1: "13.5 kPa"}, width=width)
        assert len(set(names)) == 2 and all("…" not in n for n in names), (width, names)
        cut_somewhere = cut_somewhere or names != ["Inlet 1", "Inlet 2"]
    assert cut_somewhere, "no width here was narrow enough to test the cut"


def test_a_narrow_chart_draws_each_series_a_label_of_its_own_and_keeps_the_whole_name() -> None:
    series = [{"name": f"Inlet temperature {i}", "unit": "degC", "x": X, "y": [i + k for k in range(6)]}
              for i in (1, 2, 3)]
    doc = {"schema_version": "2.0", "id": "c", "kind": "line", "title": "Inlets", "data": {"series": series}}
    for width in (150, 170, 200, 240):
        svg = render_spec(doc, width=width).svg
        drawn = re.findall(r'class="axk-label" data-full="([^"]+)">.*?font-weight="600">([^<]*)<', svg, re.S)
        assert sorted(full for full, _ in drawn) == [s["name"] for s in series], width
        said = [text.strip() for _, text in drawn]
        assert len(set(said)) == 3 and all(said), (width, said)


def test_a_declared_short_name_is_what_is_drawn() -> None:
    series = [{"name": "Inlet temperature 1", "short": "North", "unit": "degC", "x": X, "y": [1, 2, 3, 4, 5, 6]},
              {"name": "Inlet temperature 2", "short": "South", "unit": "degC", "x": X, "y": [2, 3, 4, 5, 6, 7]}]
    doc = {"schema_version": "2.0", "id": "c", "kind": "line", "title": "Inlets", "data": {"series": series}}
    drawn = render_spec(doc, width=600)
    assert "North" in drawn.svg and "South" in drawn.svg
    assert [r["short"] for r in drawn.readout["series"]] == ["North", "South"]
