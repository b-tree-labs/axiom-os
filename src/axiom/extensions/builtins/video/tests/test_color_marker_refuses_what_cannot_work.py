# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-035 and VID-036: a marker set or an attachment that cannot work is refused, with its
fix, when the attachment is built; a frame the set does not fit fails the trigger.

spec-video §Marker set: one JSON file named by an absolute path, format
``marker-set/1``. Any key the format does not have is refused, at any level, and so is
any attachment setting. ``elsewhere``, ``changing`` and ``unknown`` are the trigger's
own and no zone may take them.
"""

from __future__ import annotations

import copy

import pytest

from axiom.extensions.builtins.video import marker_set as ms
from axiom.extensions.builtins.video.color_marker import ColorMarkerTrigger
from axiom.extensions.builtins.video.triggers import TriggerConfigError

from .markers import Segment, marker_scene, marker_set_manifest, write_marker_set
from .marking import attach, trigger_for


@pytest.fixture
def markers(tmp_path):
    return write_marker_set(tmp_path / "markers.json")


def _refused(config) -> TriggerConfigError:
    with pytest.raises(TriggerConfigError) as caught:
        ColorMarkerTrigger(config)
    assert caught.value.fix, "every refusal says how to fix it"
    return caught.value


def _with(tmp_path, change=None, *, marker=None, zone=None):
    """A set with a top-level ``change``, or the first marker or zone changed."""
    manifest = marker_set_manifest()
    manifest.update(change or {})
    if marker is not None:
        manifest["markers"][0] = {**manifest["markers"][0], **marker}
    if zone is not None:
        manifest["zones"][0] = {**manifest["zones"][0], **zone}
    return write_marker_set(tmp_path / "changed.json", manifest)


# ---- the attachment ------------------------------------------------------------------


def test_a_relative_path_is_refused_with_the_fix(markers):
    error = _refused({**attach(markers), "marker_set": "markers.json"})
    assert "absolute" in str(error) and "absolute" in error.fix


def test_no_marker_set_is_refused(markers):
    config = attach(markers)
    del config["marker_set"]
    assert "marker_set" in str(_refused(config))


def test_a_missing_set_is_refused(tmp_path):
    error = _refused({"marker_set": str(tmp_path / "nowhere.json")})
    assert str(tmp_path / "nowhere.json") in str(error)


def test_a_file_that_is_not_json_is_refused(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text("{ not json", encoding="utf-8")
    assert "broken.json" in str(_refused({"marker_set": str(path)}))


@pytest.mark.parametrize(
    ("setting", "word"),
    [
        ({"dwel_s": 5.0}, "dwel_s"),
        ({"reference_set": "/x"}, "reference_set"),
        ({"sample_s": -1}, "sample_s"),
        ({"dwell_s": "long"}, "dwell_s"),
        ({"leave_s": True}, "leave_s"),
        ({"heartbeat_s": 0}, "heartbeat_s"),
        ({"severity": "loud"}, "severity"),
    ],
)
def test_a_setting_it_does_not_have_or_cannot_use_is_refused(markers, setting, word):
    assert word in str(_refused({**attach(markers), **setting}))


def test_an_unknown_setting_names_the_settings_it_has(markers):
    error = _refused({**attach(markers), "dwel_s": 5.0})
    for key in ("marker_set", "sample_s", "dwell_s", "leave_s", "heartbeat_s", "severity"):
        assert key in str(error)


# ---- the set ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "word"),
    [
        ({"format": "marker-set/9"}, "marker-set/1"),
        ({"gaurds": {}}, "gaurds"),
        ({"name": ""}, "name"),
        ({"version": 3}, "version"),
        ({"working_size": [160]}, "working_size"),
        ({"working_size": [160, 0]}, "working_size"),
        ({"bounds": [0.5, 0.1, 0.4, 0.9]}, "bounds"),
        ({"bounds": [0.0, 0.0, 1.2, 1.0]}, "bounds"),
        ({"masks": [[0.5, 0.5, 0.4, 0.6]]}, "masks"),
        ({"markers": []}, "markers"),
        ({"zones": []}, "zones"),
        ({"guards": {"exposure": [200.0, 40.0], "clipped": 0.05}}, "exposure"),
        ({"guards": {"exposure": [20.0, 235.0]}}, "clipped"),
        ({"guards": {"exposure": [20.0, 235.0], "clipped": 1.5}}, "clipped"),
        ({"provenance": "by eye"}, "provenance"),
    ],
)
def test_a_set_that_cannot_work_is_refused_naming_the_field(tmp_path, change, word):
    assert word in str(_refused(attach(_with(tmp_path, change))))


@pytest.mark.parametrize(
    "key", ["format", "name", "version", "working_size", "markers", "zones", "guards"]
)
def test_a_set_missing_a_required_field_is_refused_naming_it(tmp_path, key):
    manifest = marker_set_manifest()
    del manifest[key]
    path = write_marker_set(tmp_path / "missing.json", manifest)
    assert key in str(_refused(attach(path)))


@pytest.mark.parametrize(
    ("change", "word"),
    [
        ({"name": "Red Tag"}, "Red Tag"),
        ({"hue": [10.0, 10.0]}, "hue"),
        ({"hue": [-5.0, 20.0]}, "hue"),
        ({"hue": [300.0, 400.0]}, "hue"),
        ({"hue": [300.0]}, "hue"),
        ({"saturation": [0.6, 0.4]}, "saturation"),
        ({"saturation": [0.2, 1.1]}, "saturation"),
        ({"value": [0.5, 0.5]}, "value"),
        ({"min_pixels": 0}, "min_pixels"),
        ({"min_pixels": 2.5}, "min_pixels"),
        ({"min_pixels": True}, "min_pixels"),
        ({"colour": "red"}, "colour"),
    ],
)
def test_a_marker_that_cannot_work_is_refused_naming_the_field(tmp_path, change, word):
    assert word in str(_refused(attach(_with(tmp_path, marker=change))))


def test_a_marker_without_its_colors_is_refused(tmp_path):
    manifest = marker_set_manifest()
    del manifest["markers"][0]["hue"]
    assert "hue" in str(_refused(attach(write_marker_set(tmp_path / "m.json", manifest))))


def test_two_markers_of_one_name_are_refused(tmp_path):
    manifest = marker_set_manifest()
    manifest["markers"][1] = {**manifest["markers"][1], "name": "red"}
    assert "red" in str(_refused(attach(write_marker_set(tmp_path / "m.json", manifest))))


@pytest.mark.parametrize("name", ["elsewhere", "changing", "unknown"])
def test_a_reserved_zone_name_is_refused(tmp_path, name):
    error = _refused(attach(_with(tmp_path, zone={"name": name})))
    assert name in str(error) and "reserved" in str(error)


def test_two_zones_of_one_name_are_refused(tmp_path):
    manifest = marker_set_manifest()
    manifest["zones"][1] = {**manifest["zones"][1], "name": "left"}
    assert "left" in str(_refused(attach(write_marker_set(tmp_path / "m.json", manifest))))


@pytest.mark.parametrize(
    ("change", "word"),
    [
        ({"bounds": [0.4, 0.2, 0.6]}, "bounds"),
        ({"bounds": [0.0, 0.0, 0.04, 0.1]}, "overlap"),
        ({"shelf": True}, "shelf"),
    ],
)
def test_a_zone_that_cannot_work_is_refused_naming_the_field(tmp_path, change, word):
    assert word in str(_refused(attach(_with(tmp_path, zone=change))))


def test_a_refusal_is_a_marker_set_error_from_the_loader(tmp_path):
    path = _with(tmp_path, {"format": "marker-set/9"})
    with pytest.raises(ms.MarkerSetError) as caught:
        ms.load_marker_set(path)
    assert isinstance(caught.value, TriggerConfigError) and caught.value.fix


# ---- the loader ----------------------------------------------------------------------------


def test_the_loader_reads_what_the_set_declares(markers):
    loaded = ms.load_marker_set(markers)
    assert (loaded.name, loaded.version) == ("test-markers", "2026-12-03.1")
    assert loaded.working_size == (160, 90)
    assert [m.name for m in loaded.markers] == ["red", "neon"]
    assert loaded.markers[0].hue == (330.0, 20.0)
    assert [z.name for z in loaded.zones] == ["left", "right"]
    assert loaded.path == markers and len(loaded.sha256) == 64
    assert ms.FORMAT == "marker-set/1"
    assert set(ms.RESERVED) == {"elsewhere", "changing", "unknown"}


def test_the_bounds_default_to_the_whole_frame_and_masks_to_none(tmp_path):
    manifest = copy.deepcopy(marker_set_manifest())
    del manifest["bounds"], manifest["masks"], manifest["provenance"]
    loaded = ms.load_marker_set(write_marker_set(tmp_path / "m.json", manifest))
    assert loaded.bounds == (0.0, 0.0, 1.0, 1.0) and loaded.masks == ()


# ---- a frame the set does not fit --------------------------------------------------------


def test_a_frame_size_the_set_does_not_fit_raises_a_config_error_naming_both(markers):
    trigger = trigger_for(markers)
    frame = marker_scene(Segment(0.5), size=(300, 180))[0]
    with pytest.raises(TriggerConfigError) as caught:
        trigger.observe(frame)
    assert "300x180" in str(caught.value) and "160x90" in str(caught.value)
    assert caught.value.fix
