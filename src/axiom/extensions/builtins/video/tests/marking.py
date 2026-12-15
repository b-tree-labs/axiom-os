# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Helpers for the ``color-marker`` tests: an attachment for a marker set, and a run.

The timing is ``reference-match``'s test timing (:data:`.matching.TIMING`): a zone is
reported after five seconds of frames, left after two, and a heartbeat is far enough
away that only the tests about heartbeats see one.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.video.color_marker import ColorMarkerTrigger
from axiom.extensions.builtins.video.triggers import TriggerEvent

from .matching import TIMING
from .scenes import seconds_after_t0


def attach(path: Path, **settings: Any) -> dict[str, Any]:
    """An attachment's config for the marker set at ``path``: what the factory is given."""
    return {"marker_set": str(path), **TIMING, **settings}


def trigger_for(path: Path, **settings: Any) -> ColorMarkerTrigger:
    trigger = ColorMarkerTrigger(attach(path, **settings))
    trigger.start()
    return trigger


def run(trigger: ColorMarkerTrigger, scene: Iterable[Any]) -> list[TriggerEvent]:
    out: list[TriggerEvent] = []
    for frame in scene:
        out.extend(trigger.observe(frame))
    return out


def watch(
    trigger: ColorMarkerTrigger, scene: Iterable[Any], marker: str
) -> tuple[list[tuple[float, str, tuple[str, ...]]], list[TriggerEvent]]:
    """``(seconds, state, reasons)`` of ``marker`` after every frame, from ``health()``, and
    every event the frames gave."""
    seen, events = [], []
    for frame in scene:
        events.extend(trigger.observe(frame))
        row = trigger.health()["markers"][marker]
        seen.append((seconds_after_t0(frame.ts), row["state"], tuple(row["reasons"])))
    return seen, events


def last(trigger: ColorMarkerTrigger, marker: str) -> dict[str, Any]:
    """What ``health()`` says about ``marker`` now."""
    return trigger.health()["markers"][marker]


def of(events: Iterable[TriggerEvent], marker: str) -> list[TriggerEvent]:
    return [e for e in events if e.detail.get("marker") == marker]


__all__ = ["attach", "last", "of", "run", "trigger_for", "watch"]
