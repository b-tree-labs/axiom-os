# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""PRD-video §8 Phase 8 acceptance, on a real stream: a marker that moves between two zones
gives one clip per move, which ``ffprobe`` reads as H.264 at the clip's frame rate and of
the expected length, and ``instrument video clips`` lists it.

The camera is :class:`SimulatedCamera` (``scene="markers"``: a red marker that is in the
left zone for 10 s and the right zone for 10 s), H.264 over RTSP with a Digest login;
``color-marker`` is attached with the unit tests' marker set, and clips are kept with
short margins. A move is an episode from the frame the red marker left its zone to the
frame its new zone held for ``dwell_s``; its clip adds ``pre_s`` and ``post_s``.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from axiom.extensions.builtins.video import connector as vc

from ..harness import envelope, run_cli, stop_everything, until, vault_set
from ..markers import write_marker_set
from .camera import MISSING, SimulatedCamera

pytestmark = [
    pytest.mark.integration,
    pytest.mark.acceptance("VID-039", "VID-042", "VID-045"),
    pytest.mark.skipif(bool(MISSING), reason=f"needs {', '.join(MISSING)} on PATH"),
]

REF = "foreign://video-cam-1"
TRIGGER = "sample_s = 0.5\ndwell_s = 2.0\nleave_s = 1.0\nheartbeat_s = 4.0\n"
CLIPS = "[connector.params.clips]\npre_s = 2.0\npost_s = 2.0\nfps = 5\nwidth = 320\n"


@pytest.fixture
def node(state_dir: Path, file_vault, monkeypatch):
    for key in ("AXIOM_VIDEO_FFMPEG", "AXIOM_VIDEO_FFPROBE"):
        monkeypatch.delenv(key, raising=False)
    yield state_dir
    stop_everything(state_dir)


def _cli(state_dir: Path, *argv: str) -> dict:
    return envelope(run_cli([*argv, "--json"], state_dir=state_dir, timeout=120))


def _probe(path: str) -> dict:
    done = subprocess.run(
        [shutil.which("ffprobe") or "ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=codec_name,width,height,avg_frame_rate,nb_frames",
         "-show_entries", "format=duration", "-of", "json", path],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    data = json.loads(done.stdout)
    return {**data["streams"][0], "duration": float(data["format"]["duration"])}


def test_a_move_between_zones_is_a_clip_ffprobe_reads(node, tmp_path):
    marker_set = write_marker_set(tmp_path / "markers.json", working_size=[320, 180])
    with SimulatedCamera(tmp_path, scene="markers") as camera:
        vault_set(node, "video-cam-1", camera.login())
        added = _cli(
            node, "add", "cam-1", "--kind", "rtsp", "--url", camera.url, "--credential-ref", REF
        )
        assert added["ok"], added
        path = vc.connector_path("cam-1", state_dir=node)
        text = path.read_text(encoding="utf-8")
        head, sep, tail = text.partition("[connector.params.source]")
        path.write_text(
            head + CLIPS + "\n" + sep + tail
            + f'\n[[connector.params.triggers]]\nname = "color-marker"\nmarker_set = "{marker_set}"\n'
            + TRIGGER,
            encoding="utf-8",
        )  # fmt: skip
        assert _cli(node, "start", "cam-1")["ok"]
        until(
            lambda: [c for c in _cli(node, "clips", "cam-1")["value"]["clips"]
                     if c["kind"] == "episode"],
            timeout=90,
        )  # fmt: skip
        (row,) = _cli(node, "status", "cam-1")["value"]["sources"]
    clips = [c for c in _cli(node, "clips", "cam-1")["value"]["clips"] if c["kind"] == "episode"]
    clip = clips[0]
    assert clip["trigger"] == "color-marker@0.1.0" and clip["exists"]
    assert clip["proof_from"] == ["color-marker"]
    probe = _probe(clip["path"])
    assert probe["codec_name"] == "h264" and probe["width"] == 320 and probe["height"] == 180
    assert probe["avg_frame_rate"] == "5/1"
    # leave_s + dwell_s + the margins, give or take a reading on either side
    assert 4.0 <= probe["duration"] <= 12.0
    assert abs(probe["duration"] - clip["duration_s"]) <= 0.5
    assert row["clips"]["state"] == "running" and row["clips"]["written"] >= 1
