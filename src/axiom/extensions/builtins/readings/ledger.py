# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The events of each instrument's triggers, in a DAQ journal of their own (RDG-014).

``<state>/readings/events/<name>/``: producer ``readings-<name>``, one feed per trigger
(``readings.<trigger name>``), ``estimated``, ``model_ref`` the trigger's
``name@version``, schema ``readings/trigger-event-v1``. Written the way video's events
are (``instrument/shared/ledger``): one writer at a time across processes, a torn last
line repaired. Read oldest first, by time across instruments.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.instrument.shared.ledger import EventLedger, parse_since

from .triggers import TriggerEvent

DIRNAME = "events"
SCHEMA_ID = "readings/trigger-event-v1"
SOURCE_CLASS = "estimated"

LEDGER = EventLedger(
    kind="readings", dirname=DIRNAME, schema_id=SCHEMA_ID, source_class=SOURCE_CLASS
)


def journal_dir(state_dir: Path, stream: str) -> Path:
    return LEDGER.journal_dir(state_dir, stream)


def append(event: TriggerEvent, state_dir: Path) -> None:
    """Journal ``event`` in its instrument's event journal."""
    LEDGER.append(event, state_dir)


def read(
    state_dir: Path, *, stream: str | None = None, since: str | datetime | None = None
) -> list[dict[str, Any]]:
    """Every event, oldest first, optionally one instrument's, optionally at or after ``since``."""
    return LEDGER.read(state_dir, stream=stream, since=since)


__all__ = [
    "DIRNAME",
    "LEDGER",
    "SCHEMA_ID",
    "SOURCE_CLASS",
    "append",
    "journal_dir",
    "parse_since",
    "read",
]
