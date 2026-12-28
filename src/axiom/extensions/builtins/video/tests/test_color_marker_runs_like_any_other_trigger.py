# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-034 with VID-010 and VID-015: ``color-marker`` is a built-in registered exactly as a
consumer's trigger would be, and runs in the runner like any other.

It is a ``[[video_triggers]]`` block in this extension's manifest, so discovery finds
it as ``builtin`` and ``list --triggers`` shows it. In a runner its events reach the
journal and capture closes a change it leaves open. ``status`` gives one line per
marker (VID-038). The skills that describe the triggers name it.
"""

from __future__ import annotations

import time
import tomllib
from pathlib import Path

import pytest

from axiom.extensions.builtins.video import ledger, runner
from axiom.extensions.builtins.video import triggers as vt
from axiom.extensions.builtins.video.bus import FrameBus
from axiom.extensions.builtins.video.color_marker import ColorMarkerTrigger
from axiom.extensions.builtins.video.commands import cli

from .harness import envelope, run_cli, until
from .markers import AT_LEFT, AT_RIGHT, Segment, marker_scene, write_marker_set
from .marking import attach, run, trigger_for

FACTORY = "axiom.extensions.builtins.video.color_marker:ColorMarkerTrigger"
MANIFEST = Path(vt.__file__).parent / "axiom-extension.toml"


@pytest.fixture
def markers(tmp_path):
    return write_marker_set(tmp_path / "markers.json")


@pytest.fixture
def catalog():
    return vt.TriggerCatalog(
        entries={"color-marker": vt.TriggerEntry("color-marker", FACTORY, "builtin")}
    )


@pytest.fixture
def bus():
    return FrameBus("cam-1")


def _publish(bus, scene, triggers):
    """Publish each frame once the trigger has taken the last, so none is dropped."""
    for i, frame in enumerate(scene, start=1):
        bus.publish(frame)
        deadline = time.monotonic() + 10.0
        while triggers.health()[0]["frames"] < i:
            assert time.monotonic() < deadline, f"frame {i} was not observed"
            time.sleep(0.001)


def _seen(triggers, n):
    def health():
        (row,) = triggers.health()
        return row

    until(lambda: health()["frames"] + health()["dropped"] >= n)
    return health()


# ---- registered like a consumer's ----------------------------------------------------


def test_the_manifest_declares_it_as_a_block_beside_the_others():
    blocks = tomllib.loads(MANIFEST.read_text(encoding="utf-8"))["video_triggers"]
    assert {"name": "color-marker", "factory": FACTORY} in blocks
    assert [b["name"] for b in blocks] == [
        "motion",
        "reference-match",
        "color-marker",
        "reference-position",
    ]


def test_discovery_finds_it_as_a_builtin_that_says_it_is_a_heuristic():
    found = vt.discover_triggers()
    assert found.entry("color-marker").origin == "builtin"
    row = next(r for r in found.rows() if r["name"] == "color-marker")
    assert (row["state"], row["version"]) == ("registered", "0.1.0")
    assert "heuristic" in row["description"]
    assert found.entry("color-marker").load() is ColorMarkerTrigger


def test_list_triggers_shows_it(state_dir):
    done = run_cli(["list", "--triggers", "--json"], state_dir=state_dir)
    assert done.returncode == 0, done.stderr
    rows = {t["name"]: t for t in envelope(done)["value"]["triggers"]}
    assert rows["color-marker"]["origin"] == "builtin"
    assert rows["color-marker"]["state"] == "registered"


def test_the_skills_name_what_it_answers():
    from axiom.extensions.builtins.video.skills import SPECS

    spec = {s.name: s for s in SPECS}
    assert "color-marker" in spec["video.list"].description
    assert "marker" in spec["video.events"].description


# ---- in the runner ----------------------------------------------------------------------


def test_in_a_runner_its_events_reach_the_journal(state_dir, bus, catalog, markers):
    triggers = runner.TriggerSet("cam-1", bus=bus, state_dir=state_dir, catalog=catalog)
    result = triggers.apply([{"name": "color-marker", **attach(markers)}])
    assert result["errors"] == [] and result["running"] == ["color-marker"]
    scene = marker_scene(Segment(10, {"red": AT_LEFT}), Segment(10, {"red": AT_RIGHT}))
    _publish(bus, scene, triggers)
    health = _seen(triggers, len(scene))
    assert health["dropped"] == 0 and health["errors"] == 0
    triggers.stop()
    rows = ledger.read(state_dir)
    assert [r["kind"] for r in rows] == ["occurred", "started", "ended"]
    assert rows[1]["incident_key"] == rows[2]["incident_key"]
    assert {r["detail"]["marker"] for r in rows} == {"red"}
    assert health["health"]["markers"]["red"]["state"] == "right"


def test_stopping_capture_closes_an_open_change(state_dir, bus, catalog, markers):
    triggers = runner.TriggerSet("cam-1", bus=bus, state_dir=state_dir, catalog=catalog)
    triggers.apply([{"name": "color-marker", **attach(markers)}])
    scene = marker_scene(Segment(10, {"red": AT_LEFT}), Segment(4, {"red": AT_RIGHT}))
    _publish(bus, scene, triggers)
    _seen(triggers, len(scene))
    triggers.stop()
    rows = ledger.read(state_dir)
    assert [r["kind"] for r in rows] == ["occurred", "started", "ended"]
    assert rows[-1]["detail"]["closed_by"] == runner.CLOSED_BY
    assert "to" not in rows[-1]["detail"]


# ---- what status says ---------------------------------------------------------------------


def test_status_text_shows_each_marker_with_its_state_and_since(capsys, markers):
    trigger = trigger_for(markers)
    run(trigger, marker_scene(Segment(10, {"red": AT_LEFT})))
    cli._print_triggers_of(
        {
            "attached": ["color-marker"],
            "triggers": [
                {
                    "name": "color-marker",
                    "trigger": "color-marker@0.1.0",
                    "state": "running",
                    "frames": 20,
                    "events": 1,
                    "errors": 0,
                    "dropped": 0,
                    "health": trigger.health(),
                }
            ],
        }
    )
    out = capsys.readouterr().out
    red = next(line for line in out.splitlines() if "marker red" in line)
    assert "left" in red and "since" in red
    neon = next(line for line in out.splitlines() if "marker neon" in line)
    assert "unknown" in neon and "unseen" in neon
    assert "marker set test-markers version 2026-12-03.1" in out
