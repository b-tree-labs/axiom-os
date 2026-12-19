# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Replay equals live (ADR-266 decision 5, last sentence).

Drive a coordinator on an injected clock, record every event it was given as
plain data, replay them, and the frames come out equal one for one.
"""

from __future__ import annotations

import json
import random

from axiom.extensions.builtins.data_platform.daq.timeline import (
    ClockRef,
    Coordinator,
    Derived,
    frame_to_wire,
    replay,
)

from ._timeline_fixtures import FakeClock, chan, decl


def _decl():
    return decl(
        {"fast": 0.5, "mid": 2.0, "onchange": 30.0, "loop": 1.0},
        [
            chan("fast.a", 0.3, needed_by=("control",)),
            chan("mid.b", 3.0, needed_by=("display",)),
            chan("onchange.mode", held=True, needed_by=("control", "display")),
            chan("loop.x", 0.6, needed_by=("control",)),
        ],
    )


def _scenario():
    clock = FakeClock(1000.0)
    c = Coordinator(_decl(), clock=clock, wall=lambda: 7e8 + clock.t, record=True)
    host = ClockRef("src", "host")
    seq = {"fast": 0, "mid": 0, "loop": 0}
    live = []
    for step in range(80):
        clock.advance(0.1)
        silent = 30 <= step < 42  # the fast stream goes quiet, then comes back
        if not silent:
            seq["fast"] += 1
            if 20 <= step < 24:
                seq["fast"] += 1  # a sequence gap
            c.packet("fast", seq["fast"])
            c.receive(
                "fast",
                "a",
                step * 1.0,
                unit="u",
                seq=seq["fast"],
                source_time=step * 0.1,
                source_clock=host,
                offset_s=0.001,
                offset_uncertainty_s=0.0002,
            )
        if step % 5 == 0:
            seq["mid"] += 1
            c.packet("mid", seq["mid"])
            c.receive("mid", "b", step * 2.0)
        if step in (7, 55):
            c.packet("onchange", step)
            c.receive("onchange", "mode", "run" if step == 7 else "hold")
        if step % 4 == 0:
            seq["loop"] += 1
            c.packet("loop", seq["loop"])
            c.receive("loop", "x", step / 3, derived=Derived("fast.a", "boxcar", 0.2, {"n": 4}))
        live.append(c.frame())
    return c, live


def test_replaying_the_recorded_events_rebuilds_every_live_frame_one_for_one():
    c, live = _scenario()
    again = replay(_decl(), c.events())
    assert len(again) == len(live) == 80
    for a, b in zip(live, again):
        assert a == b
    assert [json.dumps(frame_to_wire(f)) for f in live] == [
        json.dumps(frame_to_wire(f)) for f in again
    ]


def test_the_scenario_really_exercises_gaps_silence_recovery_and_derived_values():
    _, live = _scenario()
    assert any(not f.streams["fast"].alive for f in live)
    assert any(f.streams["fast"].alive for f in live[45:])
    assert live[-1].streams["fast"].missing > 0
    assert any(f.stale_for for f in live) and any(not f.stale_for for f in live)
    assert any("never reported" in x for x in live[0].faults)
    assert any(f.samples.get("loop.x") and f.samples["loop.x"].derived for f in live)


def test_events_survive_a_json_round_trip_so_a_journal_can_hold_them():
    c, live = _scenario()
    events = json.loads(json.dumps(list(c.events())))
    assert replay(_decl(), events) == live


def test_replay_after_a_restart_gives_the_same_frames_as_the_run_that_never_stopped():
    c, live = _scenario()
    events = c.events()
    first = replay(_decl(), events)
    second = replay(_decl(), events)
    assert first == second == live


def _random_run(seed):
    rng = random.Random(seed)
    names = ["s1", "s2", "s3"]
    d = decl(
        {n: rng.choice([0.2, 1.0, 5.0]) for n in names},
        [
            chan(
                f"{n}.{ch}",
                rng.choice([0.3, 2.0]) if rng.random() < 0.6 else None,
                needed_by=rng.sample(["p", "q", "r"], rng.randint(0, 2)),
            )
            for n in names
            for ch in ("a", "b")
        ]
        + [chan("s1.h", held=True, needed_by=("p",))],
    )
    clock = FakeClock(rng.uniform(0, 1e5))
    c = Coordinator(
        d,
        clock=clock,
        wall=lambda: rng.uniform(0, 1e9),
        record=True,
        history=rng.choice([2, 8, 64]),
    )
    live = []
    seqs = dict.fromkeys(names, 0)
    for _ in range(rng.randint(30, 120)):
        clock.advance(rng.choice([0.0, 0.01, 0.1, 0.7, 3.0]))
        s = rng.choice(names)
        roll = rng.random()
        if roll < 0.35:
            seqs[s] += rng.choice([1, 1, 1, 2, 5, 0, -1])
            c.packet(s, seqs[s])
        elif roll < 0.8:
            derived = (
                Derived(f"{s}.a", "f", rng.choice([0.0, 0.25])) if rng.random() < 0.2 else None
            )
            c.receive(
                s,
                rng.choice(["a", "b", "h", "zz"]),
                rng.choice([rng.uniform(-9, 9), "txt", 3]),
                quality=rng.choice(["good", "good", "bad", "suspect", "stale"]),
                derived=derived,
            )
        else:
            live.append(c.frame(clock.t - rng.choice([0.0, 0.0, 0.05, 0.5])))
    live.append(c.frame())
    return d, c, live


def test_a_seeded_random_scenario_replays_equal_to_live_for_many_seeds():
    for seed in range(40):
        d, c, live = _random_run(seed)
        events = json.loads(json.dumps(list(c.events())))
        again = replay(d, events, history=c.history)
        assert again == live, f"seed {seed}"
