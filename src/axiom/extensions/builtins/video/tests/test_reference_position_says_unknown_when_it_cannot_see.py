# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-052: ``reference-position`` reads ``unknown``, with the reason, when it cannot say
where the picture is: nothing in the box matches well enough (``unmatched``), the best
place is at the box's edge so the picture may be partly out of it (``edge``), or the box has
no contrast at all (``flat``, a dark or blank view). It never reports a position it did not
match, and it says the last place it read.
"""

from __future__ import annotations

from .positions import SIZE, centre, scene, slider_set, trigger_for, watch


def test_with_nothing_to_match_it_reads_unknown_unmatched(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    seen, _ = watch(trigger, scene([100.0] * 10 + [None] * 10))
    row = seen[-1][1]
    assert row["state"] == "unknown" and "unmatched" in row["reasons"]
    assert row["position"] is None
    assert abs(row["last_read"]["position"][1] - centre(100.0)) * SIZE[1] < 0.2


def test_a_picture_half_out_of_the_box_reads_unknown_edge(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    seen, _ = watch(trigger, scene([-5.0] * 10))  # the box starts at row 10: the slider is cut
    row = seen[-1][1]
    assert row["state"] == "unknown" and row["reasons"][:2] == ["unmatched", "edge"]


def test_a_dark_view_reads_unknown_flat(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    seen, _ = watch(trigger, scene([None] * 10, background=4.0, noise=0.0, gradient=0.0))
    row = seen[-1][1]
    assert row["state"] == "unknown" and row["reasons"] == ["flat"]


def test_a_faint_picture_reads_unknown_rather_than_a_guess(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set", min_match=0.9))
    seen, _ = watch(trigger, scene([100.0] * 10, contrast=0.05, noise=6.0))
    assert seen[-1][1]["state"] == "unknown"


def test_it_has_read_nothing_until_its_first_sample(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    row = trigger.health()["items"]["slider"]
    assert row["state"] == "unknown" and row["reasons"] == ["unread"] and row["last_read"] is None
