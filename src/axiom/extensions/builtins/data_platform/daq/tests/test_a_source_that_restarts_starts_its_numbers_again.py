# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A source that restarts starts its numbers again: an epoch names the run.

The rule chosen. Epochs are ordered by the first packet of each in receive-time
order. The two most recent epochs keep their own sequence space, so a late packet
of the previous epoch counts in its own epoch. An older epoch is folded into the
cumulative totals; a packet of a folded epoch is counted as a packet and ignored
for ``missing``. ``packets`` and ``missing`` are totals across every epoch.
"""

from __future__ import annotations

import json

import pytest

from axiom.extensions.builtins.data_platform.daq.timeline import (
    Coordinator,
    build_frame,
    event_from_wire,
    event_to_wire,
    frame_from_wire,
    frame_to_wire,
    replay,
)

from ._timeline_fixtures import FakeClock, decl, st

D = decl({"s": 100.0})


def _coord(**kw):
    return Coordinator(D, clock=FakeClock(), wall=lambda: 0.0, **kw)


def _feed(c, packets):
    for i, (seq, epoch) in enumerate(packets, start=1):
        c.packet("s", seq, mono=float(i), epoch=epoch)
    return c.frame(float(len(packets))).streams["s"]


def test_a_restart_at_zero_is_not_a_storm_of_repeats():
    s = _feed(_coord(), [(n, "a") for n in range(1, 6)] + [(n, "b") for n in range(0, 4)])
    assert (s.packets, s.missing) == (9, 0)


def test_without_an_epoch_the_same_restart_does_look_like_repeats():
    s = _feed(_coord(), [(n, None) for n in range(1, 6)] + [(n, None) for n in range(0, 4)])
    assert s.packets == 9 and s.epochs == 1


def test_totals_are_cumulative_across_epochs():
    s = _feed(_coord(), [(1, "a"), (2, "a"), (5, "a"), (0, "b"), (1, "b"), (4, "b")])
    assert (s.packets, s.missing) == (6, 4)  # two lost in each run


def test_the_state_says_which_epoch_it_is_in_and_how_many_it_has_seen():
    c = _coord()
    c.packet("s", 1, mono=1.0, epoch="a")
    c.packet("s", 0, mono=5.0, epoch="b")
    assert (lambda s: (s.epoch, s.epochs))(c.frame(0.5).streams["s"]) == (None, 0)
    assert (lambda s: (s.epoch, s.epochs))(c.frame(2.0).streams["s"]) == ("a", 1)
    assert (lambda s: (s.epoch, s.epochs))(c.frame(6.0).streams["s"]) == ("b", 2)


def test_a_late_packet_of_the_previous_epoch_counts_in_its_own_epoch():
    s = _feed(_coord(), [(1, "a"), (2, "a"), (3, "a"), (0, "b"), (1, "b"), (4, "a")])
    assert (s.packets, s.missing, s.epoch) == (6, 0, "b")
    s = _feed(_coord(), [(1, "a"), (2, "a"), (3, "a"), (0, "b"), (1, "b"), (6, "a")])
    assert (s.packets, s.missing) == (6, 2)  # 4 and 5 never seen in epoch a


def test_a_packet_of_an_epoch_older_than_the_previous_is_ignored_for_missing():
    s = _feed(_coord(), [(1, "a"), (2, "a"), (0, "b"), (0, "c"), (9, "a")])
    assert (s.packets, s.missing, s.epochs, s.epoch) == (5, 0, 3, "c")


def test_epoch_none_throughout_behaves_as_before():
    s = _feed(_coord(), [(1, None), (2, None), (6, None)])
    assert (s.packets, s.missing, s.epoch, s.epochs) == (3, 3, None, 1)


def test_an_epoch_is_a_non_empty_string_or_none():
    for bad in ("", 3):
        with pytest.raises(ValueError, match="epoch"):
            _coord().packet("s", 1, epoch=bad)


def test_replay_equals_live_across_a_restart_and_a_json_round_trip():
    c = _coord(record=True, history=3)
    live = []
    n = 0
    for epoch, start in (("a", 1), ("b", 0), ("c", 0)):
        for seq in range(start, start + 20):
            n += 1
            if seq % 4:
                c.packet("s", seq, mono=float(n), epoch=epoch)
            if n % 3 == 0:
                live.append(c.frame(float(n)))
        c.packet("s", 99, mono=float(n) + 0.5, epoch="a")  # a straggler of an older run
    live.append(c.frame(float(n) + 1))
    events = [event_from_wire(json.loads(json.dumps(event_to_wire(e)))) for e in c.events()]
    assert replay(D, events, history=3) == live
    assert live[-1].streams["s"].epochs == 3


def test_a_recorded_packet_event_carries_its_epoch():
    c = _coord(record=True)
    c.packet("s", 1, mono=1.0, epoch="a")
    assert c.events()[0] == {"event": "packet", "stream": "s", "seq": 1, "mono": 1.0, "epoch": "a"}


def test_an_event_round_trips_on_the_wire_and_an_unknown_schema_is_refused():
    e = {"event": "packet", "stream": "s", "seq": 1, "mono": 1.0, "epoch": "a"}
    w = event_to_wire(e)
    assert w["schema"] == "daq.event/1"
    assert event_from_wire(json.loads(json.dumps(w))) == e
    f = {"event": "frame", "t_mono": 2.0}
    assert event_from_wire(event_to_wire(f)) == f
    with pytest.raises(ValueError, match="daq.event/1"):
        event_from_wire({"schema": "daq.event/9", "event": "frame", "t_mono": 1.0})


def test_the_epoch_and_the_count_survive_the_frame_wire_form():
    s = st([], {"s": [(1.0, 1, "a"), (2.0, 0, "b")]})
    f = build_frame(D, s, 3.0)
    assert (f.streams["s"].epoch, f.streams["s"].epochs) == ("b", 2)
    assert frame_from_wire(json.loads(json.dumps(frame_to_wire(f)))) == f
