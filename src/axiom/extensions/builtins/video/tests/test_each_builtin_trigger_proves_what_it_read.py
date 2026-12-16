# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-041: ``motion``, ``reference-match`` and ``color-marker`` say what they read.

spec-video §Design, Clips, *What each built-in trigger proves*. Each proof is checked
on the trigger's own scenes: the marks sit where the scene put what the trigger
should have found, with the role that says whether it found it.
"""

from __future__ import annotations

import numpy as np
import pytest

from axiom.extensions.builtins.video.motion import MotionTrigger
from axiom.extensions.builtins.video.proof import Box, Cells, Point, Proof

from . import marking, matching
from .markers import AT_LEFT, LEFT, RIGHT, marker_scene, write_marker_set
from .markers import Segment as MarkerSegment
from .scenes import DOOR, Segment, crossing, door_reference_set, door_scene

pytestmark = pytest.mark.acceptance("VID-041")


def _of(proof: Proof, kind: type, role: str | None = None) -> list:
    return [m for m in proof.marks if isinstance(m, kind) and (role is None or m.role == role)]


def _centre(cells: Cells) -> tuple[float, float]:
    """Where a grid's true cells are, as fractions of the frame."""
    x0, y0, x1, y1 = cells.bounds
    rows, cols = np.nonzero(cells.grid)
    gh, gw = cells.grid.shape
    return (
        x0 + (cols.mean() + 0.5) / gw * (x1 - x0),
        y0 + (rows.mean() + 0.5) / gh * (y1 - y0),
    )


def _close(a, b, tol=0.03):
    return all(abs(x - y) <= tol for x, y in zip(a, b, strict=True))


# ---- motion ---------------------------------------------------------------------------


def test_motion_has_nothing_to_say_before_its_first_frame():
    trigger = MotionTrigger({})
    trigger.start()
    assert trigger.proof() is None


def test_motion_says_it_is_learning_while_it_learns():
    trigger = MotionTrigger({})
    trigger.start()
    for frame in crossing(5):
        trigger.observe(frame)
    proof = trigger.proof()
    assert any("learning" in line for line in proof.lines)
    assert _of(proof, Box, "watched")


def test_motion_marks_the_pixels_that_changed_where_the_square_is():
    trigger = MotionTrigger({"min_area": 0.02})
    trigger.start()
    for frame in crossing(31):  # the square is at x 60..110, y 60..110 of 320x180 at frame 30
        trigger.observe(frame)
    proof = trigger.proof()
    (watched,) = _of(proof, Box, "watched")
    assert watched.bounds == (0.0, 0.0, 1.0, 1.0)
    (changed,) = _of(proof, Cells, "found")
    x, y = _centre(changed)
    assert 0.15 <= x <= 0.36 and 0.38 <= y <= 0.56
    assert any("changed" in line and "opens at 2.0%" in line for line in proof.lines)


def test_motion_marks_a_quiet_frame_missed_and_its_roi_watched():
    trigger = MotionTrigger({"roi": "160,0,160,180"})
    trigger.start()
    for frame in crossing(31):  # the square is in the left half
        trigger.observe(frame)
    proof = trigger.proof()
    (watched,) = _of(proof, Box, "watched")
    assert watched.bounds == (0.5, 0.0, 1.0, 1.0)
    assert _of(proof, Cells, "missed") and not _of(proof, Cells, "found")


def test_motion_gives_the_same_proof_until_it_reads_another_frame():
    trigger = MotionTrigger({})
    trigger.start()
    for frame in crossing(25):
        trigger.observe(frame)
    assert trigger.proof() is trigger.proof()


# ---- reference-match ------------------------------------------------------------------


@pytest.fixture
def doors(tmp_path):
    return door_reference_set(tmp_path / "doors")


def test_reference_match_marks_a_region_found_with_its_label(doors):
    trigger = matching.trigger_for(doors)
    matching.run(trigger, door_scene(Segment(20, "open")))
    proof = trigger.proof()
    (region,) = _of(proof, Box, "found")
    assert _close(region.bounds, DOOR, 0.01)
    assert region.label.startswith("door: open")
    assert _of(proof, Box, "watched") and _of(proof, Box, "masked")
    assert any(line.startswith("door: open") for line in proof.lines)


def test_reference_match_marks_a_region_it_cannot_read_missed_with_the_reason(doors):
    trigger = matching.trigger_for(doors)
    matching.run(trigger, door_scene(Segment(20, "stranger")))
    proof = trigger.proof()
    (region,) = _of(proof, Box, "missed")
    assert "neither" in region.label
    assert not _of(proof, Box, "found")


# ---- color-marker ---------------------------------------------------------------------


@pytest.fixture
def marker_set(tmp_path):
    return write_marker_set(tmp_path / "markers.json")


def test_color_marker_marks_the_zones_and_where_each_marker_is(marker_set):
    trigger = marking.trigger_for(marker_set)
    marking.run(trigger, marker_scene(MarkerSegment(10, {"red": AT_LEFT})))
    proof = trigger.proof()
    zones = {m.label: m.bounds for m in _of(proof, Box, "zone")}
    assert zones == {"left": LEFT, "right": RIGHT}
    assert _of(proof, Box, "watched") and _of(proof, Box, "masked")
    (point,) = _of(proof, Point, "found")
    centre = ((AT_LEFT[0] + AT_LEFT[2]) / 2, (AT_LEFT[1] + AT_LEFT[3]) / 2)
    assert _close(point.at, centre, 0.02) and point.label.startswith("red")
    (cells,) = _of(proof, Cells, "found")
    assert _close(_centre(cells), centre, 0.03)
    assert any(line.startswith("red: left") for line in proof.lines)
    assert any(line.startswith("neon: unknown") and "unseen" in line for line in proof.lines)


def test_color_marker_marks_a_patch_too_small_missed(marker_set):
    trigger = marking.trigger_for(marker_set)
    tiny = (0.20, 0.35, 0.21, 0.37)  # a few working pixels, under min_pixels
    marking.run(trigger, marker_scene(MarkerSegment(4, {"red": tiny})))
    proof = trigger.proof()
    assert not _of(proof, Point, "found")
    assert _of(proof, Point, "missed") or _of(proof, Cells, "missed")
