# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``install`` brings capture back after a reboot; ``revoke`` removes an instrument and
keeps its journals (RDG-011)."""

from __future__ import annotations

import pytest

from .helpers import journaled
from .sensor import until

pytestmark = pytest.mark.acceptance("RDG-011")


class FakeManager:
    provider_name = "systemd"

    def __init__(self) -> None:
        self.calls: list[str] = []

    def install(self) -> bool:
        self.calls.append("install")
        return True

    def start(self) -> bool:
        self.calls.append("start")
        return True

    def stop(self) -> bool:
        self.calls.append("stop")
        return True

    def uninstall(self) -> bool:
        self.calls.append("uninstall")
        return True


def test_install_registers_readings_capture_pinned_to_this_state_directory(
    call, state_dir, monkeypatch
):
    from axiom.extensions.builtins.readings import boot

    made = FakeManager()
    seen: dict = {}

    def factory(**kwargs):
        seen.update(kwargs)
        return made

    monkeypatch.setattr(boot, "make_manager", factory)
    monkeypatch.setattr(boot, "linger_enabled", lambda: True)

    result = call("readings.install")
    assert result.ok, result.errors
    assert result.value["name"] == "readings-capture" and made.calls == ["install", "start"]
    spec = boot.service_definition(state_dir)
    assert spec["args"] == ["-m", "axiom.extensions.builtins.readings.services.capture", "--all"]
    assert spec["env"]["AXI_STATE_DIR"] == str(state_dir)
    assert "AXIOM_READINGS_CLI" in spec["env"]

    result = call("readings.uninstall")
    assert result.ok and made.calls[-2:] == ["stop", "uninstall"]


def test_revoke_removes_the_declaration_and_keeps_both_journals(
    call, state_dir, declare, supervise
):
    from axiom.extensions.builtins.readings import ledger
    from axiom.extensions.builtins.readings import state as rs
    from axiom.extensions.builtins.readings.connector import connector_path, verify
    from axiom.extensions.builtins.readings.journal import journal_dir

    connector = declare()
    assert verify("meter-1", state_dir=state_dir).ok
    sup = supervise(connector)
    assert until(lambda: len(journaled(state_dir)) >= 3)
    sup.stop()

    result = call("readings.revoke", name="meter-1")
    assert result.ok, result.errors
    assert not connector_path("meter-1", state_dir=state_dir).exists()
    assert rs.read_verify_record("meter-1", state_dir) is None
    assert rs.read_live("meter-1", state_dir) is None
    assert journal_dir(state_dir, "meter-1").is_dir() and len(journaled(state_dir)) >= 3
    assert ledger.journal_dir(state_dir, "meter-1").parent == state_dir / "readings" / "events"
