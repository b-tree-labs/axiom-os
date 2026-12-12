# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``start`` spawns the capture service, which journals the sensor; ``stop`` lets it go (RDG-005).

Through the skills, with a real capture process, against the stand-in sensor.
"""

from __future__ import annotations

import pytest

from .helpers import journaled
from .sensor import until

pytestmark = pytest.mark.acceptance("RDG-005")


def test_start_journals_in_a_capture_process_and_stop_releases_it(state_dir, declare, call):
    from axiom.extensions.builtins.readings import state as rs

    declare()
    assert call("readings.verify", name="meter-1").ok
    started = call("readings.start", name="meter-1")
    try:
        assert started.ok, started.errors
        assert started.value["via"] == "spawned"
        assert until(lambda: len(journaled(state_dir)) >= 10, timeout=20)
        row = call("readings.status", name="meter-1").value["instruments"][0]
        assert row["state"] == "running" and row["health"] == "ready"
        assert row["pid"] == started.value["pid"]
    finally:
        stopped = call("readings.stop", name="meter-1")
    assert stopped.ok, stopped.errors
    assert until(
        lambda: (
            rs.claim_holder("meter-1", state_dir) is None
            or not rs.claim_holder("meter-1", state_dir)["alive"]
        )
    )
