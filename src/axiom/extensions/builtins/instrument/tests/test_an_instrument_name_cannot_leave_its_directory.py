# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""An instrument's name builds paths, so it is checked where the paths are built.

``<state>/<kind>/started/<name>``, ``<state>/<kind>/<events>/<name>/`` and the rest are
made from a name a person or an agent typed. A name with ``..`` or ``/`` in it would walk
out of the kind's directory, so the shared state and the shared event ledger refuse one
before they build a path, for every kind and every verb at once (ADR-275 D8).
"""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

BAD_NAMES = ["../x", "../../../x", "a/b", "..", ".", "", "x\n", "Meter", "-x", "/abs", "x" * 65]


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("name", ["a", "meter-1", "cam_2", "0", "x" * 64])
def test_a_plain_name_is_an_instrument_name(name: str) -> None:
    from axiom.extensions.builtins.instrument.shared.state import checked_name

    assert checked_name(name) == name


@pytest.mark.parametrize("name", BAD_NAMES)
def test_the_shared_state_builds_no_path_from_a_name_that_is_not_one(
    name: str, state_dir: Path
) -> None:
    from axiom.extensions.builtins.instrument.shared.state import (
        InstrumentState,
        InvalidInstrumentName,
        VerifyRecord,
    )

    state = InstrumentState("gauges")
    # What `../x` would reach from `<state>/gauges/started/`, and a file further out.
    inside = state_dir / "gauges" / "x"
    inside.parent.mkdir(parents=True)
    inside.write_text("kept", encoding="utf-8")
    outside = state_dir / "x"
    outside.write_text("kept", encoding="utf-8")
    before = _files(state_dir)

    record = VerifyRecord(ok=True, at="2026-11-22T10:00:00+00:00")
    calls = [
        lambda: state.claim_item(name, state_dir),
        lambda: state.claim_path(name, state_dir),
        lambda: state.claim_holder(name, state_dir),
        lambda: state.release_claim(name, state_dir),
        lambda: state.started_marker(name, state_dir),
        lambda: state.mark_started(name, state_dir),
        lambda: state.clear_started(name, state_dir),
        lambda: state.is_started(name, state_dir),
        lambda: state.verify_record_path(name, state_dir),
        lambda: state.write_verify_record(name, record, state_dir),
        lambda: state.read_verify_record(name, state_dir),
        lambda: state.clear_verify_record(name, state_dir),
        lambda: state.live_path(name, state_dir),
        lambda: state.write_live(name, {"state": "running"}, state_dir),
        lambda: state.read_live(name, state_dir),
        lambda: state.clear_live(name, state_dir),
        lambda: state.write_standby(name, "copy-1", {"pid": 1}, state_dir),
        lambda: state.clear_standby(name, "copy-1", state_dir),
        lambda: state.read_standby(name, state_dir),
        lambda: state.reload_request_path(name, state_dir),
        lambda: state.request_reload(name, state_dir),
        lambda: state.read_reload_request(name, state_dir),
        lambda: state.clear_reload_request(name, state_dir),
        lambda: state.episodes_path(name, state_dir),
        lambda: state.read_open_episodes(name, state_dir),
        lambda: state.write_open_episodes(name, {"k": {"kind": "started"}}, state_dir),
        lambda: state.write_open_episodes(name, {}, state_dir),
        lambda: state.log_path(name, state_dir),
        lambda: state.clear_log(name, state_dir),
    ]
    for call in calls:
        with pytest.raises(InvalidInstrumentName):
            call()
    assert _files(state_dir) == before, "a refused name touches nothing"


@pytest.mark.parametrize("name", BAD_NAMES)
def test_the_shared_event_ledger_builds_no_path_from_a_name_that_is_not_one(
    name: str, state_dir: Path
) -> None:
    from axiom.extensions.builtins.instrument.shared.ledger import EventLedger
    from axiom.extensions.builtins.instrument.shared.state import InvalidInstrumentName

    ledger = EventLedger(kind="gauges", dirname="events", schema_id="gauges.event/1")
    with pytest.raises(InvalidInstrumentName):
        ledger.journal_dir(state_dir, name)
    if name:  # no name at all asks for every instrument's events
        with pytest.raises(InvalidInstrumentName):
            ledger.read(state_dir, stream=name)


def test_an_invalid_name_says_what_a_name_is() -> None:
    from axiom.extensions.builtins.instrument.shared.state import (
        InvalidInstrumentName,
        checked_name,
    )

    with pytest.raises(InvalidInstrumentName) as refused:
        checked_name("../x")
    assert isinstance(refused.value, ValueError)
    assert "'../x'" in str(refused.value) and "lowercase" in str(refused.value)


@pytest.mark.parametrize("verb", ["stop", "events", "status", "verify", "diagnose"])
def test_videos_verbs_refuse_a_name_that_leaves_the_directory(verb: str, state_dir: Path) -> None:
    """Video binds the shared state, so the one check covers its verbs too."""
    from axiom.extensions.builtins.video import skills
    from axiom.infra.skills import SkillContext, SkillRegistry

    registry = SkillRegistry()
    skills.bind(registry)
    ctx = SkillContext(
        registry=registry, state_dir=state_dir, logger=logging.getLogger("test.instrument")
    )
    # `started/../x` is `<state>/video/x`: what an unchecked `stop ../x` would delete.
    victim = state_dir / "video" / "x"
    victim.parent.mkdir(parents=True)
    victim.write_text("kept", encoding="utf-8")
    (state_dir / "video" / "started").mkdir()
    before = _files(state_dir / "video")

    result = registry.invoke(f"video.{verb}", {"name": "../x"}, ctx)

    assert result.ok is False
    if verb in ("stop", "events"):  # the others refuse earlier: nothing by that name is declared
        assert "not an instrument name" in " ".join(result.errors)
    assert _files(state_dir / "video") == before
