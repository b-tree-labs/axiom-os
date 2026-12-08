# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Completion is also published as an event (ADR-297 D6a), so a chain's fan-in can wake on it.

The lifecycle takes a ``publish(subject, payload)`` hook and knows nothing of
the bus. :func:`bus_publisher` is the real call behind that hook: the
platform's event bus, as other extensions publish to it.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

SOURCE = "workloads"
#: One subject per way a workload ends.
SUBJECTS = {
    "completed": "workloads.completed",
    "failed": "workloads.failed",
    "canceled": "workloads.canceled",
}

Publish = Callable[[str, Mapping[str, Any]], None]


def bus_publisher(bus: Any = None) -> Publish:
    """A ``publish`` hook that publishes on ``bus``, or on the process default bus."""

    def publish(subject: str, payload: Mapping[str, Any]) -> None:
        target = bus
        if target is None:
            from axiom.infra.bus import get_default_eventbus

            target = get_default_eventbus()
        target.publish(subject, dict(payload), source=SOURCE)

    return publish


__all__ = ["SOURCE", "SUBJECTS", "Publish", "bus_publisher"]
