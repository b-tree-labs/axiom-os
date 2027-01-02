# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What a figure says to its reader is in the reader's words.

A figure's notes and its provenance line are read by the person looking at the
chart. They say what happened and what to do, and they do not name the storage
tier the readings were served from or the platform's own configuration objects.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from axiom.extensions.builtins.scidisplay.chart_svg import Series, render_svg
from axiom.extensions.builtins.scidisplay.node_figure_source import NodeFigureSource
from axiom.extensions.builtins.scidisplay.tests.test_a_figure_is_drawn_from_a_nodes_gold import (
    FakeDoor,
)

T0 = datetime(2026, 3, 10, tzinfo=UTC)
INTERNAL = re.compile(r"channel map|\b(?:bronze|silver|gold)\b", re.I)


def _line(name: str, unit: str, base: float) -> Series:
    return Series(name=name, unit=unit, mark="line",
                  points=[(T0 + timedelta(minutes=i), base + i) for i in range(6)])


def _text(svg: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", svg))


def test_a_series_left_out_for_want_of_a_unit_says_what_happened_and_what_to_do():
    svg = render_svg([_line("inlet", "degC", 20), _line("flow", "L/min", 3), _line("probe", "", 1)],
                     title="t", secondary_unit="L/min")
    text = _text(svg)
    assert "not drawn: probe" in text
    assert "no unit is recorded for it" in text
    assert "chart it on its own" in text
    assert not INTERNAL.search(text)


def test_a_series_drawn_without_a_unit_says_so_plainly():
    svg = render_svg([_line("inlet", "degC", 20), _line("probe", "", 21)], title="t")
    text = _text(svg)
    assert "probe" in text and "no unit recorded" in text
    assert not INTERNAL.search(text)


def test_a_node_figure_names_its_site_and_bucket_and_no_storage_tier():
    fig = NodeFigureSource(FakeDoor()).figure("site-a", ["loop:T1"])
    assert not INTERNAL.search(_text(fig["svg"]))
    assert "site-a" in _text(fig["svg"])
    assert all(not INTERNAL.search(note) for note in fig["notes"])
