# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-053: what ``reference-position`` writes to the ledger. Its first reading is a moment;
a move of ``report_change`` or more from the last position it wrote is one moment; going
unknown opens an episode (``started``) that reading again ends (``ended``), under one
incident key; and a heartbeat at least every ``heartbeat_s``, in every state. Every event
names the item, the set and its version, the position or the reasons, and carries no frame.
"""

from __future__ import annotations

from .positions import SIZE, scene, slider_set, trigger_for, watch


def _kinds(events):
    return [(e.kind, e.detail.get("change")) for e in events]


def test_a_steady_picture_writes_its_first_reading_and_then_nothing(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    _, events = watch(trigger, scene([100.0] * 50))
    assert _kinds(events) == [("occurred", "read")]
    d = events[0].detail
    assert d["item"] == "slider" and d["position_set"] == "sliders" and d["heuristic"] is True
    assert "array" not in d and "picture" not in d


def test_a_move_is_one_moment_and_a_wobble_below_report_change_is_none(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"), report_change=10 / SIZE[1])
    tops = [100.0] * 20 + [104.0] * 20 + [130.0] * 20  # 4 px: below; then 26 px: a move
    _, events = watch(trigger, scene(tops))
    assert _kinds(events) == [("occurred", "read"), ("occurred", "moved")]
    assert events[1].detail["moved_by"] > 25 / SIZE[1]


def test_losing_the_picture_is_one_episode(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"))
    _, events = watch(trigger, scene([100.0] * 10 + [None] * 10 + [100.0] * 10))
    assert _kinds(events) == [("occurred", "read"), ("started", None), ("ended", None)]
    assert events[1].incident_key == events[2].incident_key
    assert "unmatched" in events[1].detail["reasons"]


def test_a_heartbeat_comes_in_every_state(tmp_path):
    trigger = trigger_for(slider_set(tmp_path / "set"), heartbeat_s=2.0)
    _, events = watch(trigger, scene([100.0] * 30 + [None] * 30))
    beats = [e for e in events if e.detail.get("change") == "heartbeat"]
    states = {e.detail["state"] for e in beats}
    assert states == {"read", "unknown"}
