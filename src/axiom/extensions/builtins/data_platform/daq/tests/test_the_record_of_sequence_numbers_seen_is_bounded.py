# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The record of sequence numbers seen is bounded, so a process that runs for months stays small.

What is guaranteed. Counting is exact for gaps inside the cap, in any arrival
order (the order-independence property in
``test_history_is_correct_whatever_order_things_arrive_in`` runs with the cap not
exceeded). Beyond the cap the oldest gap is closed: it stays counted as missing for
ever, and a packet that arrives later inside a closed gap is counted as a packet
but does not lower ``missing``; it is too late to count. So once the cap has been
exceeded, ``missing`` is exact for packets arriving in order, and for late arrivals
only inside the cap. Replay equals live either way, because both apply the same
events in the same order.
"""

from __future__ import annotations

import json

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import Coordinator, replay

from ._timeline_fixtures import FakeClock, decl

D = decl({"s": 10.0})


def _coord(**kw):
    return Coordinator(D, clock=FakeClock(), wall=lambda: 0.0, **kw)


def _counts(c, t):
    s = c.frame(t).streams["s"]
    return s.packets, s.missing


def test_memory_stays_bounded_over_a_hundred_thousand_packets_with_a_gap_every_third_one():
    c = _coord(max_runs=1024)
    sent = 0
    for i in range(1, 100_001):
        if i % 3:
            c.packet("s", i, mono=float(i))
            sent += 1
    assert max(len(t.runs) for t in c._book._trackers().values()) <= 1024
    assert len(c.snapshot().packets["s"]) <= c.history
    # in order, the totals are still exact even far beyond the cap
    assert _counts(c, 100_000.0) == (sent, 33_333)


def test_counts_are_exact_for_gaps_inside_the_cap_with_history_trimmed():
    c = _coord(max_runs=1024, history=8)
    sent = 0
    for i in range(1, 2701):
        if i % 3:
            c.packet("s", i, mono=float(i))
            sent += 1
    # 899 gaps: the last number seen is 2698, so the gap at 2700 is not yet a gap
    assert _counts(c, 2700.0) == (sent, 899)


def test_a_late_packet_inside_a_closed_gap_counts_as_a_packet_and_lowers_nothing():
    def run(max_runs):
        c = _coord(max_runs=max_runs, history=2)
        for i, seq in enumerate((1, 3, 5, 7, 9), start=1):
            c.packet("s", seq, mono=float(i))
        c.packet("s", 2, mono=6.0)  # fills a gap
        return _counts(c, 6.0)

    assert run(max_runs=1024) == (6, 3)  # inside the cap the late number fills its gap
    assert run(max_runs=2) == (6, 4)  # beyond it, too late to count


def test_replay_equals_live_when_the_cap_is_exceeded():
    c = _coord(max_runs=3, history=4, record=True)
    live = []
    for i in range(1, 400):
        if i % 3:
            c.packet("s", i, mono=float(i))
        if i % 25 == 0:
            live.append(c.frame(float(i)))
    events = json.loads(json.dumps(list(c.events())))
    assert replay(D, events, history=4, max_runs=3) == live


@pytest.mark.parametrize("bad", [0, -1, 1.5, True, "8"])
def test_a_bad_cap_is_refused(bad):
    with pytest.raises(ValueError, match="max_runs"):
        _coord(max_runs=bad)
