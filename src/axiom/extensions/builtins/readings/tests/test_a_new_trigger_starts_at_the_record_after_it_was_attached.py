# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A trigger attached for the first time is fed the records journaled after it was
attached, and none from before (RDG-012).

The instrument's triggers share one place in the journal, and that place can be behind
the journal's end: the holder stopped between a write and the read of it, or a slow
trigger has the thread waiting. A trigger that is new to the instrument does not start
at that place. Its start is the journal's end at the moment it is attached, taken while
nothing is being fed. A trigger that was already attached resumes where it stopped.

Nothing here waits on a clock to line two threads up: the records are written by the
test, on its own thread, before and after each attachment.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from .sensor import until
from .triggers_fakes import Made, Spy, catalog

pytestmark = pytest.mark.acceptance("RDG-012")

UNITS = {"position": "count"}


def _journal(state_dir: Path):
    from axiom.extensions.builtins.readings.journal import ReadingsJournal

    return ReadingsJournal(
        state_dir, "meter-1", schema_id="test/meter-v1", sensitivity="internal", max_bytes=None
    )


def _write(journal: Any, triggers: Any, count: int) -> None:
    """Journal ``count`` more records, as capture does: write, then wake the triggers."""
    from axiom.extensions.builtins.readings.sources import Instant

    with journal.lock:
        start = journal.journal.end
    for n in range(start, start + count):
        assert journal.write(Instant(ts=1_800_000_000.0 + n, values={"position": float(n)}))
        if triggers is not None:
            triggers.wake()


def _triggers(state_dir: Path, journal: Any, found: Any):
    from axiom.extensions.builtins.readings.runner import TriggerSet

    return TriggerSet("meter-1", state_dir=state_dir, journal=journal, units=UNITS, catalog=found)


def _seqs(spy: Spy) -> list[int]:
    with spy.lock:
        return [r.seq for r in spy.seen]


def test_records_the_stopped_holder_never_read_are_not_fed_to_a_trigger_attached_later(state_dir):
    journal = _journal(state_dir)
    before = _triggers(state_dir, journal, catalog())
    before.apply(())
    _write(journal, None, 3)
    before.start()  # nothing attached: its place in the journal is record 3
    before.stop()
    _write(journal, None, 2)  # written, and the holder stopped before reading them

    spies = Made(Spy)
    after = _triggers(state_dir, journal, catalog(spy=spies))
    try:
        assert after.apply(({"name": "spy"},))["running"] == ["spy"]
        after.start()
        _write(journal, after, 3)
        assert until(lambda: len(_seqs(spies.built[0])) >= 3)
        assert _seqs(spies.built[0]) == [5, 6, 7], "only what was journaled after it was attached"
    finally:
        after.stop()


def test_a_trigger_attached_while_another_is_behind_starts_at_the_journals_end(state_dir):
    journal = _journal(state_dir)
    holder: dict[str, Any] = {}

    class Attaches(Spy):
        """On its first record, attaches ``late``: the moment is fixed, with records waiting."""

        def observe(self, record: Any):
            if not self.seen:
                answer = holder["set"].apply(({"name": "first"}, {"name": "late"}))
                assert answer["running"] == ["first", "late"]
            return super().observe(record)

    first, late = Made(Attaches), Made(Spy)
    triggers = holder["set"] = _triggers(state_dir, journal, catalog(first=first, late=late))
    try:
        triggers.apply(({"name": "first"},))
        triggers.start()
        _write(journal, None, 5)  # all five are journaled before `first` is fed any of them
        triggers.wake()
        assert until(lambda: len(_seqs(first.built[0])) >= 5)
        _write(journal, triggers, 2)
        assert until(lambda: len(_seqs(first.built[0])) >= 7 and len(_seqs(late.built[0])) >= 2)
        assert _seqs(first.built[0]) == [0, 1, 2, 3, 4, 5, 6], "the one attached all along"
        assert _seqs(late.built[0]) == [5, 6], "not the four that were waiting when it was attached"
    finally:
        triggers.stop()


def test_a_trigger_that_was_attached_before_resumes_where_it_stopped(state_dir):
    journal = _journal(state_dir)
    spies = Made(Spy)
    first = _triggers(state_dir, journal, catalog(spy=spies))
    first.apply(({"name": "spy"},))
    first.start()
    _write(journal, first, 3)
    assert until(lambda: len(_seqs(spies.built[0])) >= 3)
    first.stop()
    _write(journal, None, 2)  # journaled while no holder was feeding it

    again = _triggers(state_dir, journal, catalog(spy=spies))
    try:
        again.apply(({"name": "spy"},))
        again.start()
        assert until(lambda: len(_seqs(spies.built[1])) >= 2)
        assert _seqs(spies.built[0]) + _seqs(spies.built[1]) == [0, 1, 2, 3, 4], "none missed"
    finally:
        again.stop()


def test_a_trigger_detached_and_attached_again_is_new(state_dir):
    journal = _journal(state_dir)
    spies = Made(Spy)
    triggers = _triggers(state_dir, journal, catalog(spy=spies))
    try:
        triggers.apply(({"name": "spy"},))
        triggers.start()
        _write(journal, triggers, 2)
        assert until(lambda: len(_seqs(spies.built[0])) >= 2)
        triggers.apply(())
    finally:
        triggers.stop()
    _write(journal, None, 2)  # while it was not attached

    again = _triggers(state_dir, journal, catalog(spy=spies))
    try:
        again.apply(({"name": "spy"},))
        again.start()
        _write(journal, again, 1)
        assert until(lambda: len(_seqs(spies.built[1])) >= 1)
        assert _seqs(spies.built[1]) == [4]
    finally:
        again.stop()
