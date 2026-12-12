# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-034 and VID-036: ``color-marker`` reads which zone each marker is in, ``elsewhere``, or
that it is not seen, and nothing else is ever read as a marker.

The scenes are ``markers.py``'s: a dim blue-gray view with gray clutter from black to
white, a clock in the corner, and markers placed per segment. The set names two
markers, ``red`` (a range that wraps through hue 0) and ``neon``, and two zones,
``left`` and ``right``, with room between them that is in neither.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from axiom.extensions.builtins.video.color_marker import ColorMarkerTrigger
from axiom.extensions.builtins.video.frame import Frame

from .markers import (
    AT_LEFT,
    AT_LEFT_LOW,
    AT_RIGHT,
    BETWEEN,
    BLUE,
    NEON,
    ORANGE_RED,
    OUTSIDE,
    RED,
    Segment,
    marker_scene,
    marker_set_manifest,
    write_marker_set,
)
from .marking import last, of, run, trigger_for
from .scenes import T0


@pytest.fixture
def markers(tmp_path):
    return write_marker_set(tmp_path / "markers.json")


def _read(path, *segments, **settings):
    trigger = trigger_for(path, **settings)
    events = run(trigger, marker_scene(*segments))
    return trigger, events


def test_a_marker_reads_the_zone_it_is_in(markers):
    trigger, events = _read(markers, Segment(10, {"red": AT_LEFT, "neon": AT_RIGHT}))
    assert last(trigger, "red")["state"] == "left"
    assert last(trigger, "neon")["state"] == "right"
    (first,) = of(events, "red")
    assert first.kind == "occurred" and first.detail["first"] is True
    assert first.detail["state"] == "left"


def test_a_marker_in_no_zone_reads_elsewhere(markers):
    trigger, _ = _read(markers, Segment(10, {"red": BETWEEN}))
    assert last(trigger, "red")["state"] == "elsewhere"


def test_a_marker_out_of_view_or_outside_the_bounds_is_not_seen(markers):
    trigger, events = _read(markers, Segment(10, {"red": OUTSIDE}))
    for name in ("red", "neon"):
        row = last(trigger, name)
        assert row["state"] == "unknown" and row["reasons"] == ["unseen"]
        assert row["label"] is None and row["pixels"] == 0
    assert events == [], "nothing is reported before a zone is"


def test_a_patch_smaller_than_min_pixels_is_not_the_marker(tmp_path):
    big = marker_set_manifest()
    big["markers"][0]["min_pixels"] = 400
    trigger, _ = _read(write_marker_set(tmp_path / "m.json", big), Segment(10, {"red": AT_LEFT}))
    row = last(trigger, "red")
    assert row["state"] == "unknown" and row["reasons"] == ["unseen"]
    assert 30 < row["pixels"] < 400, "the patch is measured, and too small to count"


def test_a_red_range_wraps_through_zero(markers):
    """One range, 330° to 20°: a red at about 346° and one at about 5° are both red."""
    for color in (RED, ORANGE_RED):
        trigger, _ = _read(markers, Segment(10, {"red": AT_LEFT}, colors={"red": color}))
        assert last(trigger, "red")["state"] == "left", color


@pytest.mark.parametrize("color", [BLUE, NEON], ids=["blue", "the other marker"])
def test_a_thing_of_another_color_is_never_read_as_the_marker(markers, color):
    trigger, events = _read(markers, Segment(10, things=((AT_LEFT, color),)))
    assert last(trigger, "red")["state"] == "unknown"
    assert last(trigger, "red")["pixels"] == 0
    assert not of(events, "red")


def test_grays_from_black_to_white_match_no_marker(markers):
    """The clutter is gray at 15, 90, 160 and 245; the clock is random grays: none has a hue."""
    trigger, _ = _read(markers, Segment(20))
    for name in ("red", "neon"):
        assert last(trigger, name)["pixels"] == 0


def test_a_masked_marker_is_not_seen(tmp_path):
    path = write_marker_set(
        tmp_path / "m.json", masks=[[0.0, 0.0, 0.2, 0.08], [0.18, 0.30, 0.27, 0.60]]
    )
    trigger, _ = _read(path, Segment(10, {"red": AT_LEFT}))
    assert last(trigger, "red")["reasons"] == ["unseen"]


def test_the_largest_patch_is_the_marker_and_patches_counts_them(markers):
    smaller = (0.31, 0.50, 0.33, 0.62)  # in the left zone, and above min_pixels
    trigger, _ = _read(markers, Segment(10, {"red": AT_RIGHT}, things=((smaller, RED),)))
    row = last(trigger, "red")
    assert row["state"] == "right", "the larger patch decides"
    assert row["patches"] == 2


def test_a_marker_broken_by_a_thin_gap_is_one_patch(markers):
    """A ripple or a thin occluder across a marker: one working pixel of background."""
    gap = (0.20, 80 / 180, 0.24, 82 / 180)  # frame rows 80 and 81: working row 40, across AT_LEFT
    whole, _ = _read(markers, Segment(10, {"red": AT_LEFT}))
    broken, _ = _read(markers, Segment(10, {"red": AT_LEFT}, things=((gap, (55.0, 85.0, 105.0)),)))
    assert last(broken, "red")["patches"] == 1
    assert last(broken, "red")["state"] == "left"
    assert last(broken, "red")["pixels"] > 0.8 * last(whole, "red")["pixels"]


def test_its_position_is_the_patch_centre_in_fractions_of_the_frame(markers):
    trigger, _ = _read(markers, Segment(10, {"red": AT_LEFT_LOW}))
    x, y = last(trigger, "red")["position"]
    assert x == pytest.approx(0.32, abs=0.01) and y == pytest.approx(0.55, abs=0.01)


def test_a_4k_frame_is_read_at_the_working_size(tmp_path):
    path = write_marker_set(tmp_path / "m.json", working_size=[960, 540])
    trigger = trigger_for(path, sample_s=0.5, dwell_s=1.0)
    scene = marker_scene(
        Segment(2.5, {"red": AT_LEFT, "neon": AT_RIGHT}), size=(3840, 2160), noise=0
    )
    run(trigger, scene)
    assert last(trigger, "red")["state"] == "left"
    assert last(trigger, "neon")["state"] == "right"
    assert trigger.health()["analysis"] == {"working_size": [960, 540], "factor": 4}


def test_every_event_says_what_it_read_and_that_it_is_a_heuristic(markers):
    trigger, events = _read(markers, Segment(10, {"red": AT_LEFT}))
    (event,) = of(events, "red")
    assert event.trigger == "color-marker@0.1.0"
    assert event.incident_key.startswith("cam-1:color-marker@0.1.0:red-status-")
    assert event.score is None, "a size is not a confidence"
    assert event.sensitivity == "internal"
    detail = event.detail
    assert detail["marker"] == "red" and detail["state"] == "left" and detail["reasons"] == []
    assert detail["method"] == "color_patch" and detail["heuristic"] is True
    assert (detail["marker_set"], detail["marker_version"]) == ("test-markers", "2026-12-03.1")
    assert len(detail["position"]) == 2 and detail["pixels"] >= 30 and detail["patches"] == 1
    json.dumps(event.as_dict())


def test_it_describes_itself_as_a_heuristic():
    assert ColorMarkerTrigger.name == "color-marker"
    assert "heuristic" in ColorMarkerTrigger.description


def test_frames_between_samples_are_skipped(markers):
    trigger, _ = _read(markers, Segment(10, {"red": AT_LEFT}), sample_s=2.0)
    health = trigger.health()
    assert health["frames"] == 20 and health["matched"] == 5


def test_a_frame_of_one_flat_color_reads_nothing_and_raises_nothing(markers):
    trigger = trigger_for(markers)
    array = np.zeros((180, 320, 3), dtype=np.uint8)
    frame = Frame("cam-1", T0.isoformat(), 0.0, 0, "s1", array)
    assert list(trigger.observe(frame)) == []
    assert last(trigger, "red")["reasons"] == ["exposure"]
