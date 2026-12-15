# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-036: a frame whose exposure fails the guards reads ``unknown``, reason ``exposure``,
for every marker, whatever color is in it; a reported zone it leaves goes ``unknown``,
never ``changing``.
"""

from __future__ import annotations

import pytest

from .markers import AT_LEFT, AT_RIGHT, Segment, marker_scene, write_marker_set
from .marking import last, of, run, trigger_for, watch
from .matching import kinds


@pytest.fixture
def markers(tmp_path):
    return write_marker_set(tmp_path / "markers.json")


@pytest.mark.parametrize("gain", [0.12, 4.0], ids=["dark", "washed out"])
def test_bad_exposure_reads_unknown_for_every_marker(markers, gain):
    trigger = trigger_for(markers)
    run(trigger, marker_scene(Segment(10, {"red": AT_LEFT, "neon": AT_RIGHT}, gain=gain)))
    for name in ("red", "neon"):
        row = last(trigger, name)
        assert row["state"] == "unknown" and row["reasons"] == ["exposure"]
        assert row["label"] is None
        assert row["pixels"] is None, "under a failed guard nothing was measured"


def test_lights_out_after_a_zone_is_reported_is_unknown_not_a_move(markers):
    trigger = trigger_for(markers)
    scene = marker_scene(
        Segment(8, {"red": AT_LEFT}),
        Segment(6, {"red": AT_LEFT}, gain=0.12),
        Segment(8, {"red": AT_LEFT}),
    )
    seen, events = watch(trigger, scene, "red")
    dark = {(state, reasons) for t, state, reasons in seen if 11.0 <= t < 14.0}
    assert dark == {("unknown", ("exposure",))}
    events = of(events, "red")
    assert kinds(events) == ["occurred", "started", "ended"]
    assert events[-1].detail["returned"] is True
