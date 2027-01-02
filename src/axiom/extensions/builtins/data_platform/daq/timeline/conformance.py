# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The rules that define a correct frame builder, runnable against any implementation.

Two ways in, both importable (nothing here needs a test framework):

- ``check_frame_builder(build)`` runs every rule against a Python callable
  ``(decl, state, t_mono) -> Frame`` and raises ``ConformanceError`` naming the
  first rule that failed, in a sentence. ``check_rule`` runs one;
  ``conformance_params()`` is the argument pair for ``pytest.mark.parametrize``.
- ``check_frames_wire(decl_wire, events_wire, frames_wire)`` takes recorded events
  and the frames some other implementation (not necessarily Python) produced from
  them, all in the versioned wire forms, and checks they equal the reference's.

Standard library only (see the package docstring).
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from .coordinator import DEFAULT_HISTORY, Coordinator, replay
from .declaration import ChannelDecl, StreamDecl, TimelineDecl
from .frame import (
    DEFAULT_MAX_RUNS,
    Frame,
    FrameBuilder,
    State,
    build_marks,
)
from .model import ClockRef, Derived, Reading, ReadingTime
from .wire import decl_from_wire, event_from_wire, event_to_wire, frame_to_wire

WIRE_RULE = "frames-on-the-wire-equal-the-reference"


class ConformanceError(AssertionError):
    """A builder broke a rule. ``rule`` names it; the message says how."""

    def __init__(self, rule: str, sentence: str) -> None:
        self.rule = rule
        self.sentence = sentence
        super().__init__(f"rule '{rule}': {sentence}")


class _Fail(Exception):
    pass


def _ok(condition: Any, sentence: str) -> None:
    if not condition:
        raise _Fail(sentence)


def _near(a: float | None, b: float, tol: float = 1e-9) -> bool:
    return a is not None and abs(a - b) <= tol


# ---- builders of inputs -------------------------------------------------------------

_WALL0 = 1_700_000_000.0


def _r(stream, channel, value, mono, *, quality="good", derived=None, wall=None, unit=None):
    return Reading(
        stream=stream,
        channel=channel,
        value=value,
        unit=unit,
        seq=None,
        time=ReadingTime(
            source_time=mono,
            source_clock=ClockRef("source", "host"),
            received_time=_WALL0 + mono if wall is None else wall,
            received_mono=mono,
            offset_s=0.001,
            offset_uncertainty_s=0.0002,
        ),
        quality=quality,
        derived=derived,
    )


def _c(key, max_age_s=None, held=False, needed_by=(), usable=("good",)):
    return ChannelDecl(key, max_age_s, held, tuple(needed_by), tuple(usable))


def _decl(streams: Mapping[str, float], channels: Sequence[ChannelDecl] = ()) -> TimelineDecl:
    return TimelineDecl(
        ClockRef("site", "hardware"),
        tuple(StreamDecl(n, d) for n, d in streams.items()),
        tuple(channels),
    )


def _state(readings=(), packets=None, dropped_readings=(), dropped_packets=()) -> State:
    by_key: dict[str, list[Reading]] = {}
    for r in sorted(readings, key=lambda r: r.time.received_mono):
        by_key.setdefault(r.key, []).append(r)
    return State(
        readings={k: tuple(v) for k, v in by_key.items()},
        packets={s: build_marks(p) for s, p in (packets or {}).items()},
        readings_dropped=frozenset(dropped_readings),
        packets_dropped=frozenset(dropped_packets),
    )


def _frame(build: FrameBuilder, decl: TimelineDecl, state: State, t: float) -> Frame:
    frame = build(decl, state, t)
    _ok(isinstance(frame, Frame), f"the builder must return a Frame, got {type(frame).__name__}")
    return frame


class _Clock:
    def __init__(self, t: float = 100.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


# ---- the rules ----------------------------------------------------------------------


def _latest_value_at_or_before_the_step(build):
    d = _decl({"fast": 10.0})
    s = _state(
        [_r("fast", "a", 1.0, 1.0), _r("fast", "a", 2.0, 2.0), _r("fast", "a", 3.0, 3.0)]
        + [_r("fast", "b", 9.0, 5.0)]
    )
    f = _frame(build, d, s, 2.5)
    a = f.samples.get("fast.a")
    _ok(
        a is not None and a.value == 2.0,
        "the frame for step 2.5 must hold the latest value received at or before it (2.0)",
    )
    _ok(
        _near(a.age_s, 0.5),
        f"that value's age must be the step minus its receive time (0.5), got {a.age_s}",
    )
    _ok("fast.b" not in f.samples, "a reading received after the step must not be in that frame")
    _ok(f.t_mono == 2.5, "the frame must record its own step time")
    g = _frame(build, d, _state([_r("fast", "a", 1.0, 2.0)]), 2.0)
    _ok(
        "fast.a" in g.samples and _near(g.samples["fast.a"].age_s, 0.0),
        "a reading received exactly at the step is in the frame with age 0",
    )


def _ages_from_the_monotonic_clock_only(build):
    d = _decl({"fast": 1.0}, [_c("fast.a", 0.5, needed_by=("control",)), _c("fast.b", 5.0)])
    hour = 3600.0

    def run(shifts):
        rs = [
            _r("fast", "a", 1.0, 10.0, wall=1e9 + shifts[0]),
            _r("fast", "b", 2.0, 11.0, wall=1e9 + 1 + shifts[1]),
            _r("fast", "c", 3.0, 10.5, wall=1e9 + 0.5 + shifts[2]),
        ]
        f = _frame(build, d, _state(rs, {"fast": [(10.0, 1), (11.0, 2)]}), 11.2)
        return (
            {k: (round(v.age_s, 4), v.usable, v.why) for k, v in f.samples.items()},
            f.faults,
            dict(f.stale_for),
            {k: (v.alive, v.packets, v.missing) for k, v in f.streams.items()},
        )

    base = run([0.0, 0.0, 0.0])
    _ok(
        _near(base[0]["fast.a"][0], 1.2, 1e-6) and base[0]["fast.a"][1] is False,
        "ages come from the monotonic clock only: with no clock step the first channel must be 1.2 s old (step minus monotonic receive time) and past its 0.5 s limit",
    )
    for shifts in (
        [hour] * 3,
        [hour, -hour, hour / 2],
        [-hour, hour, -hour / 2],
        [0.0, 2 * hour, -2 * hour],
    ):
        _ok(
            run(shifts) == base,
            f"moving the wall-clock fields by {shifts} s (a clock step) must change no age, usability, fault or stale_for: ages come from the monotonic clock only",
        )


def _nothing_is_invented(build):
    d = _decl({"fast": 10.0, "slow": 100.0}, [_c("fast.a", 1.0)])
    f = _frame(build, d, _state(), 1.0)
    _ok(
        f.samples == {},
        "a frame with no readings must have no samples: nothing is padded or invented",
    )
    _ok(
        any("fast.a" in x and "never reported" in x for x in f.faults),
        "a declared channel nothing reported must be a fault that says 'never reported'",
    )
    _ok(
        not any("never reported" in x for x in f.faults if "fast.a" not in x),
        "an undeclared channel nothing reported is not a fault",
    )
    s = _state(
        [_r("slow", "t", 20.0, 0.0)] + [_r("fast", "x", float(i), float(i)) for i in range(1, 6)]
    )
    frames = [_frame(build, d, s, float(t)) for t in range(1, 6)]
    _ok(
        [fr.samples["slow.t"].value for fr in frames] == [20.0] * 5,
        "a slow channel must not be given a new value at the fast rate",
    )
    _ok(
        all(_near(fr.samples["slow.t"].age_s, float(t)) for fr, t in zip(frames, range(1, 6))),
        "a held slow value's age must grow with the step",
    )
    _ok(
        all(set(fr.samples) <= {"slow.t", "fast.x"} for fr in frames),
        "a frame must hold only channels that were reported",
    )


def _sequence_gaps_are_counted(build):
    d = _decl({"fast": 10.0})

    def counts(pkts, t):
        st = _frame(build, d, _state([], {"fast": pkts}), t).streams["fast"]
        return st.packets, st.missing

    _ok(
        counts([(1.0, 1), (2.0, 2), (3.0, 6)], 3.0) == (3, 3),
        "sequence numbers 1, 2, 6 are 3 packets with 3 never seen",
    )
    _ok(
        counts([(1.0, 1), (2.0, 2), (3.0, 2), (4.0, 4), (5.0, 5)], 5.0) == (5, 1),
        "a repeated sequence number must hide no gap (1, 2, 2, 4, 5 has 3 never seen)",
    )
    _ok(
        counts([(1.0, 5), (2.0, 3), (3.0, 6)], 3.0) == (3, 1),
        "a late sequence number fills only its own place (5, 3, 6 has 4 never seen)",
    )
    _ok(
        counts([(1.0, 1), (9.0, 2)], 5.0) == (1, 0),
        "a packet after the step must not be counted in that frame",
    )
    _ok(
        _frame(build, d, _state([], {"fast": [(1.0, 1), (2.0, 4)]}), 2.0).samples == {},
        "a gap must never be filled with a sample",
    )


def _held_versus_refreshed_channels(build):
    d = _decl(
        {"slow": 5.0, "fast": 10.0},
        [_c("slow.m", held=True, needed_by=("control",)), _c("fast.a", 0.5)],
    )
    s = _state(
        [_r("slow", "m", "run", 1.0), _r("fast", "a", 1.0, 1.0)],
        {"slow": [(1.0, 1), (50.0, 2)], "fast": [(1.0, 1)]},
    )
    f = _frame(build, d, s, 52.0)
    m = f.samples["slow.m"]
    _ok(
        m.usable and _near(m.age_s, 51.0),
        "a held channel must stay usable however old while its stream is alive",
    )
    a = f.samples["fast.a"]
    _ok(
        not a.usable and a.why and "500 ms" in a.why,
        "a refreshed channel past its limit must be unusable and the reason must give the limit",
    )
    g = _frame(build, d, _state([_r("slow", "m", "run", 1.0)], {"slow": [(1.0, 1)]}), 60.0)
    _ok(
        not g.samples["slow.m"].usable and "stream slow" in (g.samples["slow.m"].why or ""),
        "a held channel whose stream is not alive must be unusable, and say which stream",
    )
    _ok("control" in g.stale_for, "a consumer that needs an unusable channel must be in stale_for")
    ok = _frame(
        build, d, _state([_r("slow", "m", "run", 1.0)], {"slow": [(1.0, 1), (59.0, 2)]}), 60.0
    )
    _ok(ok.samples["slow.m"].usable, "a held channel whose stream came back must be usable again")
    st = _frame(build, d, _state([], {"fast": [(1.0, 1)]}), 3.5).streams["fast"]
    _ok(
        st.alive and _near(st.age_s, 2.5),
        "a stream is alive while a packet arrived within its deadband",
    )
    dead = _frame(build, _decl({"fast": 1.0}), _state([], {"fast": [(1.0, 1)]}), 3.5)
    _ok(
        not dead.streams["fast"].alive
        and any("stream fast" in x and "2.5 s" in x and "1 s" in x for x in dead.faults),
        "a stream past its deadband must not be alive and the fault must give the age and the limit",
    )
    never = _frame(build, _decl({"fast": 1.0}), _state(), 3.0)
    _ok(
        never.streams["fast"].age_s is None
        and any("never sent a packet" in x for x in never.faults),
        "a stream that never sent a packet must say so",
    )


def _derived_delay_is_in_the_age(build):
    dv = Derived("fast.x", "boxcar", 0.25, {"n": 8})
    d = _decl({"loop": 10.0}, [_c("loop.x", 0.6)])
    s = _state([_r("loop", "x", 1.0, 1.0, derived=dv)], {"loop": [(1.0, 1)]})
    smp = _frame(build, d, s, 1.5).samples["loop.x"]
    _ok(smp.derived == dv, "a derived sample must carry its filter, source and delay")
    _ok(
        _near(smp.age_s, 0.75),
        f"a derived value's age must include its filter delay (0.5 + 0.25), got {smp.age_s}",
    )
    _ok(
        not smp.usable, "the filter delay must be able to push a derived channel past its age limit"
    )
    plain = _state([_r("loop", "x", 1.0, 1.0)], {"loop": [(1.0, 1)]})
    p = _frame(build, d, plain, 1.5).samples["loop.x"]
    _ok(p.usable and p.derived is None, "a measured sample must not be marked derived")


def _usable_qualities(build):
    d = _decl(
        {"fast": 10.0},
        [_c("fast.a", 5.0, needed_by=("control",)), _c("fast.s", 5.0, usable=("good", "suspect"))],
    )

    def one(key, q):
        s = _state([_r("fast", key, 1.0, 1.0, quality=q)], {"fast": [(1.0, 1)]})
        return _frame(build, d, s, 1.1)

    _ok(one("a", "good").samples["fast.a"].usable, "a declared channel must accept good by default")
    for q in ("stale", "suspect", "saturated", "bad"):
        _ok(
            not one("a", q).samples["fast.a"].usable,
            f"a declared channel must by default refuse quality {q}",
        )
    f = one("a", "suspect")
    _ok(
        f.samples["fast.a"].why == "channel fast.a: quality is suspect, this channel accepts good",
        "the reason must name the quality and what the channel accepts",
    )
    _ok(
        any("quality is suspect" in r for r in f.stale_for.get("control", ())),
        "an unusable quality must make the consumers that need it stale",
    )
    _ok(
        one("s", "suspect").samples["fast.s"].usable
        and not one("s", "bad").samples["fast.s"].usable,
        "a channel that declares it accepts suspect must use a suspect value, and bad is never usable",
    )
    und = _decl({"fast": 10.0})
    for q, usable in (
        ("good", True),
        ("suspect", True),
        ("stale", True),
        ("saturated", True),
        ("bad", False),
    ):
        s = _state([_r("fast", "x", 1.0, 1.0, quality=q)], {"fast": [(1.0, 1)]})
        _ok(
            _frame(build, und, s, 1.0).samples["fast.x"].usable is usable,
            f"an undeclared channel's only unusable quality is bad (quality {q})",
        )


def _a_short_history_says_so(build):
    d = _decl({"s": 100.0}, [_c("s.known", 50.0, needed_by=("control",))])
    s = _state(
        [_r("s", "known", 1.0, 10.0), _r("s", "other", 2.0, 10.0)],
        {"s": [(10.0, 1)]},
        dropped_readings=["s.known", "s.other"],
        dropped_packets=["s"],
    )
    f = _frame(build, d, s, 9.0)
    _ok(f.samples == {}, "a step before the oldest kept reading must not get a sample")
    _ok(
        set(f.unknown) == {"s.known", "s.other"},
        "every channel whose history does not reach back, declared or not, must be in unknown",
    )
    for key in ("s.known", "s.other"):
        _ok(
            any(
                x.startswith(f"channel {key}: history does not reach back to this step")
                and "raise `history`" in x
                for x in f.faults
            ),
            f"{key}: a short history must be a fault saying history does not reach back",
        )
    _ok(
        not any("never reported" in x for x in f.faults),
        "a short history must never look like 'never reported'",
    )
    _ok(
        set(f.stale_for) == {"control"} and all("s.other" not in r for r in f.stale_for["control"]),
        "stale_for must come only from declared channels",
    )
    inside = _frame(build, d, s, 10.5)
    _ok(
        inside.unknown == {}
        and set(inside.samples) == {"s.known", "s.other"}
        and not any("history" in x for x in inside.faults),
        "a step inside the window must be unaffected",
    )
    untouched = _frame(build, d, _state([], {"s": [(10.0, 1)]}), 9.0)
    _ok(untouched.unknown == {}, "when nothing was dropped an early step is absent, not unknown")


def _unknown_is_not_zero(build):
    d = _decl({"slow": 100.0})
    short = _state([], {"slow": [(10.0, 5), (11.0, 6)]}, dropped_packets=["slow"])
    s = _frame(build, d, short, 9.0).streams["slow"]
    _ok(
        s.packets is None and s.missing is None and s.age_s is None and s.alive is False,
        "a stream whose marks do not reach back must have packets, missing and age None and not be alive: unknown is never zero",
    )
    _ok(s.epochs is None, "its epoch count is unknown too")
    never = _frame(build, d, _state(), 9.0).streams["slow"]
    _ok(
        (never.packets, never.missing) == (0, 0),
        "a stream that truly never sent a packet has zero packets and zero missing",
    )
    inside = _frame(build, d, short, 10.5).streams["slow"]
    _ok(
        inside.packets == 1 and inside.missing == 0,
        "a step inside the window must have real counters",
    )


def _a_restart_is_an_epoch(build):
    d = _decl({"s": 100.0})

    def counts(pkts):
        st = _frame(build, d, _state([], {"s": pkts}), 100.0).streams["s"]
        return st.packets, st.missing, st.epoch, st.epochs

    one = [(float(i), n, "a") for i, n in enumerate(range(1, 6), start=1)]
    two = [(float(i), n, "b") for i, n in enumerate(range(0, 4), start=10)]
    _ok(
        counts(one + two) == (9, 0, "b", 2),
        "a source that restarts at 0 under a new epoch must not look like repeats, and the state must say its epoch and how many it has had",
    )
    _ok(
        counts(
            [
                (1.0, 1, "a"),
                (2.0, 2, "a"),
                (3.0, 5, "a"),
                (4.0, 0, "b"),
                (5.0, 1, "b"),
                (6.0, 4, "b"),
            ]
        )[:2]
        == (6, 4),
        "packets and missing must be totals across epochs",
    )
    _ok(
        counts([(1.0, 1, None), (2.0, 2, None), (3.0, 6, None)]) == (3, 3, None, 1),
        "epoch None throughout must behave as a single run",
    )


def _deterministic_with_equal_serialisation(build):
    d = _decl(
        {"fast": 1.0, "slow": 5.0},
        [
            _c("fast.a", 0.5, needed_by=("control", "display")),
            _c("slow.m", held=True, needed_by=("control",)),
        ],
    )
    rs = [_r("slow", "m", "x", 1.0), _r("fast", "b", 1.0, 1.0), _r("fast", "a", 1.0, 1.0)]
    pk = {"slow": [(1.0, 1)], "fast": [(1.0, 1), (1.5, 3)]}
    s1 = _state(rs, pk)
    s2 = State(
        readings=dict(reversed(list(s1.readings.items()))),
        packets=dict(reversed(list(s1.packets.items()))),
        readings_dropped=s1.readings_dropped,
        packets_dropped=s1.packets_dropped,
    )
    a, b, c = (_frame(build, d, s, 4.0) for s in (s1, s1, s2))
    _ok(a == b, "two builds of the same inputs must be equal")
    _ok(a == c, "the frame must not depend on the order a state's mappings were filled in")
    _ok(
        json.dumps(frame_to_wire(a)) == json.dumps(frame_to_wire(c)),
        "two builds of the same inputs must serialize identically",
    )
    for name, mapping in (
        ("samples", a.samples),
        ("streams", a.streams),
        ("stale_for", a.stale_for),
        ("unknown", a.unknown),
    ):
        _ok(list(mapping) == sorted(mapping), f"{name} must be ordered by key")


def _scripted(build, record=True):
    d = _decl(
        {"fast": 0.5, "mid": 2.0, "onchange": 30.0, "loop": 1.0},
        [
            _c("fast.a", 0.3, needed_by=("control",)),
            _c("mid.b", 3.0, needed_by=("display",)),
            _c("onchange.mode", held=True, needed_by=("control", "display")),
            _c("loop.x", 0.6, needed_by=("control",)),
        ],
    )
    clock = _Clock(1000.0)
    c = Coordinator(d, clock=clock, wall=lambda: 7e8 + clock.t, record=record, build=build)
    seq = {"fast": 0, "mid": 0, "loop": 0}
    live = []
    for step in range(60):
        clock.t += 0.1
        if not 25 <= step < 35:
            seq["fast"] += 2 if 15 <= step < 18 else 1
            c.packet("fast", seq["fast"])
            c.receive("fast", "a", float(step))
        if step % 5 == 0:
            seq["mid"] += 1
            c.packet("mid", seq["mid"])
            c.receive("mid", "b", step * 2.0)
        if step in (7, 45):
            c.packet("onchange", step)
            c.receive("onchange", "mode", "run" if step == 7 else "hold")
        if step % 4 == 0:
            seq["loop"] += 1
            c.packet("loop", seq["loop"])
            c.receive("loop", "x", step / 3, derived=Derived("fast.a", "boxcar", 0.2))
        live.append(c.frame())
    return d, c, live


def _replay_equals_live(build):
    d, c, live = _scripted(build)
    _ok(
        any(f.faults for f in live) and any(f.stale_for for f in live),
        "the scripted run must exercise faults and staleness",
    )
    events = [event_from_wire(json.loads(json.dumps(event_to_wire(e)))) for e in c.events()]
    again = replay(d, events, build=build)
    _ok(
        len(again) == len(live),
        f"replaying the recorded events must give {len(live)} frames, got {len(again)}",
    )
    for i, (x, y) in enumerate(zip(live, again)):
        _ok(x == y, f"replay must equal the live run: frame {i} differs")


def _order_independence_inside_the_caps(build):
    rng = random.Random(7)
    monos = rng.sample(range(1, 300), 70)
    d = _decl(
        {"s1": 2.0, "s2": 5.0},
        [_c("s1.a", 1.0, needed_by=("p",)), _c("s1.b", held=True), _c("s2.a", 3.0)],
    )
    readings = [
        _r(
            *rng.choice([("s1", "a"), ("s1", "b"), ("s2", "a"), ("s2", "z")]),
            float(i),
            m / 10.0,
            quality=rng.choice(["good", "suspect"]),
        )
        for i, m in enumerate(monos[:45])
    ]
    packets = [(rng.choice(["s1", "s2"]), m / 10.0, rng.randint(1, 20)) for m in monos[45:]]

    def run(history, order):
        items = [("r", r) for r in readings] + [("p", p) for p in packets]
        if order is None:
            items.sort(key=lambda x: x[1].time.received_mono if x[0] == "r" else x[1][1])
        else:
            random.Random(order).shuffle(items)
        c = Coordinator(
            d,
            clock=_Clock(),
            wall=lambda: 0.0,
            history=history,
            max_runs=DEFAULT_MAX_RUNS,
            build=build,
        )
        for kind, x in items:
            c.observe(x) if kind == "r" else c.packet(x[0], x[2], mono=x[1])
        return [c.frame(t / 4.0) for t in range(0, 130)]

    for history in (3, DEFAULT_HISTORY):
        base = run(history, None)
        for order in (1, 2, 3):
            _ok(
                run(history, order) == base,
                f"with history {history} the same items offered in a different order must give equal frames at every step",
            )


_RULES: dict[str, Callable[[FrameBuilder], None]] = {
    "latest-value-at-or-before-the-step": _latest_value_at_or_before_the_step,
    "ages-from-the-monotonic-clock-only": _ages_from_the_monotonic_clock_only,
    "nothing-is-invented": _nothing_is_invented,
    "sequence-gaps-are-counted": _sequence_gaps_are_counted,
    "held-versus-refreshed-channels": _held_versus_refreshed_channels,
    "derived-delay-is-in-the-age": _derived_delay_is_in_the_age,
    "usable-qualities": _usable_qualities,
    "a-short-history-says-so": _a_short_history_says_so,
    "unknown-is-not-zero": _unknown_is_not_zero,
    "a-restart-is-an-epoch": _a_restart_is_an_epoch,
    "deterministic-with-equal-serialisation": _deterministic_with_equal_serialisation,
    "replay-equals-live": _replay_equals_live,
    "order-independence-inside-the-caps": _order_independence_inside_the_caps,
}


def rule_names() -> tuple[str, ...]:
    return tuple(_RULES)


def conformance_params() -> tuple[str, list[str]]:
    """The arguments for ``pytest.mark.parametrize``: one test per rule."""
    return "rule", list(_RULES)


def check_rule(build: FrameBuilder, name: str) -> None:
    """Run one rule against ``build``; raise ``ConformanceError`` naming it on failure."""
    if name not in _RULES:
        raise ValueError(f"unknown rule {name!r}; the rules are: {', '.join(_RULES)}")
    try:
        _RULES[name](build)
    except _Fail as e:
        raise ConformanceError(name, str(e)) from None
    except Exception as e:
        raise ConformanceError(name, f"the builder raised {type(e).__name__}: {e}") from e


def check_frame_builder(build: FrameBuilder, rules: Sequence[str] | None = None) -> None:
    """Run every rule (or the named ones) against ``build``; stop at the first failure."""
    for name in rules if rules is not None else _RULES:
        check_rule(build, name)


# ---- frames from another implementation, on the wire ----------------------------------


def _differences(expected: Any, got: Any, path: str, tol: float) -> str | None:
    if isinstance(expected, Mapping) and isinstance(got, Mapping):
        for k in sorted(set(expected) | set(got)):
            where = f"{path}.{k}" if path else str(k)
            if k not in got:
                return f"{where}: missing (expected {expected[k]!r})"
            if k not in expected:
                return f"{where}: not expected (got {got[k]!r})"
            found = _differences(expected[k], got[k], where, tol)
            if found:
                return found
        return None
    if isinstance(expected, list) and isinstance(got, list):
        if len(expected) != len(got):
            return f"{path}: expected {len(expected)} items, got {len(got)}"
        for i, (e, g) in enumerate(zip(expected, got)):
            found = _differences(e, g, f"{path}[{i}]", tol)
            if found:
                return found
        return None
    numbers = (int, float)
    if (
        isinstance(expected, numbers)
        and isinstance(got, numbers)
        and not isinstance(expected, bool)
        and not isinstance(got, bool)
    ):
        return None if abs(expected - got) <= tol else f"{path}: expected {expected!r}, got {got!r}"
    return (
        None
        if expected == got and type(expected) is type(got)
        else f"{path}: expected {expected!r}, got {got!r}"
    )


def check_frames_wire(
    decl_wire: Mapping[str, Any],
    events_wire: Sequence[Mapping[str, Any]],
    frames_wire: Sequence[Mapping[str, Any]],
    *,
    history: int = DEFAULT_HISTORY,
    max_runs: int = DEFAULT_MAX_RUNS,
    abs_tol: float = 0.0,
) -> int:
    """Check frames another implementation produced from recorded events.

    All three arguments are in the versioned wire forms (``daq.decl/1``,
    ``daq.event/1``, ``daq.frame/1``). The reference builder replays the events;
    each frame must equal the reference's (floats within ``abs_tol``, exact by
    default). Returns the number of frames checked, or raises ``ConformanceError``
    saying which frame and which field differ.
    """
    try:
        decl = decl_from_wire(decl_wire)
        events = [event_from_wire(e) for e in events_wire]
    except (ValueError, KeyError) as e:
        raise ConformanceError(
            WIRE_RULE, f"the declaration or events could not be read: {e}"
        ) from e
    expected = [frame_to_wire(f) for f in replay(decl, events, history=history, max_runs=max_runs)]
    got = list(frames_wire)
    if len(got) < len(expected):
        raise ConformanceError(
            WIRE_RULE,
            f"the recorded events ask for {len(expected)} frames, but {len(got)} were supplied "
            f"(frame {len(got)} is missing)",
        )
    if len(got) > len(expected):
        raise ConformanceError(
            WIRE_RULE,
            f"frame {len(expected)} was supplied but the events ask for only {len(expected)} frames",
        )
    for i, (e, g) in enumerate(zip(expected, got)):
        found = _differences(e, g, "", abs_tol)
        if found:
            raise ConformanceError(
                WIRE_RULE,
                f"frame {i}: {found.lstrip('.')} (reference first, then the other implementation)",
            )
    return len(expected)
