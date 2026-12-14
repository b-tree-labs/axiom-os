# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The event ledger: every ``TriggerEvent``, in its source's DAQ journal (VID-012, VID-022..026).

spec-video §Events. Each source has one journal, ``<state>/video/journal/<source>/``:
the data platform's ``DAQJournal``, written through a ``DAQConsolidator``, so an event
is stored exactly as a reading is. Each trigger is a feed of its own, with a gapless
``seq`` and a hash chain, and names itself as the model that produced the event.

One writer at a time per source: every append holds an in-process lock and an
exclusive file lock beside the journal, re-reads the journal if another process
wrote to it since this one last did, and first truncates a last line a power loss
cut short. A reader skips any line that does not parse and never creates anything.

The journal is the record and the end of the pipeline: nothing here routes, sends
or deletes an event. ``events.jsonl``, which releases before the journal appended
to, is read and never written.

How an event journal is written and read is every kind's (``instrument/shared/ledger``,
ADR-275 D8); this module binds it to video's directory, schema and names.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Iterator
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from axiom.extensions.builtins.instrument.shared.ledger import (
    LOCK_FILENAME,
    EventLedger,
    lines,
    parse_since,
)

from .triggers import TriggerEvent

if TYPE_CHECKING:
    from axiom.extensions.builtins.data_platform.daq import ConsolidatedRecord, JournaledRecord

#: ``<state>/video/journal/<source>/``: one DAQ journal per source.
JOURNAL_DIRNAME = "journal"
#: What releases before the journal appended every event to. Read here, never written.
LEGACY_FILENAME = "events.jsonl"
#: The record's schema, and the envelope's classification (spec-video §Events).
SCHEMA_ID = "video/trigger-event-v1"
SOURCE_CLASS = "estimated"
#: What an event that does not say is written as, and what an earlier release wrote (ADR-267).
SENSITIVITY = "internal"
PRODUCER_PREFIX = "video-"
FEED_PREFIX = "video."
#: Records per segment file: the DAQ journal's own default.
SEGMENT_RECORDS = 1000

#: Video's event journals.
LEDGER = EventLedger(
    kind="video", dirname=JOURNAL_DIRNAME, schema_id=SCHEMA_ID, source_class=SOURCE_CLASS
)


def journal_dir(state_dir: Path, stream: str) -> Path:
    return LEDGER.journal_dir(state_dir, stream)


def legacy_path(state_dir: Path) -> Path:
    return Path(state_dir) / "video" / LEGACY_FILENAME


def producer_id(stream: str) -> str:
    return LEDGER.producer_id(stream)


def feed_of(trigger: str) -> str:
    """``motion@0.1.0`` is feed ``video.motion``: a new version is a new model, not a new feed."""
    return LEDGER.feed_of(trigger)


def to_record(event: TriggerEvent) -> ConsolidatedRecord:
    return LEDGER.to_record(event)


def from_record(rec: JournaledRecord) -> dict[str, Any] | None:
    """The event's row exactly as it was written, or ``None`` for a record that is not one."""
    return LEDGER.from_record(rec)


def append(event: TriggerEvent, state_dir: Path) -> None:
    """Journal ``event`` in its source's journal, as the one writer of that journal."""
    LEDGER.append(event, state_dir, segment_records=SEGMENT_RECORDS)


def _legacy_rows(state_dir: Path, stream: str | None) -> Iterator[dict[str, Any]]:
    # Read-only: what releases before the journal wrote. Reading it goes in a later
    # release, marked `# contract:`, once no node's history is only here.
    for line in lines(legacy_path(state_dir)):
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and (stream is None or row.get("stream") == stream):
            row.setdefault("sensitivity", SENSITIVITY)  # all an earlier release wrote
            yield row


def read(
    state_dir: Path, *, stream: str | None = None, since: str | datetime | None = None
) -> list[dict[str, Any]]:
    """Every event, oldest first, optionally one source's, optionally at or after ``since``.

    By time across sources; within one source, in the order it was written.
    """
    also: list[Iterable[dict[str, Any]]] = [_legacy_rows(state_dir, stream)]
    return LEDGER.read(state_dir, stream=stream, since=since, also=also)


__all__ = [
    "FEED_PREFIX",
    "JOURNAL_DIRNAME",
    "LEDGER",
    "LEGACY_FILENAME",
    "LOCK_FILENAME",
    "PRODUCER_PREFIX",
    "SCHEMA_ID",
    "SEGMENT_RECORDS",
    "SENSITIVITY",
    "SOURCE_CLASS",
    "append",
    "feed_of",
    "from_record",
    "journal_dir",
    "legacy_path",
    "parse_since",
    "producer_id",
    "read",
    "to_record",
]
