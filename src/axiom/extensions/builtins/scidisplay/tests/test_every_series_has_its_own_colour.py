# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Every series of a chart has its own colour, and two series are never two shades of one.

A chart of two lines drew both in one blue when the second was a model of the first (told
apart by a dash alone), and a ramp palette gave neighbours its two nearest shades. The rule:
each series takes the next colour of the palette's series order across the whole chart; the
order's first two are far apart for normal, red-blind and green-blind vision on both papers;
a model keeps its dash and takes its own colour unless the chart says ``pair_colour``; a ramp
is spread end to end; and a series keeps its colour when another is turned off.

The difference is CIE76 ΔE in CIELAB after simulating the vision (``_colour_vision``).
``FAR`` is the least two series of a two-series chart may differ by: 40, several times the
figure at which two thin lines stop being told apart (about 10), and under the 114 the
default pair measures.
"""

from __future__ import annotations

import re

import pytest

from axiom.extensions.builtins.scidisplay import palettes
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

from . import _colour_vision as cv

FAR = 40.0
COMMON = ("normal", "deuteranopia", "protanopia")
X = [f"2026-03-01T0{h}:00:00+00:00" for h in range(6)]


def _doc(kind: str = "line", n: int = 2, **more) -> dict:
    series = [{"id": f"plant:c{i}", "name": f"Channel {i}", "unit": "kPa", "x": X, "y": [i + k for k in range(6)]}
              for i in range(n)]
    return {"schema_version": "2.0", "id": "c", "kind": kind, "title": "Pressures", "data": {"series": series}, **more}


def _with_model(kind: str = "line", **more) -> dict:
    doc = _doc(kind, 1, **more)
    doc["data"]["series"].append({"id": "model:c0", "name": "Channel 0 estimate", "unit": "kPa", "x": X,
                                  "y": [k + 0.5 for k in range(6)], "role": "simulated",
                                  "counterpart_of": "Channel 0"})
    return doc


def _colours(svg: str) -> dict[str, str]:
    """Each series' colour by its id, from the group its marks are in."""
    return dict(re.findall(r'<g class="axk-series" data-series="([^"]+)" data-name="[^"]*" data-colour="([^"]+)">', svg))


def _both(colour: str) -> tuple[str, str]:
    """A series colour on the light paper and on the dark one."""
    got = re.fullmatch(r"light-dark\((#[0-9a-f]{6}),(#[0-9a-f]{6})\)", colour)
    return (got.group(1), got.group(2)) if got else (colour, colour)


def _least(one: str, two: str) -> float:
    return min(cv.difference(a, b, vision) for a, b in zip(_both(one), _both(two), strict=True) for vision in COMMON)


@pytest.mark.parametrize("kind", ["line", "step", "area"])
def test_two_series_are_two_hues_far_apart_on_both_papers_for_common_vision(kind: str) -> None:
    one, two = _colours(render_spec(_doc(kind), width=700).svg).values()
    assert _least(one, two) >= FAR, (one, two, _least(one, two))


def test_the_series_order_keeps_the_palettes_colours_and_leads_with_the_farthest_pair() -> None:
    order = palettes.series_palette()
    assert sorted(order) == sorted(palettes.categorical()), "the same colours, in another order"
    assert order[0] == palettes.DEFAULT_SERIES, "one series is still the default series colour"
    assert _least(order[0], order[1]) >= FAR
    # The first three are told apart by everyone the first two are.
    assert min(_least(a, b) for a, b in ((order[0], order[2]), (order[1], order[2]))) >= FAR


@pytest.mark.parametrize("kind", ["line", "step", "area"])
def test_a_model_is_dashed_and_has_its_own_hue_unless_the_chart_pairs_them(kind: str) -> None:
    svg = render_spec(_with_model(kind), width=700).svg
    measured, model = (_colours(svg)[i] for i in ("plant:c0", "model:c0"))
    assert _least(measured, model) >= FAR
    assert svg.count("stroke-dasharray") == 1, "the model, and only the model, is dashed"
    paired = render_spec(_with_model(kind, encoding={"pair_colour": True}), width=700).svg
    assert len(set(_colours(paired).values())) == 1 and paired.count("stroke-dasharray") == 1


def test_a_models_band_is_its_own_colour() -> None:
    doc = _with_model()
    doc["data"]["series"][1].update(low=[k for k in range(6)], high=[k + 1 for k in range(6)], band_label="±1σ")
    svg = render_spec(doc, width=700).svg
    band = re.search(r'<polygon class="axk-band" data-series="model:c0"[^>]* fill="([^"]+)"', svg).group(1)
    assert band == _colours(svg)["model:c0"] != _colours(svg)["plant:c0"]


@pytest.mark.parametrize("kind", ["line", "step"])
def test_a_series_keeps_its_colour_when_another_is_turned_off(kind: str) -> None:
    whole = _colours(render_spec(_doc(kind, 4), width=700).svg)
    assert len(set(whole.values())) == 4
    less = _colours(render_spec(_doc(kind, 4), width=700, hide=["plant:c0", "plant:c2"]).svg)
    assert less == {k: whole[k] for k in ("plant:c1", "plant:c3")}


def test_a_ramp_gives_few_series_its_ends_and_middle_not_neighbours() -> None:
    for name in sorted(palettes.RAMPS):
        ramp = palettes.categorical(name)
        assert palettes.series_palette(name, 2) == [ramp[0], ramp[-1]]
        assert palettes.series_palette(name, 3) == [ramp[0], ramp[round((len(ramp) - 1) / 2)], ramp[-1]]
        assert palettes.series_palette(name, len(ramp)) == ramp
    two = list(_colours(render_spec(_doc(palette="blues"), width=700).svg).values())
    blues = palettes.categorical("blues")
    assert [_both(c)[0] for c in two] == [blues[0], blues[-1]]
    # Its two neighbours, as it was drawn before, are a fifth as far apart.
    assert cv.difference(blues[0], blues[-1], "normal") > 4 * cv.difference(blues[0], blues[1], "normal")
