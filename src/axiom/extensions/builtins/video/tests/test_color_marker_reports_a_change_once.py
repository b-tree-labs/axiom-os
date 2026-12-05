# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""VID-037 and VID-038: over time a marker follows ``reference-match``'s rule, and a marker
not seen is never reported as having left.

A zone is reported after ``dwell_s`` (5 s here), left after ``leave_s`` (2 s) without
agreement, and one move is one ``started``/``ended`` pair. A marker hidden and seen
again where it was is a return; while it is hidden its state is ``unknown`` (reason
``unseen``), never ``changing``.
"""

from __future__ import annotations

import pytest

from .markers import (
    AT_LEFT,
    AT_LEFT_LOW,
    AT_RIGHT,
    BETWEEN,
    Segment,
    marker_scene,
    write_marker_set,
)
from .marking import of, run, trigger_for, watch
from .matching import at, changes, kinds


@pytest.fixture
def markers(tmp_path):
    return write_marker_set(tmp_path / "markers.json")


def test_a_move_between_zones_is_one_change(markers):
    events = of(
        run(
            trigger_for(markers),
            marker_scene(Segment(10, {"red": AT_LEFT}), Segment(10, {"red": AT_RIGHT})),
        ),
        "red",
    )
    assert kinds(events) == ["occurred", "started", "ended"]
    started, ended = changes(events)
    assert started.incident_key == ended.incident_key
    assert started.incident_key.startswith("cam-1:color-marker@0.1.0:red-")
    assert "status" not in started.incident_key
    assert (started.detail["from"], ended.detail["from"], ended.detail["to"]) == (
        "left",
        "left",
        "right",
    )
    assert ended.detail["returned"] is False
    assert at(started) == pytest.approx(12.0, abs=1.0)
    assert at(ended) == pytest.approx(15.0, abs=1.0)


def test_a_move_to_no_zone_is_a_change_too(markers):
    events = of(
        run(
            trigger_for(markers),
            marker_scene(Segment(10, {"red": AT_LEFT}), Segment(10, {"red": BETWEEN})),
        ),
        "red",
    )
    assert kinds(events) == ["occurred", "started", "ended"]
    assert events[-1].detail["to"] == "elsewhere"


def test_a_marker_hidden_for_less_than_leave_s_changes_nothing(markers):
    scene = marker_scene(
        Segment(8, {"red": AT_LEFT}), Segment(1, {"red": None}), Segment(8, {"red": AT_LEFT})
    )
    assert kinds(of(run(trigger_for(markers), scene), "red")) == ["occurred"]


def test_a_marker_hidden_then_seen_where_it_was_is_a_return_not_a_change(markers):
    trigger = trigger_for(markers)
    scene = marker_scene(
        Segment(8, {"red": AT_LEFT}), Segment(6, {"red": None}), Segment(8, {"red": AT_LEFT})
    )
    seen, events = watch(trigger, scene, "red")
    events = of(events, "red")
    assert kinds(events) == ["occurred", "started", "ended"]
    assert events[-1].detail["returned"] is True and events[-1].detail["to"] == "left"
    hidden = [(state, reasons) for t, state, reasons in seen if 11.0 <= t < 14.0]
    assert hidden and set(hidden) == {("unknown", ("unseen",))}, "not seen is not moved"
    assert trigger.health()["markers"]["red"]["returned"] == 1
    assert trigger.health()["markers"]["red"]["changes"] == 0


def test_while_it_moves_between_zones_the_state_is_changing(markers):
    trigger = trigger_for(markers)
    scene = marker_scene(Segment(8, {"red": AT_LEFT}), Segment(8, {"red": AT_RIGHT}))
    seen, _ = watch(trigger, scene, "red")
    moving = {state for t, state, _ in seen if 10.5 <= t < 12.5}
    assert moving == {"changing"}


def test_two_markers_report_independently(markers):
    scene = marker_scene(
        Segment(10, {"red": AT_LEFT, "neon": AT_LEFT_LOW}),
        Segment(10, {"red": AT_RIGHT, "neon": AT_LEFT_LOW}),
    )
    events = run(trigger_for(markers), scene)
    assert kinds(of(events, "red")) == ["occurred", "started", "ended"]
    assert kinds(of(events, "neon")) == ["occurred"]
    assert {e.detail["state"] for e in of(events, "neon")} == {"left"}
    keys = {e.incident_key for e in events if e.kind == "occurred"}
    assert len(keys) == 2, "each marker has its own status key"


def test_a_heartbeat_comes_in_every_state(markers):
    trigger = trigger_for(markers, heartbeat_s=4.0)
    scene = marker_scene(
        Segment(12, {"red": AT_LEFT}), Segment(12, {"red": None}), Segment(12, {"red": AT_LEFT})
    )
    events = of(run(trigger, scene), "red")
    beats = [e for e in events if e.detail.get("heartbeat")]
    assert {e.detail["state"] for e in beats} >= {"left", "unknown"}
    hidden = [e for e in beats if 13.0 <= at(e) < 24.0]
    assert hidden and all(
        (e.detail["state"], e.detail["reasons"]) == ("unknown", ["unseen"]) for e in hidden
    ), "a heartbeat while the marker is hidden says why it is unknown"
    times = [at(e) for e in events]
    assert max(b - a for a, b in zip(times, times[1:])) <= 4.0 + 1.0


def test_a_reconnect_keeps_the_reported_zone(markers):
    scene = marker_scene(
        Segment(10, {"red": AT_LEFT}), Segment(10, {"red": AT_LEFT}, session="s2", gap_s=1.0)
    )
    assert kinds(of(run(trigger_for(markers), scene), "red")) == ["occurred"]
