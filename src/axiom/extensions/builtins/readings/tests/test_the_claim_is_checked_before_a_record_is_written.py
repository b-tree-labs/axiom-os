# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A copy that no longer holds the claim writes nothing more (RDG-008, ADR-275 D5).

One process at a time may write an instrument's journal. The claim goes stale after 30 s
without a refresh, and a standby then takes over. A holder that paused past that window
(the machine slept, a write to disk hung) wakes up with a record in hand: it must find
out that it lost the claim before it writes that record, not after, because two writers
is the case the design rules out.
"""

from __future__ import annotations

import json
import queue
import time
from types import SimpleNamespace

import pytest

from .helpers import journaled
from .sensor import until

pytestmark = pytest.mark.acceptance("RDG-008")


class _Gated:
    """A session that hands on exactly what the test gives it, when the test gives it."""

    partial = 0

    def __init__(self) -> None:
        self.given: queue.Queue = queue.Queue()

    def read(self, timeout_s: float):
        from axiom.extensions.builtins.readings.sources import StallTimeout

        try:
            return self.given.get(timeout=timeout_s)
        except queue.Empty:
            raise StallTimeout("nothing given") from None

    def close(self) -> None:
        self.given.put(None)


def _instant(n: int):
    from axiom.extensions.builtins.readings.sources import Instant

    return Instant(
        ts=1.8e9 + n, values={"temp": 20.0 + n, "power": 1000.0 + n, "position": float(n)}
    )


def test_a_holder_that_lost_the_claim_while_paused_does_not_write_the_record_in_hand(
    state_dir, declare, supervise
):
    from axiom.extensions.builtins.readings import state as rs
    from axiom.infra import pending_claim

    sessions: list[_Gated] = []

    def build(connector):
        def open_session():
            sessions.append(_Gated())
            return sessions[-1]

        return SimpleNamespace(open=open_session)

    sup = supervise(declare(), build=build, stall_s=30.0)
    assert until(lambda: len(sessions) == 1)
    for n in range(3):
        sessions[0].given.put(_instant(n))
    assert until(lambda: len(journaled(state_dir)) == 3)

    # The holder is blocked reading (its pause). Meanwhile its claim went stale and another
    # copy took it: the claim file now carries that copy's token.
    path = rs.claim_path("meter-1", state_dir)
    owner = pending_claim._this_process()  # a live owner, so the claim is not stale
    path.write_text(json.dumps({**owner, "token": "another-copy"}), encoding="utf-8")
    time.sleep(0.2)  # longer than the holder waits between looks at its claim
    sessions[0].given.put(_instant(3))  # it wakes up with this record in hand

    assert until(lambda: sup.state.value == "waiting"), "it noticed that it lost the claim"
    assert [r.envelope.seq for r in journaled(state_dir)] == [0, 1, 2], (
        "the record it woke up with was not written beside the new holder's"
    )
    assert sup.counters["records"] == 3


class _Claim:
    def __init__(self, held: bool) -> None:
        self._held = held
        self.touched = 0

    def held(self) -> bool:
        return self._held

    def touch(self) -> None:
        self.touched += 1


def _idle_supervisor(state_dir, declare, held: bool):
    from axiom.extensions.builtins.readings.capture import InstrumentSupervisor

    sup = InstrumentSupervisor(declare(), state_dir=state_dir, poll_s=1.0)
    sup._claim = _Claim(held)
    return sup


def test_the_claim_is_looked_at_again_after_the_machine_slept(state_dir, declare):
    """A sleeping machine can stop the monotonic clock, so the wall clock is read too."""
    sup = _idle_supervisor(state_dir, declare, held=False)
    sup._last_claim_check = time.monotonic()  # it looked a moment ago, by the monotonic clock
    sup._last_claim_wall = time.time() - 60.0  # and a minute ago, by the wall clock

    assert sup._still_held() is False


def test_the_claim_is_not_read_for_every_record(state_dir, declare):
    sup = _idle_supervisor(state_dir, declare, held=True)

    assert sup._still_held() is True
    assert sup._still_held() is True

    assert sup._claim.touched == 1, "within a second of the last look, it is not read again"
