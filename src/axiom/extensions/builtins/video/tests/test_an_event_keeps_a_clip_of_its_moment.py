# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-039, VID-040, VID-042: an event keeps a clip of its moment (spec-video §Clips).

Driven through :class:`clips.ClipMaker` directly, frame by frame, with an encoder that
keeps what it is given: a clip runs from ``pre_s`` before its event to ``post_s`` after
it (after ``ended``, for an episode), at a constant ``fps``, no wider than ``width``.
Scenes are ten frames a second from T0, so frame ``n`` is ``n / 10`` seconds in.
"""

from __future__ import annotations

import hashlib
import json

import numpy as np
import pytest

from axiom.extensions.builtins.video import clips as vclips

from .clipping import (
    KeepingEncoder,
    partials,
    play,
    scene_clock,
    seconds,
    settings,
    sidecars,
)
from .scenes import frames

pytestmark = pytest.mark.acceptance("VID-039")


def _maker(state_dir, encoder=None, **overrides):
    maker = vclips.ClipMaker(
        "cam-1",
        state_dir=state_dir,
        settings=settings(**overrides),
        encoder=encoder or KeepingEncoder(),
        clock=scene_clock,
    )
    maker.start()
    return maker


def test_an_episode_is_one_clip_from_pre_s_before_it_to_post_s_after_it(state_dir):
    encoder = KeepingEncoder()
    maker = _maker(state_dir, encoder)
    play(maker, frames(130), events={30: [("a", ("started", "e1"))], 60: [("a", ("ended", "e1"))]})

    (row,) = sidecars(state_dir)
    assert row["kind"] == "episode" and row["incident_key"] == "cam-1:scripted@1.0.0:e1"
    assert seconds(row["start"]) == 2.0 and seconds(row["end"]) == 8.0
    assert [(e["kind"], seconds(e["ts"])) for e in row["events"]] == [
        ("started", 3.0),
        ("ended", 6.0),
    ]
    assert row["fps"] == 5 and row["frames"] == 31 and row["cut"] is False
    (clip,) = encoder.clips
    assert clip.closed and len(clip.frames) == 31 and clip.fps == 5


def test_it_is_finished_once_the_frames_pass_its_end_and_not_before(state_dir):
    maker = _maker(state_dir)
    play(maker, frames(90), events={30: [("a", ("started", "e1"))], 60: [("a", ("ended", "e1"))]})
    # The last frame is 8.9 s: a frame is written once it is LAG_S older than the newest.
    assert vclips.LAG_S == 2.0
    assert sidecars(state_dir) == []
    assert maker.health()["recording"] == 1
    play(maker, frames(20, start=90))
    assert len(sidecars(state_dir)) == 1 and maker.health()["recording"] == 0


def test_a_moment_is_a_clip_and_a_heartbeat_is_none(state_dir):
    maker = _maker(state_dir)
    play(
        maker,
        frames(100),
        events={
            20: [("a", ("occurred", "m1"))],
            50: [("a", ("occurred", "h1", {"heartbeat": True}))],
        },
    )
    (row,) = sidecars(state_dir)
    assert row["kind"] == "moment" and seconds(row["start"]) == 1.0 and seconds(row["end"]) == 4.0
    assert row["frames"] == 16


def test_an_ended_the_capture_service_wrote_ends_a_clip_and_makes_none(state_dir):
    maker = _maker(state_dir)
    closed = {"closed_by": "capture", "reason": "capture stopped"}
    play(
        maker,
        frames(120),
        events={
            20: [("a", ("started", "e1"))],
            40: [("a", ("ended", "e1", closed))],
            60: [("a", ("ended", "e9", closed))],
        },
    )
    (row,) = sidecars(state_dir)
    assert seconds(row["start"]) == 1.0 and seconds(row["end"]) == 4.0  # no post_s after it


def test_a_long_episode_is_cut_at_max_s_and_its_end_gets_a_clip_of_its_own(state_dir):
    maker = _maker(state_dir, max_s=4.0)
    play(maker, frames(150), events={10: [("a", ("started", "e1"))], 80: [("a", ("ended", "e1"))]})
    first, second = sidecars(state_dir)
    assert first["kind"] == "episode" and first["cut"] is True
    assert seconds(first["start"]) == 0.0 and seconds(first["end"]) == 4.0
    assert second["kind"] == "end" and second["cut"] is False
    assert seconds(second["start"]) == 7.0 and seconds(second["end"]) == 10.0
    assert first["incident_key"] == second["incident_key"]


def test_overlapping_episodes_are_two_clips(state_dir):
    maker = _maker(state_dir)
    play(
        maker,
        frames(120),
        events={
            20: [("a", ("started", "e1"))],
            30: [("b", ("started", "e2"))],
            40: [("a", ("ended", "e1"))],
            60: [("b", ("ended", "e2"))],
        },
    )
    rows = sidecars(state_dir)
    assert [(r["attachment"], seconds(r["start"]), seconds(r["end"])) for r in rows] == [
        ("a", 1.0, 6.0),
        ("b", 2.0, 8.0),
    ]


def test_triggers_limits_the_attachments_that_make_clips(state_dir):
    maker = _maker(state_dir, triggers=["b"])
    play(
        maker,
        frames(100),
        events={20: [("a", ("occurred", "m1"))], 30: [("b", ("occurred", "m2"))]},
    )
    assert [r["attachment"] for r in sidecars(state_dir)] == ["b"]


def test_a_clip_is_no_wider_than_width_and_has_even_sides(state_dir):
    encoder = KeepingEncoder()
    maker = _maker(state_dir, encoder, width=100)
    play(maker, frames(100), events={20: [("a", ("occurred", "m1"))]})
    (clip,) = encoder.clips
    # 320x180 reduced by 4 (the smallest whole factor to at most 100 wide) is 80x45: 80x44.
    assert (clip.width, clip.height) == (80, 44)
    assert {f.shape for f in clip.frames} == {(44, 80, 3)}
    (row,) = sidecars(state_dir)
    assert (row["width"], row["height"]) == (80, 44)


def test_a_short_gap_is_filled_with_the_frame_before(state_dir):
    encoder = KeepingEncoder()
    maker = _maker(state_dir, encoder, post_s=5.0)
    play(maker, [*frames(50), *frames(70, start=80)], events={45: [("a", ("occurred", "m1"))]})
    (row,) = sidecars(state_dir)
    # 3.6..4.8 s (7 frames), 15 slots filled to 7.8 s, then 8.0..9.4 s (8 frames).
    assert row["frames"] == 30 and row["gaps"] == []
    (clip,) = encoder.clips
    assert all(np.array_equal(clip.frames[6], clip.frames[i]) for i in range(7, 22))


def test_a_long_gap_is_not_filled_and_is_recorded(state_dir):
    maker = _maker(state_dir, post_s=15.0)
    play(maker, [*frames(50), *frames(80, start=170)], events={45: [("a", ("occurred", "m1"))]})
    (row,) = sidecars(state_dir)
    assert row["frames"] == 20
    assert [[seconds(a), seconds(b)] for a, b in row["gaps"]] == [[4.8, 17.0]]


def test_closing_finishes_what_is_open(state_dir):
    maker = _maker(state_dir)
    play(maker, frames(50), events={20: [("a", ("started", "e1"))]})
    assert sidecars(state_dir) == []
    maker.close()
    (row,) = sidecars(state_dir)
    assert row["cut"] is True and seconds(row["start"]) == 1.0 and seconds(row["end"]) == 4.8


@pytest.mark.acceptance("VID-042")
def test_the_json_names_its_event_and_the_checksum_of_its_file(state_dir):
    maker = _maker(state_dir)
    play(maker, frames(100), events={20: [("a", ("occurred", "m1"))]})
    (row,) = sidecars(state_dir)
    folder = vclips.clips_dir(state_dir, "cam-1")
    (mp4,) = folder.rglob("*.mp4")
    assert mp4.name == "20261110T120001Z-a-m1.mp4" and mp4.parent.name == "2026-11-10"
    assert row["format"] == "video-clip/1" and row["file"] == mp4.name
    assert row["stream"] == "cam-1" and row["trigger"] == "scripted@1.0.0"
    assert row["bytes"] == mp4.stat().st_size
    assert row["sha256"] == hashlib.sha256(mp4.read_bytes()).hexdigest()
    assert row["sensitivity"] == "internal"
    assert row["encoder"] == "libx264" and row["crf"] == 30 and row["overlay"] is True
    assert json.loads(mp4.with_suffix(".json").read_text()) == row


@pytest.mark.acceptance("VID-042")
def test_a_clip_being_written_is_never_seen_under_its_final_name(state_dir):
    encoder = KeepingEncoder()
    maker = _maker(state_dir, encoder)
    play(maker, frames(40), events={20: [("a", ("started", "e1"))]})
    (clip,) = encoder.clips
    assert clip.path.name.endswith(".mp4.partial")
    folder = vclips.clips_dir(state_dir, "cam-1")
    assert not list(folder.rglob("*.mp4")) and not list(folder.rglob("*.json"))
    assert vclips.read_clips(state_dir) == []


@pytest.mark.acceptance("VID-042")
def test_what_a_crash_left_half_written_is_removed_when_it_starts(state_dir):
    folder = vclips.clips_dir(state_dir, "cam-1") / "2026-11-10"
    folder.mkdir(parents=True)
    (folder / "x.mp4.partial").write_bytes(b"half")
    (folder / "x.json.partial").write_text("{")
    _maker(state_dir)
    assert partials(state_dir) == []


def test_a_name_taken_gets_a_number(state_dir):
    maker = _maker(state_dir)
    play(maker, frames(100), events={20: [("a", ("occurred", "m1")), ("a", ("occurred", "m1"))]})
    names = sorted(p.name for p in vclips.clips_dir(state_dir, "cam-1").rglob("*.mp4"))
    assert names == ["20261110T120001Z-a-m1-2.mp4", "20261110T120001Z-a-m1.mp4"]


@pytest.mark.acceptance("VID-043")
def test_a_clip_carries_its_events_sensitivity(state_dir):
    from .clipping import event

    maker = _maker(state_dir)
    scene = list(frames(100))
    play(
        maker,
        scene,
        events={20: [("a", event(scene[20], "occurred", "m1", sensitivity="restricted"))]},
    )
    (row,) = sidecars(state_dir)
    assert row["sensitivity"] == "restricted"
