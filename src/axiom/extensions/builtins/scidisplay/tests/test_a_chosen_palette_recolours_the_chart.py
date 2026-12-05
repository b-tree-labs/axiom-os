# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A palette a reader picks for a chart changes its colours, on every kind that colours by series.

It did nothing on a chart with one series (drawn in the default series colour whatever was picked),
on one whose series declared their own colours, and on one whose units were not all declared.
"""
from __future__ import annotations

import pytest

from axiom.extensions.builtins.scidisplay import chart_kinds, palettes

OTHER = next(n for n in palettes.CATEGORICAL if n != palettes.DEFAULT_CATEGORICAL)
PAL = [palettes.series_colour(c) for c in palettes.categorical(OTHER)]


def colours(series, **doc):
    return chart_kinds._series_colours(series, doc, None)


def test_one_series_takes_the_chosen_palettes_first_colour():
    one = [{"name": "a", "unit": "degC"}]
    assert colours(one) == [palettes.series_colour(palettes.DEFAULT_SERIES)]
    assert colours(one, palette=OTHER) == [PAL[0]]


def test_several_series_take_the_chosen_palette_in_order_even_with_declared_colours_or_units():
    several = [{"name": "a", "unit": "degC", "colour": "#123456"}, {"name": "b", "unit": ""},
               {"name": "c", "unit": "W"}]
    assert colours(several, palette=OTHER) == PAL[:3]


def test_a_model_takes_the_next_colour_or_its_counterparts_when_asked_and_a_split_channel_is_one_colour():
    series = [{"name": "a", "unit": "W"}, {"name": "b", "unit": "W"},
              {"name": "a model", "unit": "W", "modelled": True, "against": "a"},
              {"name": "b1", "unit": "W", "group": "b"}]
    got = colours(series, palette=OTHER)
    assert got[:3] == PAL[:3], "every series its own colour, in order across the chart"
    assert got[3] == got[1] == PAL[1]
    paired = colours(series, palette=OTHER, encoding={"pair_colour": True})
    assert paired[2] == paired[0] == PAL[0]
    assert paired[3] == paired[1] == PAL[1]


def test_a_colour_set_for_one_series_by_name_still_wins():
    series = [{"name": "a", "unit": "W"}, {"name": "b", "unit": "W"}]
    got = colours(series, palette=OTHER, series_colours={"b": "#abcdef"})
    assert got == [PAL[0], palettes.series_colour("#abcdef")]


@pytest.mark.parametrize("name", ["", "no-such-palette"])
def test_an_unnamed_or_unknown_palette_changes_nothing(name):
    series = [{"name": "a", "unit": "W", "colour": "#123456"}, {"name": "b", "unit": "W"}]
    assert colours(series, palette=name) == colours(series)
