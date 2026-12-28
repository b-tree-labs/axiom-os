# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The channels the source yields are exactly the channel map's (RDG-003, spec-readings §Channel map).

A channel the map does not declare, and one it declares that the source does not
yield, are each named with the fix, at ``add`` and at ``verify``. A map that does not
say what a channel is cannot be used at all.
"""

from __future__ import annotations

import pytest

from .helpers import write_map
from .sensor import FIELDS, FORMAT

pytestmark = pytest.mark.acceptance("RDG-003")


def _add(call, sensor, channel_map, name="meter-1"):
    return call(
        "readings.add",
        name=name,
        kind="tcp_struct",
        host=sensor.host,
        port=str(sensor.port),
        format=FORMAT,
        fields=",".join(FIELDS),
        time="ts",
        channel_map=str(channel_map),
    )


def test_add_names_a_channel_the_map_does_not_declare(call, sensor, tmp_path, state_dir):
    short = write_map(tmp_path / "short.toml", {"temp": "degC", "power": "W"})
    result = _add(call, sensor, short)
    assert not result.ok
    error = " ".join(result.errors)
    assert "position" in error and '[channel."position"]' in error and str(short) in error
    assert not (state_dir / "plinth" / "connectors" / "meter-1.toml").exists()


def test_add_names_a_channel_the_source_does_not_yield(call, sensor, tmp_path):
    extra = write_map(
        tmp_path / "extra.toml",
        {"temp": "degC", "power": "W", "position": "count", "flow": "L/s"},
    )
    result = _add(call, sensor, extra)
    assert not result.ok
    error = " ".join(result.errors)
    assert "flow" in error and "fields" in error


def test_verify_names_a_channel_the_map_lost_since_add(call, sensor, channel_map):
    assert _add(call, sensor, channel_map).ok
    write_map(channel_map, {"temp": "degC", "power": "W"})
    result = call("readings.verify", name="meter-1")
    assert not result.ok
    assert result.value["code"] == "channels"
    assert "position" in result.value["error"]


@pytest.mark.parametrize(
    ("text", "says"),
    [
        ('[channel."temp"]\nunit = "degC"\n', "schema_ref"),
        ('schema_ref = "x/y-v1"\n', "no channel"),
        ('schema_ref = "x/y-v1"\n[channel."temp"]\nrole = "t"\n', "unit"),
        ("schema_ref = = 1\n", "TOML"),
    ],
)
def test_a_map_that_cannot_say_what_a_channel_is_is_refused(tmp_path, text, says):
    from axiom.extensions.builtins.readings.channels import read_channel_map
    from axiom.extensions.builtins.readings.sources import InvalidSourceConfig

    path = tmp_path / "map.toml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(InvalidSourceConfig) as refused:
        read_channel_map(path)
    assert refused.value.code == "channel-map"
    assert says in str(refused.value) and str(path) in str(refused.value)


def test_a_map_gives_each_channel_its_unit_and_its_schema(channel_map):
    from axiom.extensions.builtins.readings.channels import read_channel_map

    found = read_channel_map(channel_map)
    assert found.schema_ref == "test/meter-v1"
    assert dict(found.units) == {"temp": "degC", "power": "W", "position": "count"}
