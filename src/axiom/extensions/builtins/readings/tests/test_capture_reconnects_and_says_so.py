# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A lost session reconnects with backoff, and status says what happened (RDG-007).

The sensor drops its readers, stalls, and cuts a record short. Capture comes back each
time, the journal goes on, and ``status`` counts the reconnects and the part dropped.
No output names a credential.
"""

from __future__ import annotations

import json

import pytest

from .helpers import journaled
from .sensor import until

pytestmark = pytest.mark.acceptance("RDG-007")


@pytest.fixture
def quick_backoff(monkeypatch):
    from axiom.extensions.builtins.readings import capture

    monkeypatch.setattr(capture, "STALL_S", 0.3)
    monkeypatch.setattr(capture, "FIRST_RECORD_GRACE_S", 0.3)
    monkeypatch.setattr(capture, "BACKOFF_BASE_S", 0.05)


def test_a_dropped_session_comes_back_and_the_journal_goes_on(
    state_dir, declare, sensor, supervise, quick_backoff
):
    sup = supervise(declare())
    assert until(lambda: len(journaled(state_dir)) >= 5)
    sensor.drop_readers()
    before = len(journaled(state_dir))
    assert until(lambda: sup.counters["reconnects"] >= 1)
    assert until(lambda: len(journaled(state_dir)) >= before + 5)
    rows = journaled(state_dir)
    assert [r.envelope.seq for r in rows] == list(range(len(rows)))


def test_a_stalled_sensor_is_reconnected_and_status_says_why(
    state_dir, declare, sensor, supervise, quick_backoff, call
):
    sup = supervise(declare())
    assert until(lambda: len(journaled(state_dir)) >= 3)
    sensor.pause()
    assert until(lambda: sup.counters["reconnects"] >= 1)
    sensor.resume()
    assert until(lambda: sup.state.value == "running")
    row = call("readings.status", name="meter-1").value["instruments"][0]
    assert row["reconnects"] >= 1
    assert row["last_record_age_s"] is not None and row["last_record_age_s"] < 5


def test_a_record_cut_short_is_counted(state_dir, declare, sensor, supervise, quick_backoff):
    sup = supervise(declare())
    assert until(lambda: len(journaled(state_dir)) >= 3)
    sensor.half_next()
    assert until(lambda: sup.counters["partial"] == 1)
    assert until(lambda: sup.state.value == "running")


def test_status_never_names_a_credential(state_dir, declare, sensor, call, monkeypatch):
    monkeypatch.setenv("READINGS_TEST_LOGIN", "viewer:pw-not-for-output")
    declare(credential_ref="env://READINGS_TEST_LOGIN")
    shown = json.dumps(call("readings.status").value)
    assert "pw-not-for-output" not in shown
    assert "env://READINGS_TEST_LOGIN" in shown
