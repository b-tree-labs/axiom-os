# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The coordinator: thread-safe state, an event record, and replay.

The coordinator holds what was observed and nothing else. Every judgement
(alive, stale, usable, faults) is made by ``build_frame``, outside the lock.

It stamps a packet from its own monotonic clock. A reading is a complete
value: ``observe`` takes it exactly as the caller stamped it (so a reading
that came off the in-memory lane or out of a journal keeps its own receive
time), and ``receive`` is the convenience that stamps both receive times from
the coordinator's injected clocks and builds the reading. Keeping the reading
complete (its ``received_mono`` is never None) is what makes replay exact.

History is bounded (``history`` readings and packets per channel and stream, kept
ordered by receive time). The state records which channels and streams have dropped history, so
a frame for a step older than the retained window says "history does not reach
back" instead of reporting the channel absent or the stream silent. Counters (packets seen, sequence numbers never seen) are cumulative
and are not affected by the bound.

Standard library only (see the package docstring).
"""

from __future__ import annotations

import bisect
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from .declaration import TimelineDecl
from .frame import (
    DEFAULT_MAX_RUNS,
    Frame,
    FrameBuilder,
    PacketMark,
    PacketTracker,
    State,
    build_frame,
    build_marks,
)
from .model import ClockRef, Derived, Reading, ReadingTime
from .wire import reading_from_wire, reading_to_wire

DEFAULT_HISTORY = 64


def _check_positive(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a whole number of at least 1, got {value!r}")
    return value


def _check_history(history: int) -> int:
    return _check_positive("history", history)


def _check_epoch(epoch: str | None) -> str | None:
    if epoch is not None and (not isinstance(epoch, str) or not epoch):
        raise ValueError(
            f"epoch must be None or a non-empty string naming the source's run, got {epoch!r}"
        )
    return epoch


class _Book:
    """Mutable observations. Not thread-safe by itself: the Coordinator locks it.

    Readings per channel and packets per stream are kept ordered by receive
    time (equal times: readings keep arrival order, packets order by sequence
    number). When history is full the oldest by receive time is dropped, which
    may be the item just offered; a dropped packet is folded into the stream's
    cumulative counters.
    """

    def __init__(self, history: int, max_runs: int = DEFAULT_MAX_RUNS) -> None:
        self.history = history
        self.max_runs = max_runs
        self._readings: dict[str, list[Reading]] = {}
        self._packets: dict[str, list[tuple[float, int, str]]] = {}
        self._base: dict[str, PacketTracker] = {}
        self._marks: dict[str, tuple[PacketMark, ...] | None] = {}
        self._readings_dropped: set[str] = set()
        self._packets_dropped: set[str] = set()

    def _trackers(self) -> dict[str, PacketTracker]:
        """The summaries of dropped packets, one per stream (for a test of memory)."""
        return self._base

    def packet(self, stream: str, seq: int, mono: float, epoch: str | None = None) -> None:
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise ValueError(f"a packet sequence number is an integer, got {seq!r}")
        _check_epoch(epoch)
        kept = self._packets.setdefault(stream, [])
        bisect.insort(kept, (mono, seq, epoch or ""))
        if len(kept) > self.history:
            m, sq, ep = kept.pop(0)
            self._base.setdefault(stream, PacketTracker(self.max_runs)).add(m, sq, ep or None)
            self._packets_dropped.add(stream)
        self._marks[stream] = None

    def reading(self, reading: Reading) -> None:
        held = self._readings.setdefault(reading.key, [])
        at = bisect.bisect_right(
            held, reading.time.received_mono, key=lambda r: r.time.received_mono
        )
        held.insert(at, reading)
        if len(held) > self.history:
            held.pop(0)
            self._readings_dropped.add(reading.key)

    def _marks_for(self, stream: str) -> tuple[PacketMark, ...]:
        marks = self._marks.get(stream)
        if marks is None:
            marks = build_marks(
                [(m, sq, ep or None) for m, sq, ep in self._packets[stream]],
                self._base.get(stream),
                self.max_runs,
            )
            self._marks[stream] = marks
        return marks

    def snapshot(self) -> State:
        return State(
            readings={k: tuple(v) for k, v in self._readings.items()},
            packets={k: self._marks_for(k) for k in self._packets},
            readings_dropped=frozenset(self._readings_dropped),
            packets_dropped=frozenset(self._packets_dropped),
        )


class Coordinator:
    """Builds the frame for a step time from what the sources have reported."""

    def __init__(
        self,
        decl: TimelineDecl,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        *,
        record: bool = False,
        history: int = DEFAULT_HISTORY,
        max_runs: int = DEFAULT_MAX_RUNS,
        build: FrameBuilder = build_frame,
    ) -> None:
        self.decl = decl
        self._build = build
        self.history = _check_history(history)
        self.max_runs = _check_positive("max_runs", max_runs)
        self._clock = clock
        self._wall = wall
        self._record = record
        self._book = _Book(self.history, self.max_runs)
        self._events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def packet(
        self, stream: str, seq: int, mono: float | None = None, epoch: str | None = None
    ) -> None:
        """A packet of ``stream`` arrived, now unless ``mono`` says when it was received.

        Gaps in ``seq`` are counted, never filled. Packets may be offered in
        any order; they are filed by their receive time. ``epoch`` names the
        source's run: a packet with a new epoch starts a fresh sequence space,
        so a source that restarts its numbers is not a storm of repeats.
        """
        _check_epoch(epoch)
        with self._lock:
            mono = self._clock() if mono is None else mono
            self._book.packet(stream, seq, mono, epoch)
            if self._record:
                self._events.append(
                    {"event": "packet", "stream": stream, "seq": seq, "mono": mono, "epoch": epoch}
                )

    def observe(self, reading: Reading) -> None:
        """Take a reading exactly as stamped by the caller."""
        with self._lock:
            self._book.reading(reading)
            if self._record:
                self._events.append({"event": "reading", "reading": reading_to_wire(reading)})

    def receive(
        self,
        stream: str,
        channel: str,
        value: float | int | str,
        *,
        unit: str | None = None,
        seq: int | None = None,
        quality: str = "good",
        derived: Derived | None = None,
        source_time: float | None = None,
        source_clock: ClockRef | None = None,
        offset_s: float | None = None,
        offset_uncertainty_s: float | None = None,
    ) -> Reading:
        """Stamp a reading as received now, observe it, and return it."""
        with self._lock:
            reading = Reading(
                stream=stream,
                channel=channel,
                value=value,
                unit=unit,
                seq=seq,
                time=ReadingTime(
                    source_time=source_time,
                    source_clock=source_clock,
                    received_time=self._wall(),
                    received_mono=self._clock(),
                    offset_s=offset_s,
                    offset_uncertainty_s=offset_uncertainty_s,
                ),
                quality=quality,
                derived=derived,
            )
            self._book.reading(reading)
            if self._record:
                self._events.append({"event": "reading", "reading": reading_to_wire(reading)})
        return reading

    def snapshot(self) -> State:
        with self._lock:
            return self._book.snapshot()

    def frame(self, t_mono: float | None = None) -> Frame:
        """The frame for ``t_mono`` (now, on the monotonic clock, when None)."""
        with self._lock:
            step = self._clock() if t_mono is None else t_mono
            state = self._book.snapshot()
            if self._record:
                self._events.append({"event": "frame", "t_mono": step})
        return self._build(self.decl, state, step)

    def events(self) -> tuple[dict[str, Any], ...]:
        """Every event given so far, as plain data (empty unless ``record=True``)."""
        with self._lock:
            return tuple(dict(e) for e in self._events)


def replay(
    decl: TimelineDecl,
    events: Iterable[Mapping[str, Any]],
    *,
    history: int = DEFAULT_HISTORY,
    max_runs: int = DEFAULT_MAX_RUNS,
    build: FrameBuilder = build_frame,
) -> list[Frame]:
    """Rebuild the frames a recorded run gave, one per ``frame`` event, in order."""
    book = _Book(_check_history(history), _check_positive("max_runs", max_runs))
    frames: list[Frame] = []
    for e in events:
        kind = e.get("event")
        if kind == "packet":
            book.packet(e["stream"], e["seq"], e["mono"], e.get("epoch"))
        elif kind == "reading":
            book.reading(reading_from_wire(e["reading"]))
        elif kind == "frame":
            frames.append(build(decl, book.snapshot(), e["t_mono"]))
        else:
            raise ValueError(f"unknown event {kind!r}: expected packet, reading or frame")
    return frames
