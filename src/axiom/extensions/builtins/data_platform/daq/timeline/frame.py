# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The frame builder: a pure function of what was observed and what was declared.

Which samples a consumer may act on: for a declared channel, those whose quality
is in the channel's ``usable_qualities`` (default ``good`` only; ``bad`` can never
be listed). An undeclared
channel keeps the older rule: only quality ``bad`` is unusable.

``build_frame(decl, state, t_mono)`` reads nothing but its arguments: no wall
clock, no lock, no I/O. Two builds of the same inputs are equal, and replaying
the recorded events (``coordinator.replay``) rebuilds the live frames.

Standard library only (see the package docstring).
"""

from __future__ import annotations

import bisect
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Protocol

from .declaration import ChannelDecl, TimelineDecl
from .model import Derived, Reading, ReadingTime


def format_duration(seconds: float) -> str:
    """A duration for a sentence: three significant figures, milliseconds below a second.

    The one helper every sentence uses, so an age and its limit are always
    printed with enough figures to be compared ("17.3 ms old, limit 15 ms").
    """
    if seconds == 0:
        return "0 s"
    value, unit = (seconds * 1000.0, "ms") if abs(seconds) < 1.0 else (float(seconds), "s")
    decimals = max(0, 2 - math.floor(math.log10(abs(value))))
    text = f"{round(value, decimals):.{decimals}f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return f"{text} {unit}"


DEFAULT_MAX_RUNS = 1024


@dataclass(frozen=True)
class PacketMark:
    """A stream's counters, across every epoch, as they stood when one packet arrived.

    ``last_seq`` is the highest sequence number seen so far in the current
    epoch, ``packets`` the packets seen and ``missing`` the sequence numbers
    inside each epoch's seen range that were never seen. Missing is a function
    of the set of sequence numbers seen, so it does not depend on arrival order
    while the record of runs is under its cap: a repeated number hides no gap
    and a late number fills only its own. ``epoch`` is the source's current run
    (None when the source names none) and ``epochs`` how many it has had.
    """

    mono: float
    last_seq: int
    packets: int
    missing: int
    epoch: str | None = None
    epochs: int = 1


def add_seen(seen: list[tuple[int, int]], seq: int) -> bool:
    """Add ``seq`` to a sorted list of disjoint (lo, hi) runs; False if already there."""
    if isinstance(seq, bool) or not isinstance(seq, int):
        raise ValueError(f"a packet sequence number is an integer, got {seq!r}")
    i = bisect.bisect_right(seen, seq, key=lambda run: run[0])
    if i > 0 and seen[i - 1][1] >= seq:
        return False
    joins_left = i > 0 and seen[i - 1][1] == seq - 1
    joins_right = i < len(seen) and seen[i][0] == seq + 1
    if joins_left and joins_right:
        seen[i - 1 : i + 1] = [(seen[i - 1][0], seen[i][1])]
    elif joins_left:
        seen[i - 1] = (seen[i - 1][0], seq)
    elif joins_right:
        seen[i] = (seq, seen[i][1])
    else:
        seen.insert(i, (seq, seq))
    return True


class _Runs:
    """The sequence numbers seen in one epoch, as a capped list of runs.

    ``missing`` is ``closed`` plus the gaps still open between runs. When the
    list exceeds ``cap`` the two lowest runs are merged: the gap between them
    is closed, counted as missing for ever, and a packet that later lands
    inside it is a packet but lowers nothing (beyond the cap, too late).
    """

    __slots__ = ("runs", "covered", "closed", "count")

    def __init__(self) -> None:
        self.runs: list[tuple[int, int]] = []
        self.covered = 0
        self.closed = 0
        self.count = 0

    def copy(self) -> _Runs:
        c = _Runs()
        c.runs, c.covered, c.closed, c.count = (
            list(self.runs),
            self.covered,
            self.closed,
            self.count,
        )
        return c

    def add(self, seq: int, cap: int) -> None:
        self.count += 1
        if add_seen(self.runs, seq):
            self.covered += 1
        while len(self.runs) > cap:
            (lo, hi), (lo2, hi2) = self.runs[0], self.runs[1]
            gap = lo2 - hi - 1
            self.runs[0:2] = [(lo, hi2)]
            self.covered += gap
            self.closed += gap

    @property
    def missing(self) -> int:
        return self.closed + (self.runs[-1][1] - self.runs[0][0] + 1) - self.covered

    @property
    def last(self) -> int:
        return self.runs[-1][1]


class PacketTracker:
    """Folds packets, in receive-time order, into the counters a mark carries.

    Epochs are ordered by their first packet. The two most recent epochs keep a
    sequence space of their own; an older one is folded into the cumulative
    totals, and a packet of a folded epoch is counted as a packet and ignored
    for ``missing``.
    """

    def __init__(self, max_runs: int = DEFAULT_MAX_RUNS) -> None:
        self.max_runs = max_runs
        self.order: list[str | None] = []
        self.live: dict[str | None, _Runs] = {}
        self.current: str | None = None
        self.folded_packets = 0
        self.folded_missing = 0
        self._last_seq = 0

    @property
    def runs(self) -> list[tuple[int, int]]:
        """Every live run, for a test of memory."""
        return [r for st in self.live.values() for r in st.runs]

    def copy(self) -> PacketTracker:
        c = PacketTracker(self.max_runs)
        c.order, c.current = list(self.order), self.current
        c.live = {k: v.copy() for k, v in self.live.items()}
        c.folded_packets, c.folded_missing, c._last_seq = (
            self.folded_packets,
            self.folded_missing,
            self._last_seq,
        )
        return c

    def add(self, mono: float, seq: int, epoch: str | None = None) -> PacketMark:
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise ValueError(f"a packet sequence number is an integer, got {seq!r}")
        if epoch not in self.order:
            self.order.append(epoch)
            self.live[epoch] = _Runs()
            self.current = epoch
            if len(self.live) > 2:
                oldest = next(e for e in self.order if e in self.live)
                folded = self.live.pop(oldest)
                self.folded_packets += folded.count
                self.folded_missing += folded.missing if folded.runs else 0
        if epoch in self.live:
            self.live[epoch].add(seq, self.max_runs)
        else:
            self.folded_packets += 1
        cur = self.live[self.current]
        if cur.runs:
            self._last_seq = cur.last
        return PacketMark(
            mono,
            self._last_seq,
            self.folded_packets + sum(r.count for r in self.live.values()),
            self.folded_missing + sum(r.missing for r in self.live.values() if r.runs),
            self.current,
            len(self.order),
        )


def build_marks(
    items: Iterable[tuple],
    base: PacketTracker | None = None,
    max_runs: int = DEFAULT_MAX_RUNS,
) -> tuple[PacketMark, ...]:
    """The marks for packets ``(mono, seq)`` or ``(mono, seq, epoch)`` in receive-time order.

    ``base`` summarizes older packets that were dropped, so counters stay
    cumulative whatever the history bound.
    """
    tracker = base.copy() if base is not None else PacketTracker(max_runs)
    norm = [(i[0], i[1], i[2] if len(i) > 2 else None) for i in items]
    norm.sort(key=lambda i: (i[0], i[1], i[2] or ""))
    return tuple(tracker.add(mono, seq, epoch) for mono, seq, epoch in norm)


@dataclass(frozen=True)
class State:
    """An immutable snapshot of what has been observed.

    Per ``stream.channel`` the recent readings, oldest first, and per stream
    the marks of its recent packets, oldest first. A frame for step ``t``
    uses the latest of each at or before ``t``. ``readings_dropped`` names the
    channel keys and ``packets_dropped`` the streams whose older history was
    discarded, so a step older than what was kept can say so instead of
    looking like "never reported".
    """

    readings: Mapping[str, tuple[Reading, ...]] = field(default_factory=dict)
    packets: Mapping[str, tuple[PacketMark, ...]] = field(default_factory=dict)
    readings_dropped: frozenset[str] = frozenset()
    packets_dropped: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Sample:
    value: float | int | str
    unit: str | None
    quality: str
    age_s: float
    time: ReadingTime
    derived: Derived | None
    usable: bool
    why: str | None


@dataclass(frozen=True)
class StreamState:
    """``packets``, ``missing`` and ``epochs`` are None when unknown: the stream's
    retained marks do not reach back to the step. Unknown is never carried as zero.
    ``epoch`` is the source's current run, ``epochs`` how many runs it has had."""

    alive: bool
    age_s: float | None
    packets: int | None
    missing: int | None
    epoch: str | None = None
    epochs: int | None = 0


@dataclass(frozen=True)
class Frame:
    t_mono: float
    samples: Mapping[str, Sample]
    streams: Mapping[str, StreamState]
    faults: tuple[str, ...]
    stale_for: Mapping[str, tuple[str, ...]]
    unknown: Mapping[str, str] = field(default_factory=dict)


def _latest_reading(readings: tuple[Reading, ...], t_mono: float) -> Reading | None:
    best: Reading | None = None
    for r in readings:
        if r.time.received_mono <= t_mono and (
            best is None or r.time.received_mono >= best.time.received_mono
        ):
            best = r
    return best


def _latest_mark(marks: tuple[PacketMark, ...], t_mono: float) -> PacketMark | None:
    best: PacketMark | None = None
    for m in marks:
        if m.mono <= t_mono and (best is None or m.mono >= best.mono):
            best = m
    return best


def _too_short(oldest: float, t_mono: float) -> str:
    return (
        "history does not reach back to this step: "
        f"the oldest kept is {format_duration(oldest - t_mono)} later; raise `history`"
    )


def _stream_state(name, deadband, state, t_mono):
    """Returns (StreamState, fault sentence or None, reason fragment or None)."""
    marks = state.packets.get(name, ())
    mark = _latest_mark(marks, t_mono)
    if mark is None and marks and name in state.packets_dropped:
        oldest = min(m.mono for m in marks)
        if t_mono < oldest:
            why = _too_short(oldest, t_mono)
            return StreamState(False, None, None, None, None, None), f"stream {name}: {why}", why
    if mark is None:
        limit = "" if deadband is None else f", deadband {format_duration(deadband)}"
        why = f"never sent a packet{limit}"
        return StreamState(False, None, 0, 0), f"stream {name}: {why}", why
    age = t_mono - mark.mono
    alive = deadband is None or age <= deadband
    why = (
        None
        if alive
        else f"no packet for {format_duration(age)}, deadband {format_duration(deadband)}"
    )
    fault = None if alive else f"stream {name}: {why}"
    return (
        StreamState(alive, age, mark.packets, mark.missing, mark.epoch, mark.epochs),
        fault,
        why,
    )


class FrameBuilder(Protocol):
    """Anything that turns a declaration, a state and a step time into a frame.

    ``build_frame`` is the reference. Another implementation (a compiled one,
    say) is plugged in with ``Coordinator(..., build=)`` and proves itself with
    ``check_frame_builder``.
    """

    def __call__(self, decl: TimelineDecl, state: State, t_mono: float) -> Frame: ...


def build_frame(decl: TimelineDecl, state: State, t_mono: float) -> Frame:
    """The frame for step time ``t_mono`` (ADR-266 decision 5)."""
    deadbands = {s.name: s.deadband_s for s in decl.streams}
    names = sorted(
        set(deadbands) | set(state.packets) | {k.partition(".")[0] for k in state.readings}
    )
    streams: dict[str, StreamState] = {}
    faults: list[str] = []
    stream_why: dict[str, str | None] = {}
    for name in names:
        declared = name in deadbands
        deadband = deadbands.get(name)
        ss, fault, why = _stream_state(name, deadband, state, t_mono)
        streams[name] = ss
        stream_why[name] = why
        # an undeclared stream has no deadband: heard from is alive, never heard is simply unknown
        if fault and (declared or ss.packets is None):
            faults.append(fault)  # a short history is a fault whether or not the stream is declared

    channel_decls: dict[str, ChannelDecl] = {c.key: c for c in decl.channels}
    samples: dict[str, Sample] = {}
    reasons: dict[str, str] = {}  # declared channel key -> why it is unusable
    unknown: dict[str, str] = {}  # any channel key -> history does not reach this step
    for key in sorted(state.readings):
        r = _latest_reading(state.readings[key], t_mono)
        if r is None:
            if key in state.readings_dropped:
                oldest = min(x.time.received_mono for x in state.readings[key])
                if t_mono < oldest:
                    unknown[key] = f"channel {key}: {_too_short(oldest, t_mono)}"
                    if key in channel_decls:
                        reasons[key] = unknown[key]
            continue
        age = t_mono - r.time.received_mono + (r.derived.delay_s if r.derived else 0.0)
        cd = channel_decls.get(key)
        why: str | None = None
        if cd is None and r.quality == "bad":
            why = f"channel {key}: quality is bad"
        elif cd is not None and r.quality not in cd.usable_qualities:
            why = (
                f"channel {key}: quality is {r.quality}, "
                f"this channel accepts {', '.join(cd.usable_qualities)}"
            )
        elif cd is not None and cd.held:
            if not streams[r.stream].alive:
                why = f"channel {key}: held value, but stream {r.stream} is not alive ({stream_why[r.stream]})"
        elif cd is not None and cd.max_age_s is not None and age > cd.max_age_s:
            why = (
                f"channel {key}: {format_duration(age)} old, limit {format_duration(cd.max_age_s)}"
            )
        samples[key] = Sample(
            value=r.value,
            unit=r.unit,
            quality=r.quality,
            age_s=age,
            time=r.time,
            derived=r.derived,
            usable=why is None,
            why=why,
        )
        if why is not None and cd is not None:
            reasons[key] = why

    for c in decl.channels:  # sorted by key
        if c.key not in samples and c.key not in reasons:
            reasons[c.key] = f"channel {c.key}: never reported"
    faults.extend({**unknown, **reasons}[k] for k in sorted({**unknown, **reasons}))

    stale: dict[str, list[str]] = {}
    for c in decl.channels:
        if c.key in reasons:
            for consumer in c.needed_by:
                stale.setdefault(consumer, []).append(reasons[c.key])
    return Frame(
        t_mono=t_mono,
        samples=samples,
        streams=streams,
        faults=tuple(faults),
        stale_for={k: tuple(stale[k]) for k in sorted(stale)},
        unknown={k: unknown[k] for k in sorted(unknown)},
    )
