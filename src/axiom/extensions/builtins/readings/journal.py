# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""An instrument's journal: every instant it read, written first (RDG-005, RDG-008, RDG-009).

``<state>/readings/journal/<name>/`` is a ``DAQJournal`` written through a
``DAQConsolidator``: producer ``readings-<name>``, feed ``readings.<name>``,
``measured``, the channel map's ``schema_ref`` as the record's schema, the sensor's time
as ``ts`` and the node's as ``tags.received_at``.

**One writer.** Only the copy holding the instrument's claim writes it, through
:class:`ReadingsJournal`. Its lock is also what a reader in that process holds, because
a ``DAQJournal`` is not shared between threads otherwise.

**Repeats.** A record's identity in its feed is its time. The writer keeps the times of
the newest :data:`RECENT` records, read from the journal's tail when it opens it, and a
record whose time is among them is not written: it is counted in ``repeats``. A copy
that takes an instrument over writes what it read while it waited, and this is what
drops what the previous holder already wrote.

**Size.** ``max_journal_mb`` bounds it. For ``open`` and ``internal`` the oldest segments
go (``drop_oldest``, the journal's ``dropped``). A controlled class is never dropped: the
journal refuses the record (``block_producer``), and it is counted in ``unwritten``.
"""

from __future__ import annotations

import json
import threading
import time
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from axiom.extensions.builtins.instrument.shared.ledger import (
    lines,
    repair_torn_tail,
    segment_paths,
)
from axiom.extensions.builtins.instrument.shared.state import checked_name

from .record import iso
from .sources import Instant

if TYPE_CHECKING:
    from axiom.extensions.builtins.data_platform.daq import DAQJournal, JournaledRecord

    from .connector import ReadingsConnector

#: Records per segment file: the DAQ journal's own default.
SEGMENT_RECORDS = 1000
#: How many of the newest records' times the writer keeps to find repeats: as many as a
#: waiting copy keeps (``capture.STANDBY_KEEP``), so a takeover finds every one.
RECENT = 10_000
MB = 1024 * 1024
SOURCE_CLASS = "measured"
DIRNAME = "journal"


def journal_dir(state_dir: Path, name: str) -> Path:
    """``name``'s journal. The name comes from outside, so it is checked before it is a path."""
    return Path(state_dir) / "readings" / DIRNAME / checked_name(name)


def producer_id(name: str) -> str:
    return f"readings-{name}"


def feed_of(name: str) -> str:
    return f"readings.{name}"


def policy_for(sensitivity: str) -> Any:
    """``block_producer`` for a controlled class, ``drop_oldest`` otherwise (the DAQ core's rule)."""
    from axiom.extensions.builtins.data_platform.daq.envelope import CONTROLLED_SENSITIVITIES
    from axiom.extensions.builtins.data_platform.daq.journal import OverflowPolicy

    if sensitivity in CONTROLLED_SENSITIVITIES:
        return OverflowPolicy.BLOCK_PRODUCER
    return OverflowPolicy.DROP_OLDEST


def _parsed(line: bytes) -> JournaledRecord | None:
    from axiom.extensions.builtins.data_platform.daq import JournaledRecord

    try:
        return JournaledRecord.from_dict(json.loads(line))
    except (KeyError, TypeError, ValueError):
        return None  # a line cut short by a power loss is not a record


def read_all(state_dir: Path, name: str) -> list[JournaledRecord]:
    """Every record in ``name``'s journal, in the order written. Creates nothing."""
    out = []
    for path in segment_paths(journal_dir(state_dir, name)):
        for line in lines(path):
            rec = _parsed(line)
            if rec is not None:
                out.append(rec)
    return out


class ReadingsJournal:
    """The one writer of one instrument's journal."""

    def __init__(
        self,
        state_dir: Path,
        name: str,
        *,
        schema_id: str,
        sensitivity: str,
        max_bytes: int | None,
        segment_records: int = SEGMENT_RECORDS,
        recent: int = RECENT,
    ) -> None:
        from axiom.extensions.builtins.data_platform.daq import DAQConsolidator, DAQJournal

        self.name = name
        self.schema_id = schema_id
        self.sensitivity = sensitivity
        self.root = journal_dir(state_dir, name)
        self.root.mkdir(parents=True, exist_ok=True)
        repair_torn_tail(self.root)
        self.lock = threading.RLock()
        self.journal: DAQJournal = DAQJournal(
            self.root,
            max_bytes=max_bytes,
            policy=policy_for(sensitivity),
            segment_records=segment_records,
        )
        self._consolidator = DAQConsolidator(
            producer_id=producer_id(name),
            feed=feed_of(name),
            journal=self.journal,
            source_class=SOURCE_CLASS,
            sensitivity=sensitivity,
        )
        self._recent: deque[str] = deque(maxlen=max(1, recent))
        self._recent_set: set[str] = set()
        self.written = 0
        self.repeats = 0
        self.unwritten = 0
        self._load_recent()

    @classmethod
    def for_connector(cls, connector: ReadingsConnector, *, state_dir: Path) -> ReadingsJournal:
        from .channels import read_channel_map

        cmap = read_channel_map(connector.channel_map)
        return cls(
            state_dir,
            connector.name,
            schema_id=cmap.schema_ref,
            sensitivity=connector.sensitivity,
            max_bytes=int(connector.max_journal_mb) * MB,
        )

    def _load_recent(self) -> None:
        """The times of the newest records on disk, newest last."""
        found: list[str] = []
        for path in reversed(segment_paths(self.root)):
            for line in reversed(lines(path)):
                rec = _parsed(line)
                if rec is not None:
                    found.append(rec.record.ts)
                if len(found) >= (self._recent.maxlen or 0):
                    break
            if len(found) >= (self._recent.maxlen or 0):
                break
        for ts in reversed(found):
            self._remember(ts)

    def _remember(self, ts: str) -> None:
        if len(self._recent) == self._recent.maxlen:
            self._recent_set.discard(self._recent[0])
        self._recent.append(ts)
        self._recent_set.add(ts)

    def is_repeat(self, ts: str) -> bool:
        return ts in self._recent_set

    def write(
        self, instant: Instant, *, received_at: float | None = None
    ) -> JournaledRecord | None:
        """Journal one instant. ``None`` when it was a repeat or the journal refused it."""
        from axiom.extensions.builtins.data_platform.daq import ConsolidatedRecord
        from axiom.extensions.builtins.data_platform.daq.journal import JournalFull

        ts = iso(instant.ts)
        values = dict(instant.values)
        record = ConsolidatedRecord(
            schema_id=self.schema_id,
            ts=ts,
            values=values,
            tags={"received_at": iso(time.time() if received_at is None else received_at)},
            quality="uncertain" if any(v is None for v in values.values()) else "good",
            sensitivity=self.sensitivity,
        )
        with self.lock:
            if self.is_repeat(ts):
                self.repeats += 1
                return None
            try:
                journaled = self._consolidator.consume(record)
            except JournalFull:
                self.unwritten += 1
                return None
            self._remember(ts)
            self.written += 1
            return journaled

    def read(self, offset: int, limit: int) -> list[tuple[int, JournaledRecord]]:
        with self.lock:
            return self.journal.read(offset, limit)

    def read_all(self) -> list[JournaledRecord]:
        with self.lock:
            return [rec for _, rec in self.journal.read(self.journal.head, limit=10**12)]

    def health(self) -> dict[str, Any]:
        with self.lock:
            j = self.journal
            return {
                "records": j.end - j.head,
                "bytes": j.size_bytes(),
                "max_bytes": j.max_bytes,
                "policy": j.policy.value,
                "dropped": j.dropped,
                "unwritten": self.unwritten,
                "repeats": self.repeats,
                "written": self.written,
                "head": j.head,
                "end": j.end,
            }


__all__ = [
    "DIRNAME",
    "MB",
    "RECENT",
    "ReadingsJournal",
    "SEGMENT_RECORDS",
    "SOURCE_CLASS",
    "feed_of",
    "journal_dir",
    "policy_for",
    "producer_id",
    "read_all",
]
