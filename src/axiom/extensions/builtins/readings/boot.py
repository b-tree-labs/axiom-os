# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Capture that comes back after a reboot: ``capture --all`` as the unit ``readings-capture``.

A started instrument is a durable mark (``<state>/readings/started/<name>``), and a
capture service in ``--all`` mode follows the marks. Registered with the platform's
service manager and pinned to this state directory, it picks every started instrument
back up after a reboot. A running ``--all`` service advertises itself in
``<state>/readings/services/<pid>.json``, and ``start`` hands it the instrument.

The unit is every kind's (``instrument/shared/boot``, ADR-275 D8), bound here to readings.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom.extensions.builtins.instrument.shared import boot as _shared

from . import state as _state
from .naming import ENV as NAMING_ENV
from .naming import cli_name as _cli
from .naming import command as _command
from .sources import ReadingsSourceError

#: The unit's name (``neut-readings-capture.service`` under systemd).
SERVICE_NAME = "readings-capture"
#: The module the unit runs.
SERVICE_MODULE = "axiom.extensions.builtins.readings.services.capture"
#: Environment the unit carries over from the installing shell, beyond the state directory.
#: Named, never copied wholesale: a shell's environment holds credentials.
CARRIED_ENV = ("AXIOM_FOREIGN_SECRETS_BACKEND", "AXIOM_MODE")

UNIT = _shared.BootUnit(
    kind="readings",
    service_module=SERVICE_MODULE,
    naming_env=NAMING_ENV,
    carried_env=CARRIED_ENV,
    state=_state,
    cli_name=_cli,
    command=_command,
    error=ReadingsSourceError,
)

linger_enabled = _shared.linger_enabled


def service_definition(state_dir: Path) -> dict[str, Any]:
    return UNIT.service_definition(state_dir)


def make_manager(*, state_dir: Path, name: str = SERVICE_NAME) -> Any:
    return UNIT.make_manager(state_dir=state_dir, name=name)


def install(state_dir: Path, *, name: str = SERVICE_NAME) -> dict[str, Any]:
    """Register and start the unit; raises ``ReadingsSourceError`` with a fix."""
    return UNIT.install(state_dir, name=name, make_manager=make_manager, linger=linger_enabled)


def uninstall(state_dir: Path, *, name: str = SERVICE_NAME) -> dict[str, Any]:
    return UNIT.uninstall(state_dir, name=name, make_manager=make_manager)


def service_status(state_dir: Path, *, name: str = SERVICE_NAME) -> dict[str, Any]:
    return UNIT.service_status(state_dir, name=name, make_manager=make_manager)


def advertise(state_dir: Path, *, mode: str) -> Path:
    return UNIT.advertise(state_dir, mode=mode)


def withdraw(state_dir: Path) -> None:
    UNIT.withdraw(state_dir)


def running_services(state_dir: Path) -> list[dict[str, Any]]:
    return UNIT.running_services(state_dir)


__all__ = [
    "CARRIED_ENV",
    "SERVICE_MODULE",
    "SERVICE_NAME",
    "UNIT",
    "advertise",
    "install",
    "linger_enabled",
    "make_manager",
    "running_services",
    "service_definition",
    "service_status",
    "uninstall",
    "withdraw",
]
