# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-043: a source keeps clips for ``keep_days`` and within ``max_gb``; the oldest go first.

Retention runs after each clip and when the recorder starts, per source, whatever a
clip's class. A deleted clip takes its JSON file with it, and an emptied date
directory goes too. ``revoke`` deletes no clip.
"""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from axiom.extensions.builtins.video import clips as vclips

from .clipping import KeepingEncoder, play, seconds, settings, sidecars
from .scenes import T0, frames

pytestmark = pytest.mark.acceptance("VID-043")


def _old_clip(state_dir, days_before: float, name: str, size: int = 600, stream="cam-1"):
    """A clip left by an earlier day, written as a recorder writes one."""
    start = T0 - timedelta(days=days_before)
    folder = vclips.clips_dir(state_dir, stream) / start.strftime("%Y-%m-%d")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.mp4").write_bytes(b"x" * size)
    row = {
        "format": vclips.FORMAT,
        "stream": stream,
        "start": start.isoformat(),
        "end": (start + timedelta(seconds=30)).isoformat(),
        "file": f"{name}.mp4",
        "bytes": size,
    }
    (folder / f"{name}.json").write_text(json.dumps(row))
    return folder / f"{name}.mp4"


def _maker(state_dir, now, **overrides):
    maker = vclips.ClipMaker(
        "cam-1",
        state_dir=state_dir,
        settings=settings(**overrides),
        encoder=KeepingEncoder(bytes_per_clip=600),
        clock=lambda: now.timestamp(),
    )
    maker.start()
    return maker


def test_a_clip_older_than_keep_days_is_deleted_when_the_recorder_starts(state_dir):
    old = _old_clip(state_dir, 9, "old")
    kept = _old_clip(state_dir, 1, "kept")
    maker = _maker(state_dir, T0, keep_days=3)
    assert not old.exists() and not old.with_suffix(".json").exists()
    assert not old.parent.exists()  # its date directory went with it
    assert kept.exists()
    assert maker.health()["deleted"] == 1


def test_past_max_gb_the_oldest_go_first(state_dir):
    maker = _maker(state_dir, T0 + timedelta(minutes=5), max_gb=1.3e-6)  # 1300 bytes
    play(
        maker,
        frames(200),
        events={20: [("a", ("occurred", "m1"))], 80: [("a", ("occurred", "m2"))],
                140: [("a", ("occurred", "m3"))]},
    )  # fmt: skip
    rows = sidecars(state_dir)
    assert [seconds(r["start"]) for r in rows] == [7.0, 13.0]  # m1 went, m2 and m3 fit
    assert maker.health()["deleted"] == 1
    assert maker.health()["bytes"] == 1200


def test_whatever_the_class_the_oldest_goes_first(state_dir):
    from .clipping import event

    maker = _maker(state_dir, T0, max_gb=0.7e-6)  # one clip
    scene = list(frames(150))
    play(
        maker,
        scene,
        events={
            20: [("a", event(scene[20], "occurred", "m1", sensitivity="restricted"))],
            80: [("a", ("occurred", "m2"))],
        },
    )
    (row,) = sidecars(state_dir)
    assert seconds(row["start"]) == 7.0 and row["sensitivity"] == "internal"


def test_retention_is_per_source(state_dir):
    other = _old_clip(state_dir, 9, "other", stream="cam-2")
    _maker(state_dir, T0, keep_days=3)
    assert other.exists()


def test_revoke_keeps_a_sources_clips(state_dir):
    from axiom.extensions.builtins.video import connector as vc

    clip = _old_clip(state_dir, 1, "kept")
    vc.revoke("cam-1", state_dir=state_dir, wait_s=0.0)
    assert clip.exists() and clip.with_suffix(".json").exists()
