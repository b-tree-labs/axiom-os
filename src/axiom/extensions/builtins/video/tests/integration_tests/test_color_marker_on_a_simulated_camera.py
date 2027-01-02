# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""PRD-video §8 Phase 7 acceptance, on a real stream: ``color-marker`` reports a marker that
moves between two zones as one change each time, and the events are listed by
``instrument video events``.

The camera is :class:`SimulatedCamera` (``scene="markers"``: ``markers.marker_scene``'s
view drawn by ffmpeg, a neon marker that stays in the left zone and a red one that is
in the left zone for 10 s and the right zone for 10 s), published as H.264 over RTSP
with a Digest login. The marker set is the unit tests' set, written from the scene's
description and never from the stream, at the stream's size, so the test also shows
that colors measured off a description survive a real encoder's chroma subsampling.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from axiom.extensions.builtins.video import connector as vc
from axiom.extensions.builtins.video import ledger

from ..harness import envelope, run_cli, stop_everything, until, vault_set
from ..markers import write_marker_set
from .camera import MISSING, SimulatedCamera

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(bool(MISSING), reason=f"needs {', '.join(MISSING)} on PATH"),
]

REF = "foreign://video-cam-1"
SETTINGS = "sample_s = 0.5\ndwell_s = 2.0\nleave_s = 1.0\nheartbeat_s = 4.0\n"


@pytest.fixture
def node(state_dir: Path, file_vault, monkeypatch):
    for key in ("AXIOM_VIDEO_FFMPEG", "AXIOM_VIDEO_FFPROBE"):
        monkeypatch.delenv(key, raising=False)
    yield state_dir
    stop_everything(state_dir)


def _cli(state_dir: Path, *argv: str) -> dict:
    return envelope(run_cli([*argv, "--json"], state_dir=state_dir, timeout=120))


def _watch(state_dir: Path, camera: SimulatedCamera, marker_set: Path) -> None:
    vault_set(state_dir, "video-cam-1", camera.login())
    added = _cli(
        state_dir, "add", "cam-1", "--kind", "rtsp", "--url", camera.url, "--credential-ref", REF
    )
    assert added["ok"], added
    path = vc.connector_path("cam-1", state_dir=state_dir)
    path.write_text(
        path.read_text(encoding="utf-8")
        + '\n[[connector.params.triggers]]\nname = "color-marker"\n'
        + f'marker_set = "{marker_set}"\n'
        + SETTINGS,
        encoding="utf-8",
    )
    assert _cli(state_dir, "start", "cam-1")["ok"]


def _trigger(state_dir: Path) -> dict:
    (row,) = _cli(state_dir, "status", "cam-1")["value"]["sources"]
    return next((t for t in row["triggers"] if t["name"] == "color-marker"), {})


def _red_ended(state_dir: Path) -> list[dict]:
    return [
        r
        for r in ledger.read(state_dir)
        if r["kind"] == "ended" and r["detail"].get("marker") == "red"
    ]


def test_a_marker_that_moves_between_zones_is_one_change_each_time(node, tmp_path):
    marker_set = write_marker_set(tmp_path / "markers.json", working_size=[320, 180])
    with SimulatedCamera(tmp_path, scene="markers") as camera:
        _watch(node, camera, marker_set)
        until(lambda: len(_red_ended(node)) >= 2, timeout=90)
        rows = _cli(node, "events", "cam-1")["value"]["events"]
        watched = _trigger(node)
    assert watched["state"] == "running" and watched["errors"] == 0, watched
    assert {r["trigger"] for r in rows} == {"color-marker@0.1.0"}
    red = [r for r in rows if r["detail"]["marker"] == "red"]
    neon = [r for r in rows if r["detail"]["marker"] == "neon"]
    assert red[0]["kind"] == "occurred" and red[0]["detail"]["state"] in ("left", "right")
    started = {r["incident_key"]: r for r in red if r["kind"] == "started"}
    ended = [r for r in red if r["kind"] == "ended"]
    for row in ended:
        assert row["incident_key"] in started, "each move is one started and one ended"
        assert {row["detail"]["from"], row["detail"]["to"]} == {"left", "right"}
        assert row["detail"]["returned"] is False
    assert {r["kind"] for r in neon} == {"occurred"}, "the marker that stays never changes"
    assert {r["detail"]["state"] for r in neon} == {"left"}
    assert watched["health"]["markers"]["red"]["changes"] >= 2
