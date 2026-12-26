# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-056: a thing that moves on a known line (a part on a shaft, a slider on a rail) can only
be on that line, so a match beside it is something else that looks alike: a tool held in view,
a part taken apart. An item may set a ``track``, the line it moves on (``from`` and ``to``, in
fractions of the frame) and how far its picture's centre may be from it (``within``, a fraction
of the frame's width). A match farther than that reads ``unknown`` with the reason
``off-track``. Without a track, any place in the box can be read, as before.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.video.position_set import PositionSetError, load_position_set

from .positions import SIZE, centre, scene, slider_set, trigger_for, watch

W, H = SIZE
#: The slider's own column: its centre is at x = 160 (column 140, 40 wide).
ON = {"from": [160 / W, 0.0], "to": [160 / W, 1.0], "within": 6 / W}


def test_a_match_on_the_track_reads(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set", track_=ON))
    seen, _ = watch(trigger, scene([100.0] * 10))
    row = seen[-1][1]
    assert row["state"] == "read"
    assert abs(row["position"][1] - centre(100.0)) * H < 0.2


def test_the_same_picture_beside_the_track_reads_unknown_off_track(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set", track_=ON))
    seen, _ = watch(trigger, scene([100.0] * 10, column=175))  # its centre 35 px to the right
    row = seen[-1][1]
    assert row["state"] == "unknown" and row["reasons"] == ["off-track"]
    assert row["position"] is None and row["score"] > 0.9


def test_a_slanted_track_is_followed_along_its_length(tmp_path):
    # from x 160 at the top to x 180 at the bottom: at the slider's centre row (115) it is at 169.6
    slant = {"from": [160 / W, 0.0], "to": [180 / W, 1.0], "within": 6 / W}
    trigger = trigger_for(slider_set(tmp_path / "set", track_=slant))
    on, _ = watch(trigger, scene([100.0] * 10, column=150))
    assert on[-1][1]["state"] == "read"
    trigger = trigger_for(slider_set(tmp_path / "set2", track_=slant))
    off, _ = watch(trigger, scene([100.0] * 10, column=140))  # 9.6 px off
    assert off[-1][1]["reasons"] == ["off-track"]


def test_without_a_track_a_match_anywhere_in_the_box_reads(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    seen, _ = watch(trigger, scene([100.0] * 10, column=175))
    assert seen[-1][1]["state"] == "read"


@pytest.mark.parametrize(
    "bad",
    [
        {"from": [0.5, 0.0], "to": [0.5, 0.0], "within": 0.02},  # not a line
        {"from": [0.5, 0.0], "to": [0.5, 1.0], "within": -0.01},
        {"from": [0.5, 0.0], "to": [0.5, 1.0]},
        {"from": [0.5], "to": [0.5, 1.0], "within": 0.02},
        {"from": [0.5, 0.0], "to": [1.5, 1.0], "within": 0.02},
        [[0.5, 0.0], [0.5, 1.0]],
    ],
)
def test_a_track_that_is_not_a_line_and_a_distance_is_refused(tmp_path, bad):
    with pytest.raises(PositionSetError, match="track"):
        slider_set(tmp_path / "set", track_=bad)


def test_the_set_says_its_track(tmp_path):
    s = slider_set(tmp_path / "set", track_=ON)
    track = load_position_set(s.path).items[0].track
    assert track is not None and track.within == pytest.approx(6 / W)
    assert load_position_set(slider_set(tmp_path / "plain").path).items[0].track is None
