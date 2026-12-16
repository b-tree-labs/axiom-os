# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-039, VID-041, VID-044: clips beside the triggers, and never in their way.

The clip recorder runs on its own thread with its own subscription; the trigger set
hands it each event after it is journaled and each proof after each ``observe``. A
source with no clip table keeps no frame and no trigger is asked for a proof. An
encoder that is missing or fails is counted with its fix; capture and the triggers go
on.
"""

from __future__ import annotations

import time

import pytest

from axiom.extensions.builtins.video import clips as vclips
from axiom.extensions.builtins.video import connector as vc
from axiom.extensions.builtins.video import drawing, ledger
from axiom.extensions.builtins.video import triggers as vt
from axiom.extensions.builtins.video.bus import FrameBus
from axiom.extensions.builtins.video.capture import SourceSupervisor
from axiom.extensions.builtins.video.connector import VideoConnector
from axiom.extensions.builtins.video.runner import TriggerSet

from .clipping import KeepingEncoder, play, scene_clock, settings, sidecars
from .fakes import FOREVER, FakeDecoder, FakeFrameSource, registered_kind
from .harness import until
from .scenes import frames
from .trigger_fakes import BUILT

pytestmark = pytest.mark.acceptance("VID-044")

PROVING = "axiom.extensions.builtins.video.tests.trigger_fakes:ProvingTrigger"
EPISODE = {"20": [["started", "e1"]], "60": [["ended", "e1"]]}


@pytest.fixture
def catalog():
    BUILT.clear()
    return vt.TriggerCatalog(entries={"proving": vt.TriggerEntry("proving", PROVING, "test")})


def _publish(bus, scene, pace_s=0.01):
    for frame in scene:
        bus.publish(frame)
        time.sleep(pace_s)


def _triggers(state_dir, catalog, bus, **config):
    triggers = TriggerSet("cam-1", bus=bus, state_dir=state_dir, catalog=catalog)
    result = triggers.apply([{"name": "proving", "script": EPISODE, **config}])
    assert result["errors"] == []
    return triggers


def _recorder(state_dir, bus, encoder, **overrides):
    recorder = vclips.ClipRecorder(
        "cam-1",
        bus=bus,
        state_dir=state_dir,
        settings=settings(**overrides),
        encoder=encoder,
        clock=scene_clock,
    )
    recorder.start()
    return recorder


@pytest.mark.acceptance("VID-039", "VID-041")
def test_a_source_with_no_table_keeps_no_frame_and_asks_for_no_proof(state_dir, catalog):
    bus = FrameBus("cam-1")
    triggers = _triggers(state_dir, catalog, bus)
    try:
        _publish(bus, frames(80))
        until(lambda: len(BUILT[-1].seen) >= 70)
        subscribed = [s.name for s in bus.subscriptions()]
    finally:
        triggers.stop()
    assert BUILT[-1].proofs == 0
    assert subscribed == ["trigger:proving"]
    assert not vclips.clips_dir(state_dir, "cam-1").exists()


@pytest.mark.acceptance("VID-039", "VID-041")
def test_an_episode_on_a_running_source_is_a_clip_with_its_marks(state_dir, catalog):
    bus = FrameBus("cam-1")
    encoder = KeepingEncoder()
    triggers = _triggers(state_dir, catalog, bus)
    recorder = _recorder(state_dir, bus, encoder)
    triggers.set_clips(recorder)
    try:
        _publish(bus, frames(130))
        until(lambda: len(sidecars(state_dir)) == 1)
    finally:
        triggers.stop()
        recorder.stop()
    (row,) = sidecars(state_dir)
    assert row["attachment"] == "proving" and row["trigger"] == "proving@1.0.0"
    assert row["proof_from"] == ["proving"]
    assert [e["kind"] for e in row["events"]] == ["started", "ended"]
    assert BUILT[-1].proofs > 0
    (clip,) = encoder.clips
    image = clip.frames[len(clip.frames) // 2]
    h, w = image.shape[:2]
    assert tuple(int(v) for v in image[round(0.7 * h), round(0.5 * w)]) == drawing.COLORS["found"]


@pytest.mark.acceptance("VID-041")
def test_a_proof_that_raises_is_counted_and_the_trigger_goes_on(state_dir, catalog):
    bus = FrameBus("cam-1")
    triggers = _triggers(state_dir, catalog, bus, proof_raises=True)
    recorder = _recorder(state_dir, bus, KeepingEncoder())
    triggers.set_clips(recorder)
    try:
        _publish(bus, frames(130))
        until(lambda: len(sidecars(state_dir)) == 1)
        (health,) = triggers.health()
    finally:
        triggers.stop()
        recorder.stop()
    assert health["state"] == "running" and health["proof_errors"] > 0
    assert [r["kind"] for r in ledger.read(state_dir)] == ["started", "ended"]


def test_a_missing_encoder_keeps_no_frame_and_says_how_to_fix_it(state_dir):
    encoder = KeepingEncoder(missing=("ffmpeg has no libx264 encoder", "install an ffmpeg with it"))
    maker = vclips.ClipMaker(
        "cam-1", state_dir=state_dir, settings=settings(), encoder=encoder, clock=scene_clock
    )
    maker.start()
    play(maker, frames(100), events={20: [("a", ("occurred", "m1"))]})
    health = maker.health()
    assert health["state"] == "failed" and health["kept"] == 0
    assert "libx264" in health["last_error"] and health["fix"] == "install an ffmpeg with it"
    assert encoder.clips == [] and sidecars(state_dir) == []


def test_an_encoder_that_fails_fails_that_clip_only(state_dir):
    encoder = KeepingEncoder(fail_on_close=0)
    maker = vclips.ClipMaker(
        "cam-1", state_dir=state_dir, settings=settings(), encoder=encoder, clock=scene_clock
    )
    maker.start()
    play(
        maker,
        frames(150),
        events={20: [("a", ("occurred", "m1"))], 80: [("a", ("occurred", "m2"))]},
    )
    health = maker.health()
    assert health["state"] == "running"
    assert (health["failed"], health["written"]) == (1, 1)
    assert "no space left" in health["last_error"] and health["fix"] == "free space on the node"
    (row,) = sidecars(state_dir)
    assert row["events"][0]["ts"].startswith("2026-11-10T12:00:08")
    assert not list(vclips.clips_dir(state_dir, "cam-1").rglob("*.partial"))


@pytest.mark.acceptance("VID-039")
def test_the_holder_of_a_source_with_a_table_records_and_finishes_on_stop(state_dir, catalog):
    encoder = KeepingEncoder()
    with registered_kind(FakeFrameSource()):
        connector = VideoConnector(
            name="cam-1",
            source={"kind": "fake"},
            triggers=({"name": "proving", "script": {"5": [["started", "e1"]]}},),
            clips={"pre_s": 1.0, "post_s": 1.0, "width": 320},
        )
        vc.save(connector, state_dir=state_dir)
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
            until(lambda: sup.counters["frames"] > 50 and len(encoder.clips) == 1)
            snap = sup.snapshot()
        finally:
            sup.stop()
    assert snap["clips"]["enabled"] is True and snap["clips"]["state"] == "running"
    assert snap["clips"]["settings"]["pre_s"] == 1.0
    (row,) = sidecars(state_dir)
    assert row["cut"] is True and row["kind"] == "episode"
    assert ledger.read(state_dir)[-1]["kind"] == "ended"  # the capture service closed it


def test_a_holder_of_a_source_with_no_table_says_so(state_dir, catalog):
    with registered_kind(FakeFrameSource()):
        connector = VideoConnector(name="cam-1", source={"kind": "fake"})
        sup = SourceSupervisor(
            connector,
            state_dir=state_dir,
            decoder=FakeDecoder(default=[FOREVER]),
            catalog=catalog,
            poll_s=0.01,
            status_interval_s=0.0,
        )
        sup.start()
        try:
            until(lambda: sup.counters["frames"] > 5)
            snap = sup.snapshot()
            subscribed = {s.name for s in sup.bus.subscriptions()}
        finally:
            sup.stop()
    assert snap["clips"] == {"enabled": False}
    assert "clips" not in subscribed
