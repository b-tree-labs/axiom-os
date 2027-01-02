# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""An end-of-line label's leader is short, or it is not drawn.

When a series' readings stop well before the plot's right edge (the range runs on past them),
a leader from the last reading to the label at the edge is a long diagonal that reads as a
trend nobody measured. So the leader is drawn only when the line ends within ``LABEL_REACH`` of
the edge. Otherwise the label stays right-justified in its own slot with a dot of the series'
colour before it, and the line's last reading carries a dot of the same colour, so the eye
matches the two by colour. Labels keep their spacing either way.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest

from axiom.extensions.builtins.scidisplay import unified_spec as us
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec
from axiom.extensions.builtins.scidisplay.chart_svg import LABEL_REACH

START = datetime(2026, 3, 4, tzinfo=UTC)
END = START + timedelta(hours=24)
KINDS = ["line", "area", "step"]
NAMES = ["Inlet temperature", "Outlet temperature", "Tank level"]


def _doc(kind: str, hours: int, names: list[str] = NAMES) -> dict:
    """Readings every half hour for the first ``hours`` of a day-long axis."""
    xs = [(START + timedelta(minutes=30 * i)).isoformat() for i in range(hours * 2 + 1)]
    series = [{"name": n, "unit": "degC", "x": xs, "y": [20.0 + 9 * k + 0.2 * i for i in range(len(xs))]}
              for k, n in enumerate(names)]
    return {"schema_version": us.SCHEMA_VERSION, "id": f"t-{kind}-{hours}", "kind": kind, "title": "Loop",
            "data": {"verb": {"name": "test.day", "params": {}}},
            "_answer": {"series": series, "x_range": [START.isoformat(), END.isoformat()]}}


def _svg(doc: dict) -> str:
    """The chart drawn from a source that answers the whole day's axis, as a served chart is."""
    answer = doc.pop("_answer")
    return render_spec(doc, width=900, resolve=lambda _doc, _data, _state: answer).svg


def _end_labels(svg: str) -> str:
    return svg[svg.index('<g class="axk-end-labels">'):]


def _lines(svg: str) -> list[tuple[float, float, float, float]]:
    return [tuple(float(v) for v in m) for m in re.findall(
        r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)" stroke="[^"]+" '
        r'stroke-width="[\d.]+" opacity="0.5"(?: data-series="[^"]*")?/>', _end_labels(svg))]


def _plot(svg: str, kind: str) -> tuple[float, float]:
    """The plot's left and right edges."""
    box = re.search(r'data-plot="([\d.]+) [\d.]+ ([\d.]+) ', svg)
    if box:
        return float(box.group(1)), float(box.group(1)) + float(box.group(2))
    clip = re.search(r'<clipPath id="axk-plot-[^"]*"><path d="M([\d.]+),[\d.]+ h([\d.]+) ', svg)
    assert clip, f"no plot box in a {kind}"
    return float(clip.group(1)), float(clip.group(1)) + float(clip.group(2))


def _dots(svg: str, cls: str) -> list[tuple[float, float, str]]:
    return [(float(x), float(y), fill) for x, y, fill in re.findall(
        rf'<circle class="{cls}" cx="([\d.]+)" cy="([\d.]+)" r="[\d.]+" fill="([^"]+)"(?: data-series="[^"]*")?/>', svg)]


def _label_ys(svg: str) -> list[float]:
    return [float(y) for y in re.findall(r'class="axk-label" data-full="[^"]*"><title>[^<]*</title><text x="[\d.]+" y="([\d.]+)"', svg)]


@pytest.mark.parametrize("kind", KINDS)
def test_readings_that_stop_at_three_quarters_draw_nothing_from_the_last_point_to_the_edge(kind: str) -> None:
    svg = _svg(_doc(kind, 18))
    left, right = _plot(svg, kind)
    ends_at = left + (right - left) * 0.75
    assert _lines(svg) == [], "a leader was drawn although the lines stop far from the edge"
    # Nothing outside the marks reaches from the last reading into the labels' margin.
    for x1, _y1, x2, _y2 in re.findall(r'<line x1="([\d.]+)" y1="([\d.]+)" x2="([\d.]+)" y2="([\d.]+)"',
                                       _end_labels(svg)):
        assert not (float(x1) < ends_at + 1 and float(x2) > right), (x1, x2)
    # Each label has a dot of its colour before it, and each line's last reading the same colour.
    swatches, ends = _dots(svg, "axk-label-dot"), _dots(svg, "axk-end-dot")
    assert len(swatches) == len(ends) == len(NAMES)
    assert all(x > right for x, _, _ in swatches)
    assert all(abs(x - ends_at) < 1.0 for x, _, _ in ends), (ends, ends_at)
    assert sorted(c for _, _, c in swatches) == sorted(c for _, _, c in ends)
    assert len({c for _, _, c in swatches}) == len(NAMES)
    # The swatch sits on its label's own line.
    assert sorted(round(y, 1) for _, y, _ in swatches) == sorted(round(y - 3.5, 1) for y in _label_ys(svg))


@pytest.mark.parametrize("kind", KINDS)
def test_readings_that_reach_the_edge_keep_a_short_leader_and_no_dots(kind: str) -> None:
    svg = _svg(_doc(kind, 24))
    _left, right = _plot(svg, kind)
    lines = _lines(svg)
    assert len(lines) == len(NAMES)
    for x1, _y1, x2, _y2 in lines:
        assert abs(x1 - right) < 0.6, (x1, right)
        assert x2 > x1
    assert _dots(svg, "axk-label-dot") == [] and _dots(svg, "axk-end-dot") == []


@pytest.mark.parametrize("kind", KINDS)
def test_a_line_that_ends_within_reach_of_the_edge_is_led_from_its_end(kind: str) -> None:
    # 23.5 h of 24 on a plot some 700 px wide ends about 15 px short: within reach.
    doc = _doc(kind, 24)
    for s in doc["_answer"]["series"]:
        s["x"], s["y"] = s["x"][:-1], s["y"][:-1]
    svg = _svg(doc)
    left, right = _plot(svg, kind)
    lines = _lines(svg)
    assert len(lines) == len(NAMES)
    assert all(0 < right - x1 <= LABEL_REACH for x1, *_ in lines), (lines, right)
    assert _dots(svg, "axk-end-dot") == []


@pytest.mark.parametrize("kind", KINDS)
def test_labels_keep_their_spacing_when_no_leader_is_drawn(kind: str) -> None:
    far = _label_ys(_svg(_doc(kind, 18)))
    assert len(far) == len(NAMES)
    assert all(b - a >= 11 for a, b in zip(sorted(far), sorted(far)[1:], strict=False)), far


def test_only_the_series_that_stops_short_loses_its_leader() -> None:
    doc = _doc("line", 24)
    short = doc["_answer"]["series"][1]
    short["x"], short["y"] = short["x"][:25], short["y"][:25]
    svg = _svg(doc)
    assert len(_lines(svg)) == 2
    assert len(_dots(svg, "axk-label-dot")) == len(_dots(svg, "axk-end-dot")) == 1
