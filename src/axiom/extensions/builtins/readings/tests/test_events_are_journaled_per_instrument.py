# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A readings trigger emits video's ``TriggerEvent``, journaled per instrument (RDG-014).

Each instrument's events are a DAQ journal of their own, ``<state>/readings/events/<name>/``,
read by ``events``. An episode left open when capture stops is closed, with the reason.
"""

from __future__ import annotations

import pytest

from .sensor import until
from .triggers_fakes import Level, Made, catalog

pytestmark = pytest.mark.acceptance("RDG-014")


def test_events_go_to_the_instruments_own_journal_and_events_reads_them(
    state_dir, declare, sensor, supervise, call
):
    from axiom.extensions.builtins.data_platform.daq import DAQJournal
    from axiom.extensions.builtins.instrument.shared.events import TriggerEvent
    from axiom.extensions.builtins.instrument.shared.triggers import CLOSED_BY
    from axiom.extensions.builtins.readings import ledger
    from axiom.extensions.builtins.readings.runner import REASON_STOPPED

    sup = supervise(
        declare(triggers=({"name": "level", "channel": "position", "above": 3},)),
        catalog=catalog(level=Made(Level)),
    )
    assert until(lambda: ledger.read(state_dir, stream="meter-1"), timeout=15)
    sup.stop()

    root = state_dir / "readings" / "events" / "meter-1"
    tail = DAQJournal(root).tail()
    assert tail is not None
    assert tail.envelope.producer_id == "readings-meter-1"
    assert tail.envelope.feed == "readings.level"
    assert tail.envelope.model_ref == "level@0.1.0"
    assert tail.record.schema_id == "readings/trigger-event-v1"

    rows = call("readings.events", name="meter-1").value["events"]
    assert rows and all(TriggerEvent.from_dict(r) for r in rows)
    kinds = [r["kind"] for r in rows]
    assert kinds[0] == "started" and kinds[-1] == "ended", "stopping closes what was open"
    last = rows[-1]
    assert last["detail"]["closed_by"] == CLOSED_BY, "capture closed it, not the trigger"
    assert last["detail"]["reason"] == REASON_STOPPED == "capture stopped"
