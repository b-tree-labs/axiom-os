# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-044, VID-045: ``instrument video clips`` lists the clips on the node; ``status`` says
whether a source keeps them.

``clips`` is skill ``video.clips`` and reads only: the JSON files, oldest first, each
row the file's fields with the MP4's ``path`` and whether it ``exists``. A source
nothing declares is still listed: its clips outlive its declaration, like its events.
"""

from __future__ import annotations

import io
from contextlib import redirect_stdout

import pytest

from axiom.extensions.builtins.video import clips as vclips
from axiom.extensions.builtins.video.commands import cli

from .clipping import KeepingEncoder, play, scene_clock, settings
from .harness import envelope, run_cli
from .scenes import frames

pytestmark = pytest.mark.acceptance("VID-045")


def _two_clips(state_dir, stream="cam-1"):
    maker = vclips.ClipMaker(
        stream,
        state_dir=state_dir,
        settings=settings(),
        encoder=KeepingEncoder(),
        clock=scene_clock,
    )
    maker.start()
    play(
        maker,
        frames(150, stream=stream),
        events={20: [("a", ("occurred", "m1"))], 80: [("a", ("started", "e1"))],
                100: [("a", ("ended", "e1"))]},
    )  # fmt: skip


def test_read_clips_lists_them_oldest_first_with_their_files(state_dir):
    _two_clips(state_dir)
    _two_clips(state_dir, stream="cam-2")
    rows = vclips.read_clips(state_dir)
    assert [(r["stream"], r["kind"]) for r in rows] == [
        ("cam-1", "moment"),
        ("cam-2", "moment"),
        ("cam-1", "episode"),
        ("cam-2", "episode"),
    ]
    assert all(r["exists"] and r["path"].endswith(".mp4") for r in rows)
    assert [r["stream"] for r in vclips.read_clips(state_dir, stream="cam-2")] == ["cam-2"] * 2
    assert len(vclips.read_clips(state_dir, since="2026-11-10T12:00:05+00:00")) == 2


def test_a_clip_whose_file_is_gone_says_so(state_dir):
    _two_clips(state_dir)
    first = vclips.read_clips(state_dir)[0]
    from pathlib import Path

    Path(first["path"]).unlink()
    assert vclips.read_clips(state_dir)[0]["exists"] is False


def test_the_clips_verb_lists_them_as_json_and_as_text(state_dir):
    _two_clips(state_dir)
    done = run_cli(["clips", "cam-1", "--json"], state_dir=state_dir)
    assert done.returncode == 0, done.stdout + done.stderr
    rows = envelope(done)["value"]["clips"]
    assert [r["kind"] for r in rows] == ["moment", "episode"]
    text = run_cli(["clips"], state_dir=state_dir)
    assert text.returncode == 0, text.stderr
    assert "moment" in text.stdout and "20261110T120001Z-a-m1.mp4" in text.stdout
    none = run_cli(["clips", "cam-9"], state_dir=state_dir)
    assert none.returncode == 0 and "no clips" in none.stdout


def test_clips_is_a_read_skill():
    from axiom.extensions.builtins.video import skills

    spec = {s.name: s for s in skills.SPECS}["video.clips"]
    assert spec.risk == "read" and not spec.side_effects
    assert "mcp" in spec.surfaces
    assert "clips" in cli.VERBS


@pytest.mark.acceptance("VID-044")
def test_status_prints_a_line_for_a_source_that_keeps_clips():
    row = {
        "clips": {
            "enabled": True,
            "state": "running",
            "recording": 1,
            "written": 3,
            "failed": 0,
            "deleted": 1,
            "bytes": 1_800_000,
            "last": "/state/video/clips/cam-1/x.mp4",
        }
    }
    out = io.StringIO()
    with redirect_stdout(out):
        cli._print_clips_of(row)
    assert out.getvalue().strip() == (
        "clips: running, 1 recording, 3 written, 1 deleted, 1.8 MB; last /state/video/clips/cam-1/x.mp4"
    )


@pytest.mark.acceptance("VID-044")
def test_status_prints_why_a_source_keeps_no_clip_and_nothing_when_it_has_no_table():
    failed = {"clips": {"enabled": True, "state": "failed", "last_error": "fps 30 is above "
              "fps_cap 10", "fix": "set fps = 10 or less"}}  # fmt: skip
    out = io.StringIO()
    with redirect_stdout(out):
        cli._print_clips_of(failed)
        cli._print_clips_of({"clips": {"enabled": False}})
        cli._print_clips_of({})
    assert out.getvalue().splitlines() == [
        "  clips: failed: fps 30 is above fps_cap 10",
        "    fix: set fps = 10 or less",
    ]
