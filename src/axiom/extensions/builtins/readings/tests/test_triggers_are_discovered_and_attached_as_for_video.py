# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Readings triggers are discovered, gated and attached as video's are (RDG-013).

``[[readings_triggers]]`` and ``axiom.readings_triggers`` behind the portfolio gate,
attachment in the connector file, ``on`` for another attachment's events, a declared
sensitivity, and ``connector reload`` to apply a change.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from .helpers import journaled
from .sensor import until
from .triggers_fakes import Level, Made, Spy, catalog

pytestmark = pytest.mark.acceptance("RDG-013")


def test_discovery_reads_the_readings_block_and_group_behind_the_gate(tmp_path):
    from axiom.extensions.builtins.readings import triggers as rt

    ext = tmp_path / "meters"
    ext.mkdir()
    (ext / "axiom-extension.toml").write_text(
        '[extension]\nname = "meters"\n\n'
        '[[readings_triggers]]\nname = "level"\nfactory = "meters.level:Level"\n',
        encoding="utf-8",
    )
    found = rt.discover_triggers(
        extensions=[SimpleNamespace(name="meters", root=str(ext))],
        entry_points=[
            SimpleNamespace(name="crossing", value="pkg.c:C", dist=SimpleNamespace(name="member")),
            SimpleNamespace(name="sneaky", value="evil.s:S", dist=SimpleNamespace(name="other")),
        ],
        allow=["member"],
        packages={},
    )
    assert found.names() == ["crossing"]
    assert sorted(r.name for r in found.refused) == ["level", "sneaky"]
    assert rt.ENTRY_POINT_GROUP == "axiom.readings_triggers"
    assert rt.MANIFEST_BLOCK == "readings_triggers"


def test_a_trigger_on_another_takes_its_events_and_writes_with_its_own_class(
    state_dir, declare, sensor, supervise
):
    from axiom.extensions.builtins.readings import ledger

    spies = Made(Spy)
    connector = declare(
        triggers=(
            {"name": "level", "channel": "position", "above": 3},
            {"name": "spy", "on": ["level:started"]},
        )
    )
    supervise(connector, catalog=catalog(level=Made(Level), spy=spies))
    assert until(lambda: spies.built and spies.built[0].events, timeout=15)
    given = spies.built[0].events[0]
    assert given.kind == "started" and given.trigger == "level@0.1.0"
    rows = ledger.read(state_dir, stream="meter-1")
    assert rows and rows[0]["sensitivity"] == "restricted"
    assert rows[0]["incident_key"].startswith("meter-1:level@0.1.0:")


def test_an_attachment_that_names_a_recipient_is_refused(state_dir, declare, supervise):
    from axiom.extensions.builtins.readings.runner import check_attachments

    errors = check_attachments([{"name": "spy", "notify": "ops"}], catalog(spy=Made(Spy)))
    assert errors and "recipient" in errors[0]


def test_reload_applies_a_changed_attachment_to_the_running_capture(
    state_dir, declare, sensor, supervise, call
):
    from axiom.extensions.builtins.readings import state as rs
    from axiom.extensions.builtins.readings.reload import reload_instruments

    spies = Made(Spy)
    cat = catalog(spy=spies)
    connector = declare()
    supervise(connector, catalog=cat)
    assert until(lambda: len(journaled(state_dir)) >= 3)
    declare(triggers=({"name": "spy"},))

    rows = reload_instruments(state_dir, "meter-1", catalog=cat)
    assert rows[0]["applied"] == "running", rows
    # Reload builds each attachment once to check it; the running one is the last built.
    assert until(lambda: spies.built and len(spies.built[-1].seen) >= 3)
    names = [t["name"] for t in (rs.read_live("meter-1", state_dir) or {}).get("triggers", [])]
    assert names == ["spy"]
