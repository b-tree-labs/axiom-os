# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-042, VID-044: the clip encoder is an ``ffmpeg`` subprocess fed raw frames on a pipe.

spec-video §Design, Clips, *Encoder*. Against the stand-in ``ffmpeg``: the argv the
spec gives, every frame piped, the encoder looked for in ``ffmpeg -encoders`` before
any frame is kept, and an encoder that exits non-zero reported with its stderr scrubbed.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from axiom.extensions.builtins.video import clips as vclips
from axiom.extensions.builtins.video.ffmpeg import FFmpegTool

from .clipping import settings

pytestmark = pytest.mark.acceptance("VID-042")


def _image(value: int, size=(80, 44)) -> np.ndarray:
    w, h = size
    return np.full((h, w, 3), value, dtype=np.uint8)


def test_frames_go_to_ffmpeg_with_the_settings_on_its_command_line(tmp_path, fake_ffmpeg):
    encoder = vclips.FfmpegClipEncoder()
    s = settings(crf=28, preset="faster")
    assert encoder.check(s) is None
    out = tmp_path / "clip.mp4.partial"
    writer = encoder.open(out, width=80, height=44, fps=5, settings=s)
    for v in range(7):
        writer.write(_image(v))
    writer.close()
    made = json.loads(out.read_text())
    assert made == {"frames": 7, "size": "80x44", "first": 0, "last": 6}
    (argv,) = [a for a in fake_ffmpeg.argv() if "pipe:0" in a]
    joined = " ".join(argv)
    for part in (
        "-f rawvideo -pix_fmt rgb24 -video_size 80x44 -framerate 5 -i pipe:0",
        "-an -c:v libx264 -preset faster -crf 28 -pix_fmt yuv420p",
        "-movflags +faststart -f mp4",
    ):
        assert part in joined
    assert argv[-1] == str(out)


def test_libx265_is_tagged_so_players_open_it(tmp_path, fake_ffmpeg):
    writer = vclips.FfmpegClipEncoder().open(
        tmp_path / "c.mp4.partial", width=80, height=44, fps=5, settings=settings(encoder="libx265")
    )
    writer.write(_image(1))
    writer.close()
    (argv,) = [a for a in fake_ffmpeg.argv() if "pipe:0" in a]
    assert "-c:v libx265" in " ".join(argv) and "-tag:v hvc1" in " ".join(argv)


def test_an_encoder_ffmpeg_lacks_is_named_with_the_fix(fake_ffmpeg, monkeypatch):
    monkeypatch.setenv("FAKE_VIDEO_ENCODERS", "mpeg4")
    message, fix = vclips.FfmpegClipEncoder().check(settings())
    assert "libx264" in message and "libx264" in fix and "encoder" in fix


def test_no_ffmpeg_is_named_with_the_install_hint(no_ffmpeg):
    message, fix = vclips.FfmpegClipEncoder().check(settings())
    assert "ffmpeg" in message and fix


def test_an_encoder_that_fails_raises_with_its_stderr_scrubbed(tmp_path, fake_ffmpeg, monkeypatch):
    monkeypatch.setenv(
        "FAKE_VIDEO_ENCODE_FAIL", "rtsp://user:hunter2@cam/x: No space left on device"
    )
    writer = vclips.FfmpegClipEncoder().open(
        tmp_path / "c.mp4.partial", width=80, height=44, fps=5, settings=settings()
    )
    writer.write(_image(1))
    with pytest.raises(vclips.ClipEncodeError) as caught:
        writer.close()
    assert "No space left" in str(caught.value) and "hunter2" not in str(caught.value)


def test_encoders_lists_what_this_ffmpeg_can_encode(fake_ffmpeg):
    assert {"libx264", "libx265"} <= FFmpegTool.locate().encoders()
