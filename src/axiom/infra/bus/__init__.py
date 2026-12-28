# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Axiom event bus v2 — NATS-shape subjects, swappable transports.

Public API:

    from axiom.infra.bus import EventBus, Event, Subscription, FailMode

See `docs/specs/spec-event-bus.md` for the full design.
"""

from __future__ import annotations

import threading

from axiom.infra.bus import durable_log, log_files, log_limits
from axiom.infra.bus.event_bus import (
    DEFAULT_HISTORY_LIMIT,
    UNBOUNDED_HISTORY,
    EventBus,
    current_event,
)
from axiom.infra.bus.in_process import InProcessTransport
from axiom.infra.bus.subjects import (
    InvalidSubjectError,
    subject_matches,
    validate_pattern,
    validate_subject,
)
from axiom.infra.bus.transport import BusTransport
from axiom.infra.bus.types import Event, EventHandler, FailMode, Subscription

# ---------------------------------------------------------------------------
# Process-default `EventBus` — needed by manifest-declared hook handlers
# that publish chained events (e.g., hygiene/diagnostics handlers that
# emit `keel.escalation` or `doctor.patch_complete`). Every process (the
# server, the background service, timer jobs, a command) gets a durable one,
# writing to the node's shared bus log (`durable_log`), so a reader in another
# process sees what this one published. Tests can replace via
# `set_default_eventbus()`.
# ---------------------------------------------------------------------------

_default_eventbus: EventBus | None = None
_default_eventbus_lock = threading.Lock()


def get_default_eventbus() -> EventBus:
    """Return the lazily-instantiated process default `EventBus`.

    The default appends a projection of every event to the node's durable
    bus log, ``<state dir>/bus/events-<YYYYMMDD>-<n>.jsonl``, shared by every
    process on the node (see `axiom.infra.bus.durable_log`). ``AXIOM_BUS_LOG=0``
    keeps it in memory only.
    """
    global _default_eventbus
    with _default_eventbus_lock:
        if _default_eventbus is None:
            _default_eventbus = durable_log.default_bus()
        return _default_eventbus


def set_default_eventbus(bus: EventBus | None) -> None:
    """Replace the process default. Tests + early-startup production wiring."""
    global _default_eventbus
    with _default_eventbus_lock:
        _default_eventbus = bus


__all__ = [
    "DEFAULT_HISTORY_LIMIT",
    "UNBOUNDED_HISTORY",
    "BusTransport",
    "Event",
    "EventBus",
    "EventHandler",
    "FailMode",
    "InProcessTransport",
    "InvalidSubjectError",
    "Subscription",
    "current_event",
    "durable_log",
    "log_files",
    "log_limits",
    "get_default_eventbus",
    "set_default_eventbus",
    "subject_matches",
    "validate_pattern",
    "validate_subject",
]
