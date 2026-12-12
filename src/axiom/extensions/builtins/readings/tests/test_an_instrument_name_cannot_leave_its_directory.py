# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""No readings verb builds a path from a name that is not an instrument's (RDG-001, RDG-015).

A name typed on a command line, or sent by an agent, builds the instrument's paths:
its connector file, its started mark, its journals. ``add`` checked the name and the
other verbs did not, so ``stop ../x`` removed a file outside the state directory. Every
verb that takes a name now refuses one that is not a name, in one place, and touches
nothing. A connector file must also be named for the instrument it declares.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.acceptance("RDG-015")

VERBS = ["stop", "events", "status", "verify", "diagnose", "start", "revoke"]
BAD_NAMES = ["../x", "../../../x", "a/b", "..", "Meter", "-x", "x" * 65]


def _files(root: Path) -> dict[str, bytes]:
    """Every file under ``root`` but the audit trail, which records the refused call itself."""
    return {
        str(p.relative_to(root)): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file() and p.relative_to(root).parts[0] != "audit"
    }


@pytest.fixture
def victims(state_dir: Path, declare) -> Path:
    """Files a walked-out name would reach, beside a declared and started instrument."""
    from axiom.extensions.builtins.readings import state as rs
    from axiom.extensions.builtins.readings.connector import connector_path

    declare()
    rs.mark_started("meter-1", state_dir)
    connectors = connector_path("meter-1", state_dir=state_dir).parent
    for path in (
        state_dir / "readings" / "x",  # started/../x
        state_dir / "x",  # two more levels up
        connectors.parent / "x.toml",  # <connectors>/../x.toml
        state_dir / "readings" / "events" / "kept",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("kept", encoding="utf-8")
    return state_dir


@pytest.mark.parametrize("verb", VERBS)
@pytest.mark.parametrize("name", ["../x", "../../../x"])
def test_a_verb_refuses_a_name_that_walks_out_and_touches_nothing(
    verb: str, name: str, victims: Path, call
) -> None:
    before = _files(victims)

    result = call(f"readings.{verb}", name=name)

    assert result.ok is False
    assert result.errors and all("is not an instrument name" in e for e in result.errors)
    assert all("Fix:" in e for e in result.errors)
    assert _files(victims) == before, "a refused name touches nothing"


@pytest.mark.parametrize("verb", VERBS)
@pytest.mark.parametrize("name", BAD_NAMES)
def test_every_verb_that_takes_a_name_checks_it(verb: str, name: str, state_dir, call) -> None:
    result = call(f"readings.{verb}", name=name)

    assert result.ok is False and "is not an instrument name" in " ".join(result.errors)


@pytest.mark.parametrize("name", BAD_NAMES + ["", "x\n"])
def test_no_path_is_built_from_a_name_that_is_not_one(name: str, state_dir: Path) -> None:
    from axiom.extensions.builtins.instrument.shared.state import InvalidInstrumentName
    from axiom.extensions.builtins.readings import ledger
    from axiom.extensions.builtins.readings import state as rs
    from axiom.extensions.builtins.readings.connector import connector_path
    from axiom.extensions.builtins.readings.journal import journal_dir, read_all

    for build in (
        lambda: connector_path(name, state_dir=state_dir),
        lambda: journal_dir(state_dir, name),
        lambda: read_all(state_dir, name),
        lambda: ledger.journal_dir(state_dir, name),
        lambda: rs.clear_started(name, state_dir),
    ):
        with pytest.raises(InvalidInstrumentName):
            build()


def test_a_connector_file_is_named_for_the_instrument_it_declares(state_dir, declare) -> None:
    from axiom.extensions.builtins.readings.connector import (
        connector_path,
        list_connectors,
        load,
    )
    from axiom.extensions.builtins.readings.sources import InvalidSourceConfig

    declare("meter-1")
    declared = connector_path("meter-1", state_dir=state_dir)
    # The same declaration under another file name: `meter-2.toml` says it is `meter-1`.
    other = declared.with_name("meter-2.toml")
    other.write_text(declared.read_text(encoding="utf-8"), encoding="utf-8")

    with pytest.raises(InvalidSourceConfig) as refused:
        load("meter-2", state_dir=state_dir)

    assert "meter-1" in str(refused.value) and "meter-2" in str(refused.value)
    assert refused.value.fix
    assert load("meter-1", state_dir=state_dir).name == "meter-1"
    assert [c.name for c in list_connectors(state_dir=state_dir)] == ["meter-1"]
