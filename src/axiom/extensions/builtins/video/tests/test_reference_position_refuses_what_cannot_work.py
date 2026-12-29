# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-054: an attachment or a position set that cannot work is refused when the trigger is
built, naming the setting or the field and its fix; a frame whose size is not a whole
multiple of the set's working size is refused the way ``reference-match`` refuses it.
"""

from __future__ import annotations

import json

import pytest

from axiom.extensions.builtins.video.position_set import PositionSetError
from axiom.extensions.builtins.video.reference_position import ReferencePositionTrigger
from axiom.extensions.builtins.video.triggers import TriggerConfigError

from .positions import frame, picture_at, slider_set


def _build(**config):
    return ReferencePositionTrigger(config)


def test_an_unknown_setting_is_refused_with_the_settings_it_has(tmp_path):
    s = slider_set(tmp_path / "set")
    with pytest.raises(TriggerConfigError) as e:
        _build(position_set=str(s.path), smoothing=1)
    assert "smoothing" in str(e.value) and "smooth_s" in str(e.value)


def test_a_relative_path_is_refused(tmp_path):
    with pytest.raises(TriggerConfigError) as e:
        _build(position_set="set")
    assert "absolute" in str(e.value)


@pytest.mark.parametrize(
    "setting", [{"smooth_s": -1}, {"sample_s": "1"}, {"report_change": 0}, {"heartbeat_s": 0}]
)
def test_a_setting_out_of_range_is_refused(tmp_path, setting):
    s = slider_set(tmp_path / "set")
    with pytest.raises(TriggerConfigError):
        _build(position_set=str(s.path), **setting)


def test_a_picture_larger_than_its_box_is_refused(tmp_path):
    s = slider_set(tmp_path / "set")
    m = json.loads(s.manifest_path.read_text())
    m["items"][0]["bounds"] = [0.45, 0.4, 0.5, 0.45]  # 16 x 12 px: smaller than the 40 x 30 picture
    s.manifest_path.write_text(json.dumps(m))
    with pytest.raises(PositionSetError) as e:
        _build(position_set=str(s.path))
    assert "larger than" in str(e.value)


def test_a_picture_that_changed_since_the_set_was_built_is_refused(tmp_path):
    import numpy as np

    s = slider_set(tmp_path / "set")
    np.save(s.path / "slider-60.npy", picture_at(60) * 1.01, allow_pickle=False)
    with pytest.raises(PositionSetError) as e:
        _build(position_set=str(s.path))
    assert "sha256" in str(e.value)


def test_a_min_match_out_of_range_is_refused(tmp_path):
    with pytest.raises(PositionSetError):
        slider_set(tmp_path / "set", min_match=1.5)


def test_a_frame_that_is_not_a_multiple_of_the_working_size_is_refused(tmp_path):
    s = slider_set(tmp_path / "set")
    trigger = _build(position_set=str(s.path))
    trigger.start()
    with pytest.raises(TriggerConfigError) as e:
        list(trigger.observe(frame(0, 100.0, size=(330, 240))))
    assert "whole multiple" in str(e.value)
