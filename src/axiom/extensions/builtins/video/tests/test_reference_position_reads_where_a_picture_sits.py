# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-050, VID-051: ``reference-position`` reads where a set's reference picture sits in a
search box, to a fraction of a pixel, and which of its references matched best.

It knows nothing about what is in view: the box, the pictures and the least match are the
consumer's, in a position set it builds. It reports a position in fractions of the frame
(the matched picture's centre) and never what the position means.
"""

from __future__ import annotations

import pytest

from .positions import SIZE, centre, scene, slider_set, trigger_for, watch


@pytest.mark.parametrize("top", [40.0, 75.5, 120.25, 181.0])
def test_it_reads_the_row_the_picture_sits_at_to_a_fraction_of_a_pixel(tmp_path, top):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    seen, _ = watch(trigger, scene([top] * 12))
    row = seen[-1][1]
    assert row["state"] == "read" and row["reasons"] == []
    x, y = row["position"]
    assert abs(y - centre(top)) * SIZE[1] < 0.2  # pixels
    assert row["score"] > 0.95


def test_the_best_of_several_references_wins_and_is_named(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set", tops=(60, 150)))
    seen, _ = watch(trigger, scene([150.0] * 12))
    assert seen[-1][1]["reference"] in ("slider-60.npy", "slider-150.npy")
    assert abs(seen[-1][1]["position"][1] - centre(150.0)) * SIZE[1] < 0.2


def test_it_reads_at_a_working_size_smaller_than_the_frame(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set", k=2))
    seen, _ = watch(trigger, scene([100.0] * 12))
    assert seen[-1][1]["state"] == "read"
    assert abs(seen[-1][1]["position"][1] - centre(100.0)) * SIZE[1] < 1.0
    assert trigger.health()["analysis"] == {"working_size": [160, 120], "factor": 2}


def test_smoothing_reads_a_shimmering_picture_where_it_is_on_average(tmp_path):
    shimmer = [100.0 + (1.5 if i % 2 else -1.5) for i in range(60)]  # 5 Hz, +-1.5 px
    raw = trigger_for(slider_set(tmp_path / "set"), smooth_s=0.0)
    smooth = trigger_for(slider_set(tmp_path / "set2"), smooth_s=0.5)
    raw_rows, _ = watch(raw, scene(shimmer))
    smooth_rows, _ = watch(smooth, scene(shimmer))

    def spread(rows):
        ys = [r["position"][1] * SIZE[1] for t, r in rows[20:] if r["state"] == "read"]
        return max(ys) - min(ys)

    assert spread(raw_rows) > 2.5
    assert spread(smooth_rows) < 1.0
    assert abs(smooth_rows[-1][1]["position"][1] - centre(100.0)) * SIZE[1] < 0.6


def test_it_reads_once_a_sample_on_the_frames_own_clock(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"), sample_s=1.0)
    watch(trigger, scene([100.0] * 31))
    health = trigger.health()
    assert health["frames"] == 31 and health["matched"] == 4  # at 0, 1, 2 and 3 s


def test_its_status_never_shows_a_reading_half_made(tmp_path, monkeypatch):
    """The capture writes the live state from another thread while an item is being read, and a
    consumer takes state "read" with its position and picture as one reading: whatever moment
    the status is taken at, a read item has both, and they are the same reading's."""
    from axiom.extensions.builtins.video import reference_position as rp

    trigger = trigger_for(slider_set(tmp_path / "set", tops=(60, 150)))
    seen: list[dict] = []
    real = rp._ncc

    def ncc_and_look(np, img, unit):
        seen.append(dict(trigger.health()["items"]["slider"]))  # mid-read, as another thread would
        return real(np, img, unit)

    monkeypatch.setattr(rp, "_ncc", ncc_and_look)
    watch(trigger, scene([100.0] * 6 + [150.0] * 6))
    read = [row for row in seen if row["state"] == "read"]
    assert read and all(row["position"] is not None and row["reference"] for row in read)
