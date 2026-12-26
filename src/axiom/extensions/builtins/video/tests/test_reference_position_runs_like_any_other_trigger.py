# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-050 with VID-010 and VID-041: ``reference-position`` is a built-in registered exactly
as a consumer's trigger would be, says what it last read in ``health()``, and draws what it
read for a clip.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from axiom.extensions.builtins.video import triggers as vt

from .positions import scene, slider_set, trigger_for, watch

FACTORY = "axiom.extensions.builtins.video.reference_position:ReferencePositionTrigger"
MANIFEST = Path(vt.__file__).parent / "axiom-extension.toml"


def test_it_is_declared_like_a_consumers_trigger():
    blocks = tomllib.loads(MANIFEST.read_text())["video_triggers"]
    assert {"name": "reference-position", "factory": FACTORY} in blocks
    found = vt.discover_triggers()
    assert found.entry("reference-position").origin == "builtin"
    row = next(r for r in found.rows() if r["name"] == "reference-position")
    assert row["state"] == "registered" and "heuristic" in row["description"]


def test_health_names_the_set_and_each_items_reading(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    watch(trigger, scene([100.0] * 10))
    h = trigger.health()
    assert h["position_set"]["name"] == "sliders" and h["heuristic"] is True
    row = h["items"]["slider"]
    assert set(row) >= {"state", "since", "position", "score", "reference", "reasons", "last_read"}


def test_proof_draws_the_box_searched_and_where_it_matched(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    assert trigger.proof() is None
    watch(trigger, scene([100.0] * 10))
    roles = [m.role for m in trigger.proof().marks]
    assert "watched" in roles and "found" in roles
