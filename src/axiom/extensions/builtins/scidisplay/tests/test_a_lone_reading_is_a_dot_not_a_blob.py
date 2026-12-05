# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A reading that stands alone between two gaps is a dot the size of the line, not a blob.

A lone reading must not vanish: a run of one used to be dropped, and a series read as absent.
It was then drawn as a circle of radius 3.4, which beside a line 1.6 wide read as a bulbous blob
(the owner's word), louder than the line it belongs to. The dot is as wide as the line at least,
so it stays visible, and no wider than one and a half times the line's stroke.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from axiom.extensions.builtins.scidisplay.chart_svg import Series, render_svg

T0 = datetime(2026, 9, 25, tzinfo=UTC)


def _svg(values, **kw):
    points = [(T0 + timedelta(minutes=i), v) for i, v in enumerate(values)]
    return render_svg([Series(name="s", points=points, unit="degC", **kw)], title="t")


def _lone_dots(svg: str) -> list[str]:
    # The run-of-one marks carry no class; the end-label dots do.
    return re.findall(r"<circle cx=\"[\d.]+\" cy=\"[\d.]+\" r=\"[\d.]+\"[^>]*/>", svg)


def _stroke(svg: str) -> float:
    return float(re.search(r'<polyline [^>]*stroke-width="([\d.]+)"', svg).group(1))


def test_a_lone_reading_is_still_drawn():
    svg = _svg((1.0, 2.0, None, 3.0, None, 5.0, 6.0))
    assert len(_lone_dots(svg)) == 1


def test_a_lone_reading_is_no_wider_than_one_and_a_half_strokes():
    svg = _svg((1.0, 2.0, None, 3.0, None, 5.0, 6.0))
    [dot] = _lone_dots(svg)
    diameter = 2 * float(re.search(r'r="([\d.]+)"', dot).group(1))
    stroke = _stroke(svg)
    assert stroke <= diameter <= 1.5 * stroke, (diameter, stroke)


def test_a_modelled_lone_reading_keeps_its_lighter_fill():
    svg = _svg((1.0, 2.0, None, 3.0, None, 5.0, 6.0), modelled=True)
    [dot] = _lone_dots(svg)
    assert 'fill-opacity="0.75"' in dot
