# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-055: a normalized correlation does not care how bright the place it matches is, so a dim
view (a light turned off, a picture half out of view) can match a picture's shape out of its
noise and read a place that is not there. An item may set ``min_contrast``: a match counts only
where the box shows at least that share of its picture's contrast (the standard deviation of
its luma), and otherwise the item reads ``unknown`` with the reason ``faint``. Without it, a
faint match reads as before.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.video.position_set import PositionSetError, load_position_set

from .positions import SIZE, centre, scene, slider_set, trigger_for, watch


def test_a_faint_match_reads_unknown_faint_when_the_item_asks_for_contrast(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set", min_match=0.8, min_contrast_=0.6))
    seen, _ = watch(trigger, scene([100.0] * 10, contrast=0.3, noise=0.3))
    row = seen[-1][1]
    assert row["state"] == "unknown" and row["reasons"] == ["faint"]
    assert row["position"] is None and row["score"] >= 0.8


def test_the_same_scene_at_full_contrast_reads_where_the_picture_is(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set", min_match=0.8, min_contrast_=0.6))
    seen, _ = watch(trigger, scene([100.0] * 10, contrast=1.0, noise=0.3))
    row = seen[-1][1]
    assert row["state"] == "read"
    assert abs(row["position"][1] - centre(100.0)) * SIZE[1] < 0.2


def test_without_min_contrast_a_faint_match_still_reads(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set", min_match=0.8))
    seen, _ = watch(trigger, scene([100.0] * 10, contrast=0.3, noise=0.3))
    assert seen[-1][1]["state"] == "read"


@pytest.mark.parametrize("bad", [-0.1, "0.5", True])
def test_a_min_contrast_that_is_not_a_share_is_refused(tmp_path, bad):
    with pytest.raises(PositionSetError, match="min_contrast"):
        slider_set(tmp_path / "set", min_contrast_=bad)


def test_the_set_says_its_min_contrast(tmp_path):
    s = slider_set(tmp_path / "set", min_contrast_=0.6)
    assert load_position_set(s.path).items[0].min_contrast == 0.6
    assert load_position_set(slider_set(tmp_path / "plain").path).items[0].min_contrast == 0.0
