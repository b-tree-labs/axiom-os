# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The journal is bounded, and what it gives up when full follows the sensitivity (RDG-009).

``open`` and ``internal`` records drop the oldest segments; a controlled class is never
dropped: the writer refuses the record and counts it, and the instrument says so.
Repeats are found by the record's time, against the journal's newest records.
"""

from __future__ import annotations

import time

import pytest

pytestmark = pytest.mark.acceptance("RDG-009")


def _writer(state_dir, sensitivity, **kwargs):
    from axiom.extensions.builtins.readings.journal import ReadingsJournal

    return ReadingsJournal(
        state_dir,
        "meter-1",
        schema_id="test/meter-v1",
        sensitivity=sensitivity,
        max_bytes=kwargs.pop("max_bytes", 6000),
        segment_records=kwargs.pop("segment_records", 5),
        **kwargs,
    )


def _instant(n):
    from axiom.extensions.builtins.readings.sources import Instant

    return Instant(ts=1_763_800_000.0 + n, values={"temp": 20.0 + n, "power": 1.0, "position": n})


def test_internal_records_drop_the_oldest(state_dir):
    journal = _writer(state_dir, "internal")
    for n in range(200):
        journal.write(_instant(n), received_at=time.time())
    health = journal.health()
    assert health["dropped"] > 0 and health["unwritten"] == 0
    assert health["bytes"] <= 6000
    assert health["records"] < 200


def test_restricted_records_are_refused_and_counted_never_dropped(state_dir):
    journal = _writer(state_dir, "restricted")
    for n in range(200):
        journal.write(_instant(n), received_at=time.time())
    health = journal.health()
    assert health["dropped"] == 0 and health["unwritten"] > 0
    assert health["records"] + health["unwritten"] == 200
    assert journal.read_all()[0].record.ts.startswith("2025-11-22")


def test_a_repeat_is_found_by_its_time_even_after_a_restart(state_dir):
    journal = _writer(state_dir, "internal", max_bytes=10**7)
    for n in range(10):
        journal.write(_instant(n), received_at=time.time())
    again = _writer(state_dir, "internal", max_bytes=10**7)
    for n in range(5, 15):
        again.write(_instant(n), received_at=time.time())
    assert again.health()["repeats"] == 5
    assert len(again.read_all()) == 15
    assert [r.envelope.seq for r in again.read_all()] == list(range(15))


def test_the_size_bound_comes_from_the_declaration(state_dir, declare):
    from axiom.extensions.builtins.data_platform.daq.journal import OverflowPolicy
    from axiom.extensions.builtins.readings.journal import ReadingsJournal

    internal = ReadingsJournal.for_connector(declare(max_journal_mb=3), state_dir=state_dir)
    assert internal.journal.max_bytes == 3 * 1024 * 1024
    assert internal.journal.policy is OverflowPolicy.DROP_OLDEST
    controlled = ReadingsJournal.for_connector(
        declare(name="meter-2", sensitivity="itar"), state_dir=state_dir
    )
    assert controlled.journal.policy is OverflowPolicy.BLOCK_PRODUCER
