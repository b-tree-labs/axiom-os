# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``diagnose`` climbs a ladder whose first failing rung names the exact fix (RDG-010).

declared → kind-registered → channel-map → credential → the source kind's rungs
(``tcp_struct``: host-resolves → port-accepts → record-arrives → time-is-epoch-seconds)
→ channels → verify. Every rung after the first failure is skipped. Diagnose writes
nothing.
"""

from __future__ import annotations

import pytest

from .helpers import source_params, write_map

pytestmark = pytest.mark.acceptance("RDG-010")

LADDER = [
    "declared",
    "kind-registered",
    "channel-map",
    "credential",
    "host-resolves",
    "port-accepts",
    "record-arrives",
    "time-is-epoch-seconds",
    "channels",
    "verify",
]


def _diagnose(call, name="meter-1"):
    result = call("readings.diagnose", name=name)
    return result.value


def _first_failure(ladder):
    return next(s for s in ladder["steps"] if s["ok"] is False)


def test_a_working_instrument_passes_every_rung(call, declare, state_dir):
    declare()
    ladder = _diagnose(call)
    assert ladder["ok"], ladder
    assert [s["step"] for s in ladder["steps"]] == LADDER
    assert not (state_dir / "readings" / "verify").exists(), "diagnose writes nothing"


def test_an_undeclared_instrument_says_how_to_declare_it(call, state_dir):
    ladder = _diagnose(call, "meter-9")
    failed = _first_failure(ladder)
    assert failed["step"] == "declared"
    assert "instrument readings add meter-9 --kind tcp_struct" in failed["fix"]
    assert all(s["ok"] is None for s in ladder["steps"][1:])


def test_an_unreadable_channel_map_is_named(call, declare, tmp_path):
    connector = declare()
    broken = tmp_path / "meter-v1.toml"
    broken.write_text("schema_ref = = 1\n", encoding="utf-8")
    assert connector.channel_map == str(broken)
    failed = _first_failure(_diagnose(call))
    assert failed["step"] == "channel-map" and str(broken) in failed["detail"]


def test_an_unreachable_sensor_is_named_with_its_address(call, declare, sensor):
    declare(source=source_params(sensor, port=9, connect_timeout_s=1))
    failed = _first_failure(_diagnose(call))
    assert failed["step"] == "port-accepts" and "127.0.0.1:9" in failed["detail"]


def test_a_silent_sensor_fails_at_its_first_record(call, declare, sensor):
    declare(source=source_params(sensor, connect_timeout_s=1))
    sensor.pause()
    try:
        failed = _first_failure(_diagnose(call))
    finally:
        sensor.resume()
    assert failed["step"] == "record-arrives" and failed["fix"]


def test_a_time_that_is_not_seconds_since_the_epoch_is_named(call, declare, sensor):
    declare(source=source_params(sensor, fields=["temp", "ts", "power", "position"]))
    failed = _first_failure(_diagnose(call))
    assert failed["step"] == "time-is-epoch-seconds" and "seconds since the epoch" in failed["fix"]


def test_channels_that_do_not_match_the_map_are_named(call, declare, tmp_path):
    connector = declare()
    write_map(tmp_path / "meter-v1.toml", {"temp": "degC", "power": "W", "flow": "L/s"})
    assert connector.channel_map == str(tmp_path / "meter-v1.toml")
    failed = _first_failure(_diagnose(call))
    assert failed["step"] == "channels"
    assert "position" in failed["detail"] and "flow" in failed["detail"]
