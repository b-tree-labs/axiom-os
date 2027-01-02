# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""History is correct whatever order readings and packet marks arrive in.

Each channel's history and each stream's marks are kept ordered by the monotonic
receive time. The oldest by that time is the one dropped when history is full,
which may be the item just offered. The same items offered in any order give the
same frames.
"""

from __future__ import annotations

import json
import random

from axiom.extensions.builtins.data_platform.daq.timeline import Coordinator, replay

from ._timeline_fixtures import FakeClock, chan, decl, rd

D = decl(
    {"s1": 2.0, "s2": 5.0},
    [
        chan("s1.a", 1.0, needed_by=("p",)),
        chan("s1.b", held=True, needed_by=("q",)),
        chan("s2.a", 3.0),
    ],
)


def _coord(history=64, record=False):
    return Coordinator(D, clock=FakeClock(), wall=lambda: 0.0, record=record, history=history)


def test_a_reading_arriving_late_is_filed_by_its_receive_time_not_its_arrival():
    c = _coord()
    c.observe(rd("s1", "a", 2.0, 5.0))
    c.observe(rd("s1", "a", 1.0, 3.0))  # received earlier, arrived later
    assert c.frame(4.0).samples["s1.a"].value == 1.0
    assert c.frame(6.0).samples["s1.a"].value == 2.0


def test_equal_receive_times_keep_arrival_order():
    c = _coord()
    c.observe(rd("s1", "a", 1.0, 3.0))
    c.observe(rd("s1", "a", 2.0, 3.0))
    assert c.frame(3.0).samples["s1.a"].value == 2.0


def test_when_full_the_oldest_by_receive_time_is_dropped_even_if_it_was_just_offered():
    c = _coord(history=2)
    c.observe(rd("s1", "a", 3.0, 3.0))
    c.observe(rd("s1", "a", 4.0, 4.0))
    c.observe(rd("s1", "a", 1.0, 1.0))  # older than both kept: dropped at once
    kept = c.snapshot().readings["s1.a"]
    assert [r.value for r in kept] == [3.0, 4.0]
    f = c.frame(2.0)  # before what is kept, and history was dropped
    assert "s1.a" not in f.samples and "history does not reach back" in f.unknown["s1.a"]


def test_a_late_packet_is_filed_by_its_receive_time_and_counters_follow_that_order():
    c = _coord()
    c.packet("s1", 3, mono=3.0)
    c.packet("s1", 1, mono=1.0)
    c.packet("s1", 2, mono=2.0)
    assert (lambda s: (s.packets, s.missing))(c.frame(3.0).streams["s1"]) == (3, 0)
    assert (lambda s: (s.packets, s.missing))(c.frame(1.5).streams["s1"]) == (1, 0)


def _items(rng):
    readings = []
    monos = rng.sample(range(1, 400), 90)
    for i, m in enumerate(monos[:60]):
        s, ch = rng.choice([("s1", "a"), ("s1", "b"), ("s2", "a"), ("s2", "z")])
        readings.append(
            rd(s, ch, float(i), m / 10.0, quality=rng.choice(["good", "good", "suspect"]))
        )
    packets = [(rng.choice(["s1", "s2"]), m / 10.0, rng.randint(1, 30)) for m in monos[60:]]
    return readings, packets


def _run(readings, packets, history, order_seed):
    items = [("r", r) for r in readings] + [("p", p) for p in packets]
    if order_seed is None:
        items.sort(key=lambda x: x[1].time.received_mono if x[0] == "r" else x[1][1])
    else:
        random.Random(order_seed).shuffle(items)
    c = _coord(history=history, record=True)
    for kind, x in items:
        if kind == "r":
            c.observe(x)
        else:
            c.packet(x[0], x[2], mono=x[1])
    steps = [t / 4.0 for t in range(0, 180)]
    live = [c.frame(t) for t in steps]
    return c, live


def test_the_same_items_in_sorted_and_shuffled_orders_give_equal_frames_at_every_step():
    for seed in range(25):
        rng = random.Random(seed)
        readings, packets = _items(rng)
        for history in (2, 5, 64):
            _, base = _run(readings, packets, history, None)
            for order in (1, 2, 3, 4):
                c, live = _run(readings, packets, history, order)
                assert live == base, f"seed {seed} history {history} order {order}"
                events = json.loads(json.dumps(list(c.events())))
                assert replay(D, events, history=history) == live
