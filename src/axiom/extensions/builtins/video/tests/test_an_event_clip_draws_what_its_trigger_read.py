# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-041: a clip draws what its trigger read (spec-video §Proof, §Design, Clips).

A trigger's ``proof()`` is a list of marks in fractions of the frame, each with a role;
the clip draws each role in one color, holds a trigger's marks until it reads its next
frame, and draws those of the clip's attachment and of the attachments it is ``on``,
and no other. The scene is a flat gray room, 640x360, so a drawn pixel is easy to tell.
"""

from __future__ import annotations

import numpy as np
import pytest

from axiom.extensions.builtins.video import clips as vclips
from axiom.extensions.builtins.video import drawing
from axiom.extensions.builtins.video.proof import ROLES, Box, Cells, Point, Proof

from .clipping import KeepingEncoder, play, settings
from .scenes import T0, frames

pytestmark = pytest.mark.acceptance("VID-041")

GRAY = 100
#: Away from the time panel in the top left.
LOWER_RIGHT = (0.5, 0.5, 0.9, 0.9)
LOWER_LEFT = (0.1, 0.6, 0.3, 0.9)


def _room(n=100):
    return list(frames(n, size=(640, 360), background=GRAY, noise=0.0))


def _clip(state_dir, events, proofs, *, upstreams=None, **overrides):
    encoder = KeepingEncoder()
    maker = vclips.ClipMaker(
        "cam-1",
        state_dir=state_dir,
        settings=settings(width=640, **overrides),
        encoder=encoder,
    )
    maker.start()
    play(maker, _room(), events=events, proofs=proofs, upstreams=upstreams)
    maker.close()
    (clip,) = encoder.clips
    return clip, maker


def _px(image, x, y):
    """The pixel at fractions ``(x, y)`` of the image."""
    h, w = image.shape[:2]
    return tuple(int(v) for v in image[round(y * h), round(x * w)])


def test_a_box_is_drawn_in_its_roles_color_where_its_bounds_say(state_dir):
    proof = Proof(marks=(Box(LOWER_RIGHT, "found", "door: open"),))
    clip, _ = _clip(state_dir, {30: [("a", ("occurred", "m1"))]}, {20: [("a", proof)]})
    frame = clip.frames[5]
    assert _px(frame, 0.5, 0.7) == drawing.COLORS["found"]  # its left edge
    assert _px(frame, 0.7, 0.7) == (GRAY, GRAY, GRAY)  # an outline, not a fill


def test_each_role_has_its_own_color():
    assert set(drawing.COLORS) == set(ROLES)
    assert len(set(drawing.COLORS.values())) == len(ROLES)
    assert drawing.BORDER not in drawing.COLORS.values()


def test_cells_fill_their_part_of_the_box_half_transparent(state_dir):
    grid = np.array([[True, False], [False, True]])
    proof = Proof(marks=(Cells(LOWER_RIGHT, grid, "found"),))
    clip, _ = _clip(state_dir, {30: [("a", ("occurred", "m1"))]}, {20: [("a", proof)]})
    frame = clip.frames[5]
    green = np.array(drawing.COLORS["found"], dtype=float)
    half = tuple(int(round(v)) for v in (GRAY + green) / 2)
    filled = _px(frame, 0.6, 0.6)
    assert all(abs(a - b) <= 2 for a, b in zip(filled, half, strict=True))
    assert _px(frame, 0.8, 0.6) == (GRAY, GRAY, GRAY)
    assert all(abs(a - b) <= 2 for a, b in zip(_px(frame, 0.8, 0.8), half, strict=True))


def test_a_point_is_a_cross_at_its_place(state_dir):
    proof = Proof(marks=(Point((0.7, 0.7), "missed", "red 12 px"),))
    clip, _ = _clip(state_dir, {30: [("a", ("occurred", "m1"))]}, {20: [("a", proof)]})
    assert _px(clip.frames[5], 0.7, 0.7) == drawing.COLORS["missed"]


def test_marks_are_held_until_the_trigger_reads_its_next_frame(state_dir):
    first = Proof(marks=(Box(LOWER_LEFT, "found"),))
    second = Proof(marks=(Box(LOWER_RIGHT, "found"),))
    clip, _ = _clip(
        state_dir, {30: [("a", ("occurred", "m1"))]}, {20: [("a", first)], 40: [("a", second)]}
    )
    green = drawing.COLORS["found"]
    # The clip runs from 2.0 s, five frames a second: frame 9 is 3.8 s, frame 10 is 4.0 s.
    assert _px(clip.frames[9], 0.1, 0.75) == green and _px(clip.frames[9], 0.5, 0.75) != green
    assert _px(clip.frames[10], 0.1, 0.75) != green and _px(clip.frames[10], 0.5, 0.75) == green


def test_a_frame_before_the_first_reading_has_no_marks(state_dir):
    proof = Proof(marks=(Box(LOWER_RIGHT, "found"),))
    clip, _ = _clip(state_dir, {30: [("a", ("occurred", "m1"))]}, {25: [("a", proof)]})
    green = drawing.COLORS["found"]
    assert _px(clip.frames[2], 0.5, 0.7) != green  # 2.4 s, before the reading at 2.5 s
    assert _px(clip.frames[3], 0.5, 0.7) == green  # 2.6 s


def test_a_clip_draws_its_triggers_marks_and_those_it_is_on_and_no_other(state_dir):
    own = Proof(marks=(Box((0.6, 0.5, 0.7, 0.6), "found"),))
    upstream = Proof(marks=(Box(LOWER_LEFT, "watched"),))
    other = Proof(marks=(Box((0.75, 0.75, 0.95, 0.95), "zone"),))
    clip, _ = _clip(
        state_dir,
        {30: [("a", ("occurred", "m1"))]},
        {20: [("a", own), ("b", upstream), ("c", other)]},
        upstreams={"a": ("b",)},
    )
    frame = clip.frames[5]
    assert _px(frame, 0.6, 0.55) == drawing.COLORS["found"]
    assert _px(frame, 0.1, 0.75) == drawing.COLORS["watched"]
    assert _px(frame, 0.75, 0.85) == (GRAY, GRAY, GRAY)


def test_a_mark_that_does_not_fit_is_dropped_and_counted_and_the_rest_drawn(state_dir):
    proof = Proof(
        marks=(
            Box((0.5, 0.5, 0.4, 0.9), "found"),  # inside out
            Box((0.2, 0.5, 1.4, 0.9), "found"),  # out of the frame
            Box(LOWER_LEFT, "sparkly"),  # no such role
            Cells(LOWER_LEFT, np.zeros((2, 2, 2), dtype=bool), "found"),  # not 2-D
            Box(LOWER_RIGHT, "zone"),
        )
    )
    clip, maker = _clip(state_dir, {30: [("a", ("occurred", "m1"))]}, {20: [("a", proof)]})
    assert maker.health()["marks_dropped"] == 4
    assert _px(clip.frames[5], 0.5, 0.7) == drawing.COLORS["zone"]


def test_without_overlay_the_marks_go_and_the_time_stays(state_dir):
    proof = Proof(marks=(Box(LOWER_RIGHT, "found"),), lines=("one", "two"))
    clip, _ = _clip(
        state_dir, {30: [("a", ("occurred", "m1"))]}, {20: [("a", proof)]}, overlay=False
    )
    frame = clip.frames[5]
    assert _px(frame, 0.5, 0.7) == (GRAY, GRAY, GRAY)
    assert max(frame[3, 3]) < GRAY  # the time panel, darker than the room


def test_a_proofs_lines_make_the_panel_taller(state_dir):
    bare, _ = _clip(state_dir, {30: [("a", ("occurred", "m1"))]}, {})
    lined, _ = _clip(
        state_dir,
        {30: [("a", ("occurred", "m2"))]},
        {20: [("a", Proof(lines=("tpnt: inserted", "epnt: parked")))]},
    )

    def panel_rows(image):
        return int(np.count_nonzero(image[:, 2, 0] < GRAY))

    assert panel_rows(lined.frames[5]) > panel_rows(bare.frames[5]) > 0


def test_the_frame_has_a_red_border_while_its_event_is_in_progress(state_dir):
    clip, _ = _clip(
        state_dir,
        {20: [("a", ("started", "e1"))], 40: [("a", ("ended", "e1"))]},
        {},
    )
    # The clip runs from 1.0 s: frame 0 is before started, frame 5 (2.0 s) to 15 (4.0 s) in it.
    bottom = lambda image: tuple(int(v) for v in image[-1, image.shape[1] // 2])  # noqa: E731
    assert bottom(clip.frames[0]) == (GRAY, GRAY, GRAY)
    assert bottom(clip.frames[5]) == drawing.BORDER == bottom(clip.frames[15])
    assert bottom(clip.frames[16]) == (GRAY, GRAY, GRAY)


def test_the_time_line_names_the_time_to_a_tenth_and_the_source():
    ts = T0.replace(second=2, microsecond=340000).isoformat()
    assert vclips.time_line(ts, "cam-1") == "2026-11-10 12:00:02.3 UTC  cam-1"


def test_every_printable_character_has_a_glyph_of_its_own():
    glyphs = {chr(c): drawing.glyph(chr(c)) for c in range(32, 127)}
    assert all(g.shape == (7, 5) and g.dtype == bool for g in glyphs.values())
    assert not glyphs[" "].any() and all(g.any() for c, g in glyphs.items() if c != " ")
    assert len({g.tobytes() for g in glyphs.values()}) == 95
    assert np.array_equal(drawing.glyph("é"), drawing.glyph("?"))
