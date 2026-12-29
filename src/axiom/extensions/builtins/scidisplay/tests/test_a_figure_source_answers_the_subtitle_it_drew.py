# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A figure source that drew something other than the document describes says so in the subtitle.

A source may already answer the title (a day's total read over a range). The subtitle is the
same: when a reader set the chart's means to ten minutes, a subtitle still saying half an hour
is a wrong statement printed on the picture.
"""

from __future__ import annotations

from axiom.extensions.builtins.scidisplay import chart_kinds as ck

DOC = {"schema_version": "2.0", "id": "c", "kind": "line", "title": "Temperatures", "subtitle": "30-minute means",
       "data": {"verb": {"name": "x", "params": {}}}}
SERIES = [{"name": "T1", "unit": "degC", "x": ["2026-01-01T00:00:00Z", "2026-01-01T01:00:00Z"], "y": [1.0, 2.0]}]


def _draw(answer):  # noqa: ANN001
    return ck.render_spec(DOC, resolve=lambda doc, data, state: {"series": SERIES, **answer}).svg


def test_the_subtitle_drawn_is_the_one_the_source_answered() -> None:
    assert "30-minute means" in _draw({})
    answered = _draw({"subtitle": "Means of 10 min (opens on 30 min)"})
    assert "Means of 10 min (opens on 30 min)" in answered and "30-minute means" not in answered
