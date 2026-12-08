# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Shared builders for the timeline tests. Not a test module."""

from __future__ import annotations

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ChannelDecl,
    ClockRef,
    Reading,
    ReadingTime,
    StreamDecl,
    TimelineDecl,
)

SITE = ClockRef("site-clock", "hardware")
WALL0 = 1_700_000_000.0


def rt(mono, *, wall=None, source_time=None, source_clock=None, offset=None, unc=None):
    return ReadingTime(
        source_time=source_time,
        source_clock=source_clock,
        received_time=WALL0 + mono if wall is None else wall,
        received_mono=mono,
        offset_s=offset,
        offset_uncertainty_s=unc,
    )


def rd(stream, channel, value, mono, *, unit=None, quality="good", seq=None, derived=None, **kw):
    return Reading(
        stream=stream,
        channel=channel,
        value=value,
        unit=unit,
        seq=seq,
        time=rt(mono, **kw),
        quality=quality,
        derived=derived,
    )


def decl(streams=None, channels=None):
    return TimelineDecl(
        site_clock=SITE,
        streams=tuple(StreamDecl(n, d) for n, d in (streams or {"fast": 1.0}).items()),
        channels=tuple(channels or ()),
    )


def chan(key, max_age_s=None, held=False, needed_by=(), **kw):
    return ChannelDecl(key, max_age_s, held, tuple(needed_by), **kw)


def st(readings=(), packets=None, dropped_readings=(), dropped_packets=()):
    """A State from readings (in arrival order) and {stream: [(mono, seq), ...]}."""
    from axiom.extensions.builtins.data_platform.daq.timeline import State, build_marks

    by_key: dict[str, list] = {}
    for r in readings:
        by_key.setdefault(r.key, []).append(r)
    marks = {stream: build_marks(pkts) for stream, pkts in (packets or {}).items()}
    return State(
        readings={k: tuple(v) for k, v in by_key.items()},
        packets=marks,
        readings_dropped=frozenset(dropped_readings),
        packets_dropped=frozenset(dropped_packets),
    )


class FakeClock:
    """An injected monotonic clock: nothing sleeps, nothing reads the wall."""

    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t

    def advance(self, dt):
        self.t += dt
        return self.t
