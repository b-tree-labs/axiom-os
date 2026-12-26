# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A line chart shades only what a series declares: its own range, as a band, named.

Seen on a group's day charts: a filled block in a series' colour from the plot's left edge to
where a model's readings stopped, between the model's line and its measurement's, on charts
with no uncertainty at all. It was the area between a simulated series and its measured
counterpart, filled by default; nobody asked for it and it reads as an uncertainty. A filled
shape now means one of two declared things: a series' own range (``low``/``high``), drawn as a
band clipped to the plot and named, or the difference between a model and its measurement when
the chart asks for it (``encoding.compare``).
"""

from __future__ import annotations

import re

from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

X = [f"2026-09-10T{h:02d}:00:00+00:00" for h in range(8)]
MEASURED = [10.0, 12.0, 15.0, 20.0, 20.0, 18.0, 14.0, 11.0]
SIGMA = 1.5


def _spec(model: dict | None = None, **top):
    series = [{"name": "Flow", "unit": "kg/s", "x": X, "y": MEASURED}]
    if model is not None:
        # The model stops early, as a model that was started late or stopped does.
        series.append({"name": "Flow model", "unit": "kg/s", "x": X[:6], "y": [v * 0.5 for v in MEASURED[:6]],
                       "role": "simulated", "counterpart_of": "Flow", **model})
    return {"schema_version": "2.0", "kind": "line", "title": "Flow", "data": {"series": series}, **top}


def _filled(svg: str) -> list[str]:
    """Every filled shape in the plot that is not a mark of a reading: polygons and filled paths."""
    return re.findall(r"<polygon\b[^>]*>", svg)


def _box(points: str) -> tuple[float, float, float, float]:
    xy = [tuple(float(v) for v in p.split(",")) for p in points.split()]
    xs, ys = [p[0] for p in xy], [p[1] for p in xy]
    return min(xs), min(ys), max(xs), max(ys)


def test_a_model_beside_its_measurement_with_no_range_shades_nothing():
    out = render_spec(_spec(model={}), width=720)
    assert _filled(out.svg) == []
    assert out.svg.count("<polyline") >= 2  # both lines are still drawn


def test_a_series_with_a_declared_range_has_exactly_one_band_as_tall_as_the_range():
    model = [v * 0.5 for v in MEASURED[:6]]
    out = render_spec(_spec(model={"low": [v - SIGMA for v in model], "high": [v + SIGMA for v in model],
                                   "band_label": "±1σ"}), width=720)
    shapes = _filled(out.svg)
    assert len(shapes) == 1 and 'class="axk-band"' in shapes[0] and 'data-series="Flow model"' in shapes[0]
    points = re.search(r'points="([^"]+)"', shapes[0]).group(1)
    xy = [tuple(float(v) for v in p.split(",")) for p in points.split()]
    half = len(xy) // 2
    top, bottom = xy[:half], list(reversed(xy[half:]))
    # The band is value ± sigma at every point: a constant height, 2 sigma on the value scale.
    # (the pixels per unit are read off the model's own line: 5 at the first point, 10 at the fourth)
    line = [[tuple(float(v) for v in p.split(",")) for p in pts.split()]
            for pts in re.findall(r'<polyline[^>]*points="([^"]+)"', out.svg)]
    drawn = next(pl for pl in line if len(pl) == 6)
    px_per_unit = (drawn[0][1] - drawn[3][1]) / 5.0
    for (xa, ya), (xb, yb) in zip(top, bottom, strict=True):
        assert xa == xb and abs((yb - ya) - 2 * SIGMA * px_per_unit) < 0.6
    # It is clipped to the plot, with the lines.
    assert re.search(r'<g class="axk-marks" clip-path="url\(#[^"]+\)">.*axk-band', out.svg, re.S)
    # And it is named, where a reader and a crosshair find it.
    assert "±1σ" in shapes[0] or "<title>Flow model (simulated) ±1σ</title>" in out.svg
    assert out.readout["series"][1]["band_label"] == "±1σ"


def test_a_range_that_is_not_finite_is_no_band():
    nan = float("nan")
    out = render_spec(_spec(model={"low": [nan] * 6, "high": [None] * 6}), width=720)
    assert _filled(out.svg) == []


def test_the_divergence_is_shaded_only_when_the_chart_asks_for_it_and_is_named():
    assert _filled(render_spec(_spec(model={}), width=720).svg) == []
    out = render_spec(_spec(model={}, encoding={"compare": True}), width=720)
    shapes = _filled(out.svg)
    assert len(shapes) == 1 and 'class="axk-divergence"' in shapes[0] and 'data-series="' in shapes[0]
    # Inside the marks, clipped with the lines and before them, so a page moves and clips it with them.
    marks = re.search(r'<g class="axk-marks" clip-path="url\(#[^"]+\)">(.*?)<g class="axk-labels"', out.svg, re.S).group(1)
    assert marks.index("axk-divergence") < marks.index("<polyline")
    # Named: on the shape, and in the readout.
    assert re.search(r'axk-divergence[^>]*>\s*<title>Difference between [^<]+ and [^<]+</title>', out.svg)
    (said,) = out.readout["divergence"]
    assert set(said) == {"series", "against", "label"} and said["label"].startswith("Difference between ")


def test_on_a_log_axis_no_filled_shape_leaves_the_plot_box_s_clip():
    spec = _spec(model={"low": [0.0001] * 6, "high": [900.0] * 6}, encoding={"compare": True})
    spec["axes"] = {"y": {"type": "log"}}
    out = render_spec(spec, width=720)
    assert _filled(out.svg)
    before_marks = out.svg[: out.svg.index('<g class="axk-marks"')]
    assert "<polygon" not in before_marks


def test_a_note_under_a_narrow_picture_is_wrapped_inside_it():
    spec = _spec(model={})
    spec["axes"] = {"y": {"type": "log"}}
    for s in spec["data"]["series"]:
        s["y"] = [0.0, *s["y"][1:]]
    out = render_spec(spec, width=300)
    notes = re.findall(r'<text x="([\d.]+)"[^>]*font-style="italic">([^<]+)</text>', out.svg)
    assert len(notes) >= 2 and "at or below zero" in " ".join(t for _, t in notes)
    for x, text in notes:
        assert float(x) + len(text) * 11 * 0.56 <= 300, text
