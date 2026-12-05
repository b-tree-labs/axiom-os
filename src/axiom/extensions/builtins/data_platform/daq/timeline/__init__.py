# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""One timeline for readings from several sources (ADR-266).

Sources are never designed to agree: one samples at a fixed rate, another
reports only on change, each stamps time differently. A consumer that needs one
state at each step gets it from a frame built here, and every value in the
frame says how old it is and whether it may be used.

What a reading's time means (``ReadingTime``)
    The source's own time with the clock it came from and that clock's kind
    (``hardware``, ``network``, ``host``, ``inferred``), or neither when the
    source sent none; the time the receiving machine took the reading, on its
    wall clock (for the record and alignment) and on its monotonic clock (the
    only thing an age is computed from); and that machine's estimated offset
    from the site clock with its uncertainty. An offset never estimated is
    ``None``, never zero.

What a frame is (``Frame``, from ``build_frame``)
    For a step time ``t_mono`` it holds each channel's latest value received
    at or before ``t_mono`` with its age, each stream's state, the faults in
    sentences, and for each consumer the reasons the frame is stale for it.

The rules
    - A reading received after the step is not in that frame.
    - Age is the step minus the monotonic receive time, plus the filter delay
      for a derived channel. Wall time is never used, so a clock step cannot
      make stale data look fresh.
    - Nothing is interpolated, padded or invented. A declared channel nothing
      has reported is a fault that says "never reported". Gaps in a stream's
      sequence numbers are counted and never filled.
    - A stream is alive while a packet arrived within its deadband. A channel
      declared ``held`` (it reports only on change) is usable while its stream
      is alive; any other channel must be refreshed within ``max_age_s``.
      A declared channel accepts only the qualities in its ``usable_qualities``
      (default ``good`` only; ``bad`` can never be listed); an undeclared channel's only unusable quality is
      ``bad``.
    - A step older than the history kept says "history does not reach back to
      this step" for the channel or stream; it never looks like "never reported". It is a fault for every channel and stream
      it applies to, and the frame's ``unknown`` mapping names each channel (no
      value is invented for it). A stream's counters at such a step are None, never 0.
    - The record of sequence numbers seen is capped (``max_runs``, default 1024):
      beyond it the oldest gap is closed, stays counted as missing, and a later
      arrival inside it counts as a packet but lowers nothing.
    - A source that restarts its numbers names its run with an ``epoch``; a new
      epoch starts a fresh sequence space, totals stay cumulative, and the stream
      says which epoch it is in and how many it has had. The two most recent
      epochs keep their own sequence space; a packet of an older one counts as a
      packet and is ignored for ``missing``.
    - History is ordered by receive time whatever order items arrive in, and the
      oldest by receive time is dropped when it is full.
    - A derived channel (computed by a declared filter from a measured one)
      says so, names the filter and its source, and is never a measurement.
    - ``build_frame`` is pure and its output is ordered by name, so two builds
      of the same inputs are equal, serialize identically, and replaying the
      recorded events (``replay``) gives the frames the live run gave.

Plugging in a different implementation
    ADR-266 versions the wire forms so a compiled implementation can replace the
    reference where the rate demands it. There are two ways to plug one in, and
    both prove themselves with the same rules as the reference.

    1. Supply a builder: any callable ``(decl, state, t_mono) -> Frame``
       (``FrameBuilder``), passed as ``Coordinator(..., build=)`` and
       ``replay(..., build=)``. ``check_frame_builder(build)`` runs the rules that
       define a correct builder (``rule_names()``; ``check_rule`` runs one and
       ``conformance_params()`` parametrises pytest) and raises
       ``ConformanceError`` with a sentence naming the rule that failed.
    2. Supply frames: an implementation that is not Python runs on recorded events
       (``daq.event/1``, with the declaration as ``daq.decl/1``) and hands back its
       frames as ``daq.frame/1``. ``check_frames_wire(decl, events, frames)`` replays
       the events with the reference and says which frame and field differ.

    What is not replaceable by configuration: there is one builder per coordinator,
    chosen in code by whoever assembles the loop, because the record, the consumer
    and the display must all read the same frames (ADR-266 rejected "let each
    consumer align for itself"). No setting swaps it. A second implementation can
    always be run beside the first on the same events and compared.

Parts: ``model`` (clocks, times, readings), ``declaration`` (what a site
writes as configuration), ``frame`` (the pure builder), ``coordinator``
(thread-safe state, event record, replay), ``wire`` (``daq.reading/1``,
``daq.frame/1``, ``daq.event/1``, ``daq.decl/1``), ``conformance`` (the rules a builder
must follow).

This package imports only the standard library, so a slim package for a
machine with no dependencies can carry it (ADR-270). A test enforces it.

Not built yet
    - The offset exchange between machines that can both talk (ADR-266 decision 3).
      ``offsets`` measures an offset from arrivals alone, for a one-way path.
    - Wiring ``lag`` (decision 6) into the coordinator. It measures a declared pair
      when called; the coordinator does not call it yet.
    - Moving the realtime lane into the core (decision 4).
    - Offline alignment and the per-channel conform policy (decision 7).
    - The time fields on the journaled envelope. Nothing here changes the
      envelope, the journal or any hash input; carrying a reading's time on
      the journaled envelope is later work.
"""

from .conformance import (
    ConformanceError,
    check_frame_builder,
    check_frames_wire,
    check_rule,
    conformance_params,
    rule_names,
)
from .coordinator import Coordinator, replay
from .declaration import ChannelDecl, StreamDecl, TimelineDecl
from .frame import (
    DEFAULT_MAX_RUNS,
    Frame,
    FrameBuilder,
    PacketMark,
    PacketTracker,
    Sample,
    State,
    StreamState,
    add_seen,
    build_frame,
    build_marks,
    format_duration,
)
from .lag import Lag, LagTracker
from .model import CLOCK_KINDS, QUALITY, ClockRef, Derived, Reading, ReadingTime
from .offsets import AlignedTime, OffsetEstimate, OneWayOffset, aligned_time
from .wire import (
    DECL_SCHEMA,
    EVENT_SCHEMA,
    FRAME_SCHEMA,
    READING_SCHEMA,
    decl_from_wire,
    decl_to_wire,
    event_from_wire,
    event_to_wire,
    frame_from_wire,
    frame_to_wire,
    reading_from_wire,
    reading_to_wire,
)

__all__ = [
    "CLOCK_KINDS",
    "DECL_SCHEMA",
    "ConformanceError",
    "FrameBuilder",
    "check_frame_builder",
    "check_frames_wire",
    "check_rule",
    "conformance_params",
    "decl_from_wire",
    "decl_to_wire",
    "rule_names",
    "DEFAULT_MAX_RUNS",
    "EVENT_SCHEMA",
    "PacketTracker",
    "event_from_wire",
    "event_to_wire",
    "FRAME_SCHEMA",
    "QUALITY",
    "READING_SCHEMA",
    "ChannelDecl",
    "ClockRef",
    "Coordinator",
    "Derived",
    "Frame",
    "PacketMark",
    "Reading",
    "ReadingTime",
    "Sample",
    "State",
    "StreamDecl",
    "StreamState",
    "TimelineDecl",
    "add_seen",
    "build_frame",
    "build_marks",
    "format_duration",
    "frame_from_wire",
    "frame_to_wire",
    "reading_from_wire",
    "reading_to_wire",
    "replay",
    "AlignedTime",
    "Lag",
    "LagTracker",
    "OffsetEstimate",
    "OneWayOffset",
    "aligned_time",
]
