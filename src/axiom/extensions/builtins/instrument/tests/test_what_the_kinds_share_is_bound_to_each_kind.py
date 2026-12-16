# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""What the kinds share lives under ``instrument/shared/``, and each kind binds it to its
own names (ADR-275 D8, RDG-016, RDG-017; spec-instrument §What the kinds share).

Each module is bound here to a stand-in kind, ``gauges``: its files land under
``<state>/gauges/``, its fixes name ``acme instrument gauges``, and its trigger
discovery reads ``[[gauges_triggers]]`` and ``axiom.gauges_triggers`` alone. Video's
own tests are what show video still behaves as it did.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Protocol, runtime_checkable

import pytest

COMMAND = "acme instrument gauges"


class Refused(Exception):
    """The stand-in kind's error: a message, a code and a fix, as every kind's error is."""

    def __init__(self, message: str, *, code: str = "error", fix: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix


@runtime_checkable
class GaugeTrigger(Protocol):
    name: str
    version: str

    def observe(self, record: Any) -> Any: ...


def _bound():
    from axiom.extensions.builtins.instrument.shared.boot import BootUnit
    from axiom.extensions.builtins.instrument.shared.control import CaptureControl
    from axiom.extensions.builtins.instrument.shared.state import InstrumentState

    state = InstrumentState("gauges")
    unit = BootUnit(
        kind="gauges",
        service_module="consumer_pkg.capture",
        naming_env="ACME_GAUGES_CLI",
        carried_env=(),
        state=state,
        cli_name=lambda: "acme",
        command=lambda: COMMAND,
        error=Refused,
    )
    control = CaptureControl(
        kind="gauges", state=state, boot=unit, error=Refused, name_flag="--meter"
    )
    return state, unit, control


@pytest.mark.acceptance("RDG-016")
def test_an_instruments_state_files_sit_under_its_kinds_directory(state_dir: Path) -> None:
    from axiom.extensions.builtins.instrument.shared.state import VerifyRecord
    from axiom.infra import pending_claim

    state, _, _ = _bound()
    state.mark_started("meter-1", state_dir)
    state.write_verify_record(
        "meter-1",
        VerifyRecord(ok=True, at="2026-11-22T10:00:00+00:00", report={"records": 3}),
        state_dir,
    )
    state.write_live("meter-1", {"state": "running", "pid": os.getpid()}, state_dir)
    request = state.request_reload("meter-1", state_dir)
    state.write_open_episodes("meter-1", {"meter-1:level@0.1.0:a": {"kind": "started"}}, state_dir)
    item = state.claim_item("meter-1", state_dir)
    item.parent.mkdir(parents=True, exist_ok=True)  # as a supervisor does before it claims
    claim = pending_claim.claim(item, stale_after_s=30.0)
    assert claim is not None

    assert state.is_started("meter-1", state_dir)
    assert state.started_names(state_dir) == ["meter-1"]
    assert state.read_verify_record("meter-1", state_dir).report == {"records": 3}
    assert state.read_live("meter-1", state_dir)["state"] == "running"
    assert state.read_reload_request("meter-1", state_dir) == request
    assert list(state.read_open_episodes("meter-1", state_dir)) == ["meter-1:level@0.1.0:a"]
    holder = state.claim_holder("meter-1", state_dir)
    assert holder is not None and holder["alive"] and holder["pid"] == os.getpid()

    root = state_dir / "gauges"
    written = [p for p in state_dir.rglob("*") if p.is_file()]
    assert written and all(root in p.parents for p in written)
    assert {p.relative_to(root).parts[0] for p in written} >= {
        "started",
        "verify",
        "live",
        "reload",
        "episodes",
        "claims",
    }
    claim.release()
    state.clear_started("meter-1", state_dir)
    assert state.started_names(state_dir) == []


@pytest.mark.acceptance("RDG-016")
def test_trigger_discovery_reads_its_kinds_block_and_group_alone(tmp_path: Path) -> None:
    from axiom.extensions.builtins.instrument.shared.triggers import (
        TriggerFamily,
        UnknownTrigger,
        discover_triggers,
    )

    builtins = tmp_path / "axiom" / "extensions" / "builtins"
    meters = builtins / "meters"
    meters.mkdir(parents=True)
    (meters / "axiom-extension.toml").write_text(
        '[extension]\nname = "meters"\n\n'
        '[[gauges_triggers]]\nname = "level"\nfactory = "consumer_pkg.level:LevelTrigger"\n\n'
        '[[video_triggers]]\nname = "glow"\nfactory = "consumer_pkg.glow:GlowTrigger"\n',
        encoding="utf-8",
    )
    family = TriggerFamily(
        kind="gauges",
        manifest_block="gauges_triggers",
        entry_point_group="axiom.gauges_triggers",
        protocol=GaugeTrigger,
        command=lambda: COMMAND,
    )

    def entry_point(name: str, dist: str) -> SimpleNamespace:
        return SimpleNamespace(
            name=name, value=f"{dist.replace('-', '_')}.t:T", dist=SimpleNamespace(name=dist)
        )

    found = discover_triggers(
        family,
        extensions=[SimpleNamespace(name="meters", root=str(meters))],
        entry_points=[entry_point("crossing", "consumer-pkg"), entry_point("sneaky", "stranger")],
        allow=["consumer-pkg"],
        packages={},
        builtins=builtins.resolve(),
    )

    assert found.names() == ["crossing", "level"]
    assert found.entries["level"].origin == "builtin"
    assert [(r.name, "portfolio" in r.reason) for r in found.refused] == [("sneaky", True)]
    with pytest.raises(UnknownTrigger) as refused:
        found.entry("glow")
    assert f"`{COMMAND} list --triggers`" in refused.value.fix


@pytest.mark.acceptance("RDG-016")
def test_a_kinds_events_are_journaled_under_its_own_directory(state_dir: Path) -> None:
    from axiom.extensions.builtins.data_platform.daq import DAQJournal
    from axiom.extensions.builtins.instrument.shared.events import TriggerEvent, incident_key
    from axiom.extensions.builtins.instrument.shared.ledger import EventLedger

    ledger = EventLedger(kind="gauges", dirname="events", schema_id="gauges/trigger-event-v1")
    event = TriggerEvent(
        stream="meter-1",
        trigger="level@0.1.0",
        ts="2026-11-22T10:00:00+00:00",
        kind="occurred",
        incident_key=incident_key("meter-1", "level@0.1.0", "a"),
        detail={"channel": "temp"},
    )
    ledger.append(event, state_dir)

    root = state_dir / "gauges" / "events" / "meter-1"
    assert ledger.journal_dir(state_dir, "meter-1") == root
    assert (root / "segments").is_dir() and (root / "writer.lock").exists()
    journaled = DAQJournal(root).tail()
    assert journaled is not None
    assert journaled.envelope.producer_id == "gauges-meter-1"
    assert journaled.envelope.feed == "gauges.level"
    assert journaled.envelope.model_ref == "level@0.1.0"
    assert journaled.record.schema_id == "gauges/trigger-event-v1"
    assert ledger.read(state_dir) == [event.as_dict()]
    assert ledger.read(state_dir, stream="meter-1", since="2026-11-22T11:00:00+00:00") == []
    assert not (state_dir / "video").exists()


@pytest.mark.acceptance("RDG-016")
def test_a_kinds_capture_process_is_started_and_stopped_by_its_own_names(
    state_dir: Path,
) -> None:
    from axiom.infra import pending_claim

    state, unit, control = _bound()
    assert control.service_command(["meter-1"])[1:] == [
        "-m",
        "consumer_pkg.capture",
        "--meter",
        "meter-1",
    ]

    held: list[Any] = []

    class Spawned:
        pid = os.getpid()

        def poll(self) -> None:
            return None

    def spawn(name: str, *, state_dir: Path) -> Spawned:
        item = state.claim_item(name, state_dir)
        item.parent.mkdir(parents=True, exist_ok=True)
        held.append(pending_claim.claim(item, stale_after_s=30.0))
        return Spawned()

    started = control.start("meter-1", state_dir=state_dir, wait_s=2.0, spawn=spawn)
    assert started["via"] == "spawned" and started["pid"] == os.getpid()
    assert state.is_started("meter-1", state_dir)

    held.pop().release()
    stopped = control.stop("meter-1", state_dir=state_dir, wait_s=0.5)
    assert stopped["stopped"] and not state.is_started("meter-1", state_dir)

    spec = unit.service_definition(state_dir)
    assert spec["name"] == "gauges-capture"
    assert spec["args"] == ["-m", "consumer_pkg.capture", "--all"]
    assert spec["env"]["AXI_STATE_DIR"] == str(state_dir)
    assert spec["env"]["ACME_GAUGES_CLI"] == "acme"

    class NoManager:
        provider_name = "subprocess"

    with pytest.raises(Refused) as refused:
        unit.install(state_dir, make_manager=lambda **_: NoManager())
    assert refused.value.code == "no-service-manager"
    assert "consumer_pkg.capture --all" in refused.value.fix


@pytest.mark.acceptance("RDG-016")
def test_the_ladder_names_the_first_failing_rungs_fix() -> None:
    from axiom.extensions.builtins.instrument.shared.ladder import SKIPPED, Ladder

    ladder = Ladder()
    ladder.rung("declared", True, "declared")
    ladder.rung("reachable", False, "connection refused", "start the meter")
    ladder.rung("verify", True, "never run")
    ladder.skip("channels")
    result = ladder.result("meter-1")
    assert result["ok"] is False and result["fix"] == "start the meter"
    assert [s["ok"] for s in result["steps"]] == [True, False, None, None]
    assert result["steps"][2]["detail"] == SKIPPED


@pytest.mark.acceptance("RDG-016")
def test_the_back_off_doubles_to_its_cap() -> None:
    from axiom.extensions.builtins.instrument.shared.backoff import Backoff

    backoff = Backoff(base=1.0, cap=8.0, jitter=0.0, rng=lambda: 0.0)
    assert [backoff.next_delay() for _ in range(5)] == [1.0, 2.0, 4.0, 8.0, 8.0]
    backoff.reset()
    assert backoff.next_delay() == 1.0


@pytest.mark.acceptance("RDG-017")
def test_video_uses_the_shared_shape_and_keeps_its_names() -> None:
    from axiom.extensions.builtins.instrument.shared import events, ledger, state, triggers
    from axiom.extensions.builtins.video import boot as video_boot
    from axiom.extensions.builtins.video import capture as video_capture
    from axiom.extensions.builtins.video import ledger as video_ledger
    from axiom.extensions.builtins.video import state as video_state
    from axiom.extensions.builtins.video import triggers as video_triggers

    assert video_triggers.TriggerEvent is events.TriggerEvent
    assert video_triggers.incident_key is events.incident_key
    assert video_triggers.TriggerConfigError is triggers.TriggerConfigError
    assert video_triggers.TakesEvents is triggers.TakesEvents
    assert issubclass(video_triggers.BaseTrigger, triggers.BaseTrigger)
    assert issubclass(video_triggers.TriggerCatalog, triggers.TriggerCatalog)
    assert video_state.VerifyRecord is state.VerifyRecord
    assert video_ledger.parse_since is ledger.parse_since
    assert video_capture.Backoff.__module__.endswith("instrument.shared.backoff")
    for module, names in (
        (video_triggers, ("ENTRY_POINT_GROUP", "MANIFEST_BLOCK", "catalog", "discover_triggers")),
        (video_ledger, ("SCHEMA_ID", "SEGMENT_RECORDS", "append", "read", "journal_dir")),
        (video_state, ("CLAIM_STALE_S", "claim_holder", "started_sources", "video_dir")),
        (video_boot, ("SERVICE_NAME", "install", "make_manager", "running_services")),
    ):
        assert all(hasattr(module, n) for n in names), module.__name__
