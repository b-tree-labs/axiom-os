# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A figure source may keep a chart's place instead of answering data.

It answers ``{"placeholder": "<what the chart waits for>"}``. The chart is drawn as its title
over an empty frame with that sentence centred, the picture says ``data-placeholder="true"``,
and nothing is declared that needs data: no control, no readout, no marks.
"""

from __future__ import annotations

import re

import pytest

from axiom.extensions.builtins.scidisplay import unified_spec as us
from axiom.extensions.builtins.scidisplay.chart_kinds import render_spec

WAITS = "Needs the model's predictions, which this site does not serve yet, and will be drawn when it does."


def _doc(kind: str) -> dict:
    return {"schema_version": us.SCHEMA_VERSION, "id": f"slot-{kind}", "kind": kind, "title": "Predicted level",
            "subtitle": "from the model", "data": {"verb": {"name": "test.slot", "params": {}}}}


@pytest.mark.parametrize("kind", ["line", "bar", "scatter", "kpi", "state"])
@pytest.mark.parametrize("width", [260, 900])
def test_a_kept_place_is_an_empty_frame_that_says_what_it_waits_for(kind: str, width: int) -> None:
    drawn = render_spec(_doc(kind), width=width, resolve=lambda *_: {"placeholder": WAITS})
    svg = drawn.svg
    assert f'data-kind="{kind}" data-placeholder="true"' in svg
    assert "Predicted level" in svg
    lines = re.findall(r'<tspan class="axk-placeholder-line" x="([\d.]+)" y="([\d.]+)">([^<]*)</tspan>', svg)
    assert " ".join(text for _, _, text in lines).replace("&#x27;", "'") == WAITS
    assert all(float(x) == width / 2 for x, _, _ in lines) and 'text-anchor="middle"' in svg
    # Every line is inside the picture and inside the frame.
    height = float(re.search(r'<svg[^>]* height="(\d+)"', svg).group(1))
    frame = re.search(r'class="axk-placeholder-frame" x="[\d.]+" y="([\d.]+)" width="[\d.]+" height="([\d.]+)"', svg)
    top, bottom = float(frame.group(1)), float(frame.group(1)) + float(frame.group(2))
    assert bottom <= height
    assert all(top < float(y) < bottom for _, y, _ in lines)
    assert "<path" not in svg and "<circle" not in svg and "<line" not in svg
    assert drawn.controls == [] and drawn.readout is None and drawn.notes == []


def test_a_chart_with_data_says_nothing_of_a_placeholder() -> None:
    doc = {**_doc("line"), "data": {"series": [{"name": "Level", "unit": "m", "x": [0, 1, 2], "y": [1, 2, 3]}]}}
    assert "data-placeholder" not in render_spec(doc, width=600).svg
