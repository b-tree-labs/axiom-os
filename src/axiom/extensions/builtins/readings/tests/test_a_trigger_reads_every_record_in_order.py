# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A trigger observes every journaled record of its instrument, in order (RDG-012).

It reads the journal through a cursor of its own, so a slow trigger delays nothing and
loses nothing, and a restart resumes at the record after the last one observed.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from .helpers import journaled
from .sensor import until
from .triggers_fakes import Made, Spy, catalog

pytestmark = pytest.mark.acceptance("RDG-012")


def test_a_trigger_sees_every_record_with_its_units_in_order(state_dir, declare, sensor, supervise):
    spies = Made(Spy)
    supervise(declare(triggers=({"name": "spy"},)), catalog=catalog(spy=spies))
    assert until(lambda: spies.built and len(spies.built[0].seen) >= 20)

    seen = spies.built[0].seen
    rows = {r.envelope.seq: r for r in journaled(state_dir)}
    assert [r.seq for r in seen] == list(range(seen[0].seq, seen[0].seq + len(seen)))
    first = seen[0]
    assert first.stream == "meter-1"
    assert first.ts == rows[first.seq].record.ts
    assert first.received_at == rows[first.seq].record.tags["received_at"]
    assert dict(first.values) == dict(rows[first.seq].record.values)
    assert dict(first.units) == {"temp": "degC", "power": "W", "position": "count"}


def test_a_slow_trigger_delays_nothing_and_a_restart_resumes_after_it(
    state_dir, declare, sensor, supervise
):
    slow = Made(Spy)
    connector = declare(triggers=({"name": "spy", "delay_s": 0.1},))
    first = supervise(connector, catalog=catalog(spy=slow))
    # Both, so that a journal that filled in one burst is not read before the trigger's first.
    assert until(lambda: len(journaled(state_dir)) >= 40 and slow.built and slow.built[0].seen)
    behind = len(slow.built[0].seen)
    assert 0 < behind < len(journaled(state_dir)) - 10, "the journal does not wait for it"
    first.stop()
    observed = [r.seq for r in slow.built[0].seen]

    fast = Made(Spy)
    supervise(declare(triggers=({"name": "spy"},)), catalog=catalog(spy=fast))
    assert until(lambda: fast.built and len(fast.built[0].seen) >= 60)
    resumed = [r.seq for r in fast.built[0].seen]
    assert resumed[0] == observed[-1] + 1, "it resumes at the next record"
    everything = observed + resumed
    assert everything == list(range(everything[0], everything[-1] + 1))


def test_the_first_time_a_trigger_starts_where_the_journal_ends(
    state_dir, declare, sensor, supervise
):
    plain = supervise(declare())
    assert until(lambda: len(journaled(state_dir)) >= 10)
    plain.stop()
    at = len(journaled(state_dir))

    spies = Made(Spy)
    supervise(declare(triggers=({"name": "spy"},)), catalog=catalog(spy=spies))
    assert until(lambda: spies.built and len(spies.built[0].seen) >= 5)
    assert spies.built[0].seen[0].seq >= at, "history before it was attached is not replayed"
    ts = [datetime.fromisoformat(r.ts) for r in spies.built[0].seen]
    assert ts == sorted(ts)
