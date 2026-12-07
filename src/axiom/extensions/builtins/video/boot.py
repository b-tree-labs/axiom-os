# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Capture that comes back after a reboot: ``capture --all`` as a unit the OS starts.

A started source is a durable mark (``<state>/video/started/<name>``), and a
capture service in ``--all`` mode follows the marks. Registered with the
platform's service manager (``axiom.infra.services``: a systemd user unit,
launchd, or Task Scheduler) and pinned to this state directory, it picks every
started source back up after a reboot. Nothing else here persists a process.

A running ``--all`` service advertises itself in ``<state>/video/services/<pid>.json``
(with its process start time, so a reused pid is not mistaken for it), and
``instrument video start`` hands it the source instead of spawning a process of its own.

The unit is every kind's (``instrument/shared/boot``, ADR-275 D8), bound here to
video's service, environment and command.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from axiom.extensions.builtins.instrument.shared import boot as _shared
from axiom.extensions.builtins.instrument.shared.boot import NOT_PERSISTENT

from . import state as _state
from .naming import ENV as NAMING_ENV
from .naming import command as _command
from .sources import VideoSourceError

#: The unit's name (``neut-video-capture.service`` under systemd).
SERVICE_NAME = "video-capture"

#: Environment the unit carries over from the installing shell, beyond the state directory.
#: Named, never copied wholesale: a shell's environment holds credentials.
CARRIED_ENV = (
    "AXIOM_VIDEO_FFMPEG",
    "AXIOM_VIDEO_FFPROBE",
    "AXIOM_FOREIGN_SECRETS_BACKEND",
    "AXIOM_MODE",
)

#: The module the unit runs.
SERVICE_MODULE = "axiom.extensions.builtins.video.services.capture"


def _cli() -> str:
    from axiom.extensions.builtins.video.naming import cli_name

    return cli_name()


UNIT = _shared.BootUnit(
    kind="video",
    service_module=SERVICE_MODULE,
    naming_env=NAMING_ENV,
    carried_env=CARRIED_ENV,
    state=_state,
    cli_name=_cli,
    command=_command,
    error=VideoSourceError,
)


def service_definition(state_dir: Path) -> dict[str, Any]:
    """``{name, binary, args, env, interval_secs}`` for the unit."""
    return UNIT.service_definition(state_dir)


def make_manager(*, state_dir: Path, name: str = SERVICE_NAME) -> Any:
    """The platform ``ServiceManager`` for the unit."""
    return UNIT.make_manager(state_dir=state_dir, name=name)


linger_enabled = _shared.linger_enabled


def install(state_dir: Path, *, name: str = SERVICE_NAME) -> dict[str, Any]:
    """Register and start the unit. ``{installed, started, provider, survives_reboot, fix}``.

    Raises ``VideoSourceError`` (with a fix) where no provider survives a reboot or
    registration fails.
    """
    # The module's own names, read now, so a test can stand in for either.
    return UNIT.install(state_dir, name=name, make_manager=make_manager, linger=linger_enabled)


def uninstall(state_dir: Path, *, name: str = SERVICE_NAME) -> dict[str, Any]:
    """Stop and remove the unit; the started marks stay."""
    return UNIT.uninstall(state_dir, name=name, make_manager=make_manager)


def service_status(state_dir: Path, *, name: str = SERVICE_NAME) -> dict[str, Any]:
    """``{installed, provider, state, running, note}``; ``running`` lists advertised --all services."""
    return UNIT.service_status(state_dir, name=name, make_manager=make_manager)


def advertise(state_dir: Path, *, mode: str) -> Path:
    """Say this process is a capture service capturing every started source."""
    return UNIT.advertise(state_dir, mode=mode)


def withdraw(state_dir: Path) -> None:
    UNIT.withdraw(state_dir)


def running_services(state_dir: Path) -> list[dict[str, Any]]:
    """The advertised services whose process is still the one that advertised."""
    return UNIT.running_services(state_dir)


__all__ = [
    "CARRIED_ENV",
    "NOT_PERSISTENT",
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
