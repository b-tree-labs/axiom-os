# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""An event journal per instrument, for any kind (ADR-275 D7, D8; spec-video §Events).

Each instrument's events are one DAQ journal, ``<state>/<kind>/<dirname>/<instrument>/``,
written through a ``DAQConsolidator``, so an event is stored exactly as a reading is.
Each trigger is a feed of its own (``<kind>.<trigger name>``), with a gapless ``seq`` and
a hash chain, and names itself as the model that produced the event.

One writer at a time per journal: every append holds an in-process lock and an
exclusive file lock beside the journal (``writer.lock``), re-reads the journal if
another process wrote to it since this one last did, and first truncates a last line
a power loss cut short. A reader skips any line that does not parse and never creates
anything. Nothing here routes, sends or deletes an event.
"""

from __future__ import annotations

import contextlib
import heapq
import json
import os
import sys
import threading
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .events import DEFAULT_SEVERITY, TriggerEvent
from .state import checked_name

if TYPE_CHECKING:
    from axiom.extensions.builtins.data_platform.daq import (
        ConsolidatedRecord,
        DAQConsolidator,
        DAQJournal,
        JournaledRecord,
    )

#: Records per segment file: the DAQ journal's own default.
SEGMENT_RECORDS = 1000
#: The exclusive lock every writer of one journal holds while it appends.
LOCK_FILENAME = "writer.lock"
SEGMENTS = "segments"
SEGMENT_GLOB = "seg-*.jsonl"
_EXAMPLE = "2026-11-10T08:00:00+00:00"
EARLIEST = datetime.min.replace(tzinfo=UTC)


@contextlib.contextmanager
def exclusive(path: Path) -> Iterator[None]:
    """An exclusive lock on ``path`` across processes, held for one append."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        if sys.platform == "win32":  # pragma: no cover - exercised on Windows nodes only
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_LOCK, 1)
            try:
                yield
            finally:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def segment_paths(root: Path) -> list[Path]:
    return sorted((Path(root) / SEGMENTS).glob(SEGMENT_GLOB))


def fingerprint(root: Path) -> tuple[tuple[str, int], ...]:
    """What is on disk: every segment's name and size. Any other writer's append changes it."""
    seen = []
    for path in segment_paths(root):
        with contextlib.suppress(FileNotFoundError):
            seen.append((path.name, path.stat().st_size))
    return tuple(seen)


def repair_torn_tail(root: Path) -> None:
    """Truncate a last line without its newline: a write a power loss cut short.

    Only a writer holding the lock may do this; a reader skips the line instead.
    """
    paths = segment_paths(root)
    if not paths:
        return
    with paths[-1].open("r+b") as fh:
        size = fh.seek(0, os.SEEK_END)
        if size == 0:
            return
        fh.seek(size - 1)
        if fh.read(1) == b"\n":
            return
        keep, pos = 0, size
        while pos > 0:
            step = min(65536, pos)
            pos -= step
            fh.seek(pos)
            cut = fh.read(step).rfind(b"\n")
            if cut >= 0:
                keep = pos + cut + 1
                break
        fh.truncate(keep)
        fh.flush()
        os.fsync(fh.fileno())


def parse_since(text: str) -> datetime:
    """An ISO-8601 time (a date alone is its midnight); without an offset it is local time.

    ``ValueError`` with an example otherwise.
    """
    try:
        when = datetime.fromisoformat(str(text).strip())
    except ValueError:
        raise ValueError(
            f"since {text!r} is not an ISO-8601 time; write one like {_EXAMPLE}, or a date like 2026-11-10"
        ) from None
    return when.astimezone()  # aware: kept; naive: read as local time


def lines(path: Path) -> list[bytes]:
    try:
        return path.read_bytes().splitlines()
    except FileNotFoundError:
        return []


def when(row: dict[str, Any]) -> datetime:
    """A row's ``ts`` as an aware time; one that does not read sorts first."""
    try:
        at = datetime.fromisoformat(str(row.get("ts")))
    except (TypeError, ValueError):
        return EARLIEST
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


@dataclass(frozen=True)
class EventLedger:
    """One kind's event journals: ``<state>/<kind>/<dirname>/<instrument>/``."""

    kind: str
    dirname: str
    schema_id: str
    #: What an event is to the envelope: a versioned algorithm's reading, not a sensor's.
    source_class: str = "estimated"

    def root(self, state_dir: Path) -> Path:
        return Path(state_dir) / self.kind / self.dirname

    def journal_dir(self, state_dir: Path, stream: str) -> Path:
        """One instrument's journal. Its name comes from outside, so it is checked first."""
        return self.root(state_dir) / checked_name(stream)

    def producer_id(self, stream: str) -> str:
        return f"{self.kind}-{stream}"

    def feed_of(self, trigger: str) -> str:
        """``motion@0.1.0`` is feed ``<kind>.motion``: a new version is a new model, not a new feed."""
        return f"{self.kind}." + trigger.split("@", 1)[0]

    def to_record(self, event: TriggerEvent) -> ConsolidatedRecord:
        from axiom.extensions.builtins.data_platform.daq import ConsolidatedRecord

        return ConsolidatedRecord(
            schema_id=self.schema_id,
            ts=event.ts,
            values={"kind": event.kind, "score": event.score, "detail": dict(event.detail)},
            tags={
                "stream": event.stream,
                "trigger": event.trigger,
                "incident_key": event.incident_key,
                "severity": event.severity,
            },
            quality="good",
            sensitivity=event.sensitivity,
        )

    def from_record(self, rec: JournaledRecord) -> dict[str, Any] | None:
        """The event's row exactly as it was written, or ``None`` for a record that is not one."""
        r = rec.record
        if r.schema_id != self.schema_id:
            return None
        values, tags = dict(r.values), dict(r.tags)
        try:
            event = TriggerEvent(
                stream=tags["stream"],
                trigger=tags["trigger"],
                ts=r.ts,
                kind=values["kind"],
                incident_key=tags["incident_key"],
                severity=tags.get("severity") or DEFAULT_SEVERITY,
                score=values.get("score"),
                detail=values.get("detail") or {},
                sensitivity=r.sensitivity,
            )
        except (KeyError, TypeError, ValueError):
            return None
        return event.as_dict()

    # ---- writing --------------------------------------------------------------------

    def append(
        self, event: TriggerEvent, state_dir: Path, *, segment_records: int = SEGMENT_RECORDS
    ) -> None:
        """Journal ``event`` in its instrument's journal, as the one writer of that journal."""
        _writer(self.journal_dir(state_dir, event.stream)).append(
            event, self, segment_records=segment_records
        )

    # ---- reading --------------------------------------------------------------------

    def journal_rows(self, root: Path) -> Iterator[dict[str, Any]]:
        from axiom.extensions.builtins.data_platform.daq import JournaledRecord

        for path in segment_paths(root):
            for line in lines(path):
                try:
                    row = self.from_record(JournaledRecord.from_dict(json.loads(line)))
                except (KeyError, TypeError, ValueError):
                    continue  # a line cut short by a power loss is not the record
                if row is not None:
                    yield row

    def streams(self, state_dir: Path, stream: str | None = None) -> list[str]:
        if stream is not None:
            return [checked_name(stream)]
        try:
            return sorted(p.name for p in self.root(state_dir).iterdir() if p.is_dir())
        except FileNotFoundError:
            return []

    def read(
        self,
        state_dir: Path,
        *,
        stream: str | None = None,
        since: str | datetime | None = None,
        also: Iterable[Iterable[dict[str, Any]]] = (),
    ) -> list[dict[str, Any]]:
        """Every event, oldest first, optionally one instrument's, optionally at or after ``since``.

        By time across instruments; within one, in the order it was written. ``also`` adds
        rows from elsewhere (video's file from before its journal), merged by time.
        """
        after = parse_since(since) if isinstance(since, str) else since
        if after is not None and after.tzinfo is None:
            after = after.astimezone()
        inputs: list[Iterable[dict[str, Any]]] = list(also)
        inputs += [
            self.journal_rows(self.root(state_dir) / s)  # a name asked for is checked in streams()
            for s in self.streams(state_dir, stream)
        ]
        rows: list[dict[str, Any]] = []
        for row in heapq.merge(*inputs, key=when):
            if after is not None:
                try:
                    if datetime.fromisoformat(str(row.get("ts"))) < after:
                        continue
                except (TypeError, ValueError):
                    continue
            rows.append(row)
        return rows


class _Writer:
    """One instrument's event journal, as this process writes it. Kept open between appends,
    and re-read whenever the journal on disk is not what this process last left there."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()
        self._journal: DAQJournal | None = None
        self._consolidators: dict[str, DAQConsolidator] = {}
        self._seen: tuple[tuple[str, int], ...] | None = None

    def append(self, event: TriggerEvent, ledger: EventLedger, *, segment_records: int) -> None:
        from axiom.extensions.builtins.data_platform.daq import DAQConsolidator, DAQJournal

        record = ledger.to_record(event)
        feed = ledger.feed_of(event.trigger)
        with self._lock, exclusive(self.root / LOCK_FILENAME):
            repair_torn_tail(self.root)
            journal = self._journal
            if (
                journal is None
                or journal.segment_records != segment_records
                or fingerprint(self.root) != self._seen
            ):
                journal = self._journal = DAQJournal(self.root, segment_records=segment_records)
                self._consolidators = {}
            cons = self._consolidators.get(feed)
            if cons is None or (cons.model_ref, cons.sensitivity) != (
                event.trigger,
                event.sensitivity,
            ):
                # A new consolidator continues the feed's seq and chain from the journal's tail.
                cons = self._consolidators[feed] = DAQConsolidator(
                    producer_id=ledger.producer_id(event.stream),
                    feed=feed,
                    journal=journal,
                    source_class=ledger.source_class,
                    model_ref=event.trigger,
                    sensitivity=event.sensitivity,
                )
            try:
                cons.consume(record)
            except BaseException:
                self._journal = None  # whatever reached the disk, the next append reads it again
                raise
            self._seen = fingerprint(self.root)


_writers: dict[str, _Writer] = {}
_writers_lock = threading.Lock()


def _writer(root: Path) -> _Writer:
    key = os.path.abspath(root)
    with _writers_lock:
        found = _writers.get(key)
        if found is None:
            found = _writers[key] = _Writer(Path(key))
        return found


__all__ = [
    "EARLIEST",
    "EventLedger",
    "LOCK_FILENAME",
    "SEGMENTS",
    "SEGMENT_GLOB",
    "SEGMENT_RECORDS",
    "exclusive",
    "fingerprint",
    "lines",
    "parse_since",
    "repair_torn_tail",
    "segment_paths",
    "when",
]
