# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-042: every clip setting has a default, and one that cannot work is refused with its fix.

``[connector.params.clips]`` is read by :func:`clips.parse_settings`: a key that is not
a setting, a value of the wrong type or out of its range, an ``fps`` above the source's
``fps_cap`` or a name in ``triggers`` that is not attached is refused, by ``connector
reload`` (nothing changes) and at capture start (no clip; capture and the triggers run).
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.video import clips as vclips
from axiom.extensions.builtins.video import connector as vc
from axiom.extensions.builtins.video import triggers as vt
from axiom.extensions.builtins.video.capture import SourceSupervisor
from axiom.extensions.builtins.video.connector import VideoConnector
from axiom.extensions.builtins.video.reload import reload_sources
from axiom.extensions.builtins.video.sources import InvalidSourceConfig

from .clipping import KeepingEncoder
from .fakes import FOREVER, FakeDecoder, FakeFrameSource, registered_kind
from .harness import until

pytestmark = pytest.mark.acceptance("VID-042")

SCRIPTED = "axiom.extensions.builtins.video.tests.trigger_fakes:ScriptedTrigger"


def _written_by_hand(state_dir, connector: VideoConnector) -> None:
    """The file as a person edits it: ``save`` refuses a table that cannot work."""
    path = vc.connector_path(connector.name, state_dir=state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(connector.as_toml(), encoding="utf-8")


def test_every_setting_has_its_default():
    s = vclips.parse_settings({}, fps_cap=10)
    assert (s.enabled, s.pre_s, s.post_s, s.max_s) == (True, 10.0, 10.0, 120.0)
    assert (s.fps, s.width, s.crf, s.encoder, s.preset) == (5, 1280, 30, "libx264", "veryfast")
    assert (s.overlay, s.triggers, s.keep_days, s.max_gb) == (True, (), 30.0, 10.0)
    assert s.makes("anything")
    limited = vclips.parse_settings({"triggers": ["a"]}, fps_cap=10, attached=("a", "b"))
    assert limited.makes("a") and not limited.makes("b")


@pytest.mark.parametrize(
    ("table", "said"),
    [
        ({"pre_roll": 5}, "pre_roll"),
        ({"pre_s": "10"}, "pre_s"),
        ({"pre_s": True}, "pre_s"),
        ({"pre_s": -1}, "pre_s"),
        ({"pre_s": 61}, "pre_s"),
        ({"post_s": 301}, "post_s"),
        ({"max_s": 0}, "max_s"),
        ({"max_s": 3601}, "max_s"),
        ({"fps": 0}, "fps"),
        ({"fps": 2.5}, "fps"),
        ({"fps": 31}, "fps"),
        ({"fps": 12}, "fps_cap"),
        ({"width": 63}, "width"),
        ({"width": 7681}, "width"),
        ({"crf": 52}, "crf"),
        ({"crf": 20.5}, "crf"),
        ({"encoder": "libvpx"}, "encoder"),
        ({"preset": "warp"}, "preset"),
        ({"overlay": "yes"}, "overlay"),
        ({"enabled": 1}, "enabled"),
        ({"triggers": "a"}, "triggers"),
        ({"triggers": ["zz"]}, "zz"),
        ({"keep_days": 0}, "keep_days"),
        ({"max_gb": -1}, "max_gb"),
    ],
)
def test_a_setting_that_cannot_work_is_refused_with_its_fix(table, said):
    with pytest.raises(vclips.ClipSettingsError) as caught:
        vclips.parse_settings(table, fps_cap=10, attached=("a", "b"))
    assert said in str(caught.value)
    assert caught.value.fix
    assert isinstance(caught.value, InvalidSourceConfig)


def test_the_connector_file_carries_the_table_and_validate_refuses_a_bad_one(state_dir):
    with registered_kind(FakeFrameSource()):
        connector = VideoConnector(name="cam", source={"kind": "fake"}, clips={"pre_s": 5.0})
        vc.save(connector, state_dir=state_dir)
        assert vc.load("cam", state_dir=state_dir).clips == {"pre_s": 5.0}
        with pytest.raises(InvalidSourceConfig, match="post_s"):
            vc.validate(VideoConnector(name="cam", source={"kind": "fake"}, clips={"post_s": -1}))
    assert VideoConnector(name="cam", source={"kind": "fake"}).clips is None


def test_reload_refuses_a_table_that_cannot_work(state_dir):
    catalog = vt.TriggerCatalog(entries={"scripted": vt.TriggerEntry("scripted", SCRIPTED, "t")})
    with registered_kind(FakeFrameSource()):
        _written_by_hand(
            state_dir,
            VideoConnector(
                name="cam",
                source={"kind": "fake"},
                triggers=({"name": "scripted"},),
                clips={"triggers": ["motion"]},
            ),
        )
        (row,) = reload_sources(state_dir, "cam", wait_s=0.0, catalog=catalog)
    assert row["health"] == "failed"
    assert any("clips" in e and "motion" in e for e in row["errors"])


def test_at_start_a_table_that_cannot_work_keeps_no_clip_and_capture_runs(state_dir):
    catalog = vt.TriggerCatalog(entries={"scripted": vt.TriggerEntry("scripted", SCRIPTED, "t")})
    encoder = KeepingEncoder()
    with registered_kind(FakeFrameSource()):
        connector = VideoConnector(
            name="cam",
            source={"kind": "fake"},
            triggers=({"name": "scripted"},),
            clips={"fps": 30},  # above the default fps_cap of 10
        )
        _written_by_hand(state_dir, connector)
        sup = SourceSupervisor(
            connector,
            state_dir=state_dir,
            decoder=FakeDecoder(default=[FOREVER]),
            catalog=catalog,
            clip_encoder=encoder,
            poll_s=0.01,
            status_interval_s=0.0,
        )
        sup.start()
        try:
            until(lambda: sup.counters["frames"] > 20)
            snap = sup.snapshot()
        finally:
            sup.stop()
    assert snap["clips"]["state"] == "failed"
    assert "fps" in snap["clips"]["last_error"] and snap["clips"]["fix"]
    assert [t["state"] for t in snap["triggers"]] == ["running"]
    assert encoder.checked == 0 and encoder.clips == []
