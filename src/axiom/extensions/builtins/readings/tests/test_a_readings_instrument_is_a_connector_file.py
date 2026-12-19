# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A readings instrument is a connector of kind ``readings`` (RDG-001, spec-readings §Connector).

One file per instrument, in the directory every connector lives in. It names a
registered source kind and its settings, and the site's channel map. A declaration
that could never work is refused, with the fix, before anything is contacted.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

from .helpers import source_params

pytestmark = pytest.mark.acceptance("RDG-001")


def test_a_declaration_round_trips_through_its_file(state_dir, sensor, channel_map):
    from axiom.extensions.builtins.readings.connector import (
        ReadingsConnector,
        connector_path,
        list_connectors,
        load,
        save,
    )

    declared = ReadingsConnector(
        name="meter-1",
        source=source_params(sensor),
        channel_map=str(channel_map),
        sensitivity="restricted",
        max_journal_mb=64,
        triggers=({"name": "level", "severity": "warning"},),
    )
    path = save(declared, state_dir=state_dir)

    assert path == connector_path("meter-1", state_dir=state_dir)
    assert path.parent == state_dir / "plinth" / "connectors"
    written = tomllib.loads(path.read_text(encoding="utf-8"))["connector"]
    assert written["kind"] == "readings"
    assert written["params"]["channel_map"] == str(channel_map)
    assert written["params"]["source"]["kind"] == "tcp_struct"
    assert written["params"]["source"]["fields"] == ["ts", "temp", "power", "position"]
    assert load("meter-1", state_dir=state_dir) == declared
    assert [c.name for c in list_connectors(state_dir=state_dir)] == ["meter-1"]


def test_a_video_source_is_not_a_readings_instrument(state_dir):
    from axiom.extensions.builtins.readings.connector import (
        NotAReadingsConnector,
        connector_path,
        list_connectors,
        load,
    )

    path = connector_path("cam-1", state_dir=state_dir)
    path.parent.mkdir(parents=True)
    path.write_text('[connector]\nname = "cam-1"\nkind = "video"\n', encoding="utf-8")
    with pytest.raises(NotAReadingsConnector):
        load("cam-1", state_dir=state_dir)
    assert list_connectors(state_dir=state_dir) == []


@pytest.mark.parametrize(
    ("change", "says", "fix"),
    [
        ({"name": "Meter 1"}, "name", "meter-1"),
        ({"channel_map": ""}, "channel_map", "channel map"),
        ({"channel_map": "relative/map.toml"}, "absolute", "absolute path"),
        ({"channel_map": "/nowhere/map.toml"}, "/nowhere/map.toml", "/nowhere/map.toml"),
        ({"sensitivity": "secret"}, "sensitivity", "internal"),
        ({"max_journal_mb": 0}, "max_journal_mb", "1024"),
        ({"source": {"kind": "carrier-pigeon"}}, "carrier-pigeon", "tcp_struct"),
        ({"credential_ref": "hunter2"}, "credential_ref", "vault"),
    ],
)
def test_a_declaration_that_could_never_work_is_refused_with_its_fix(
    state_dir, sensor, channel_map, change, says, fix
):
    from axiom.extensions.builtins.readings.connector import ReadingsConnector, save
    from axiom.extensions.builtins.readings.sources import InvalidSourceConfig, UnknownSourceKind

    fields = {
        "name": "meter-1",
        "source": source_params(sensor),
        "channel_map": str(channel_map),
        **change,
    }
    with pytest.raises((InvalidSourceConfig, UnknownSourceKind)) as refused:
        save(ReadingsConnector(**fields), state_dir=state_dir)
    text = f"{refused.value} {getattr(refused.value, 'fix', '')}"
    assert says in text and fix in text
    assert not list(Path(state_dir).rglob("*.toml")), "nothing is written"
