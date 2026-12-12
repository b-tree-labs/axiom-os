# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A filed-table group's scatter is zoomed to a box by the one renderer, behind a release flag.

The page sends the box it wants as ``view`` beside the chart and its state; the route hands it to
``charts.render``, which draws the scatter again over that box. The gesture on the page is gated
by the release flag ``chart_scatter_zoom`` (on everywhere): turning it off is the
rollback, because a page that does not offer the gesture never sends a view.

- SZR-1  POST /charts/render draws a filed-table scatter over the view it is sent
- SZR-2  the same chart without a view is drawn whole, and its spec id is the same
- SZR-3  the flag is declared by the charts extension: release, on everywhere, off is the rollback
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from axiom.extensions.builtins.charts.tests.test_charts_read_as_the_verified_principal import (  # noqa: F401
    _registered,
    _spec,
    node,
)
from axiom.extensions.builtins.features.flag_registry import parse_manifest_flags

MANIFEST = Path(__file__).resolve().parents[1] / "axiom-extension.toml"


def _domain(svg: str, axis: str) -> tuple[str, float, float] | None:
    root = svg[: svg.index(">")]
    m = re.search(rf'data-{axis}-domain="(\w+) (\S+) (\S+)"', root)
    return (m.group(1), float(m.group(2)), float(m.group(3))) if m else None


def test_szr1_the_route_draws_a_filed_table_scatter_over_the_view_it_is_sent(node):  # noqa: F811
    _registered(node)
    view = {"x": [150.0, 450.0], "y": [-200.0, -20.0]}
    res = node.client.post("/api/v1/charts/render", json={"spec": _spec(node.state), "width": 900, "view": view})
    assert res.status_code == 200, res.json()
    svg = res.json()["svg"]
    assert _domain(svg, "x") == ("linear", 150.0, 450.0)
    assert _domain(svg, "y") == ("linear", -200.0, -20.0)


def test_szr2_without_a_view_the_chart_is_drawn_whole_and_is_the_same_chart(node):  # noqa: F811
    _registered(node)
    spec = _spec(node.state)
    whole = node.client.post("/api/v1/charts/render", json={"spec": spec, "width": 900}).json()
    zoomed = node.client.post("/api/v1/charts/render",
                              json={"spec": spec, "width": 900, "view": {"x": [150.0, 450.0]}}).json()
    assert _domain(whole["svg"], "x") != ("linear", 150.0, 450.0)
    assert zoomed["spec_id"] == whole["spec_id"]


def test_szr3_the_flag_is_a_release_flag_on_everywhere_and_off_is_the_rollback():
    flags = {f.key: f for f in parse_manifest_flags(tomllib.loads(MANIFEST.read_text()), owner="charts")}
    flag = flags["chart_scatter_zoom"]
    assert flag.kind == "release"
    assert flag.default == "on"
    assert dict(flag.default_by_env) == {"development": "on", "staging": "on", "production": "on"}
    assert flag.owned_by == "@maintainers" and flag.review_by and flag.remove_by
