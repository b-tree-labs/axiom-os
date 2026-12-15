# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``instrument readings start`` and ``stop``: mark an instrument, and bring its capture up or down.

Starting and stopping is every kind's (``instrument/shared/control``, ADR-275 D8); what
is readings' is the check before a start: the instrument is declared and has verified.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.instrument.shared.control import (
    DRAIN_S,
    START_WAIT_S,
    TERM_WAIT_S,
    CaptureControl,
)

from . import state as rs
from .boot import UNIT
from .connector import ConnectorNotFound, NotAReadingsConnector, add_hint, is_active, load
from .naming import command as _command
from .sources import ReadingsSourceError

CONTROL = CaptureControl(
    kind="readings", state=rs, boot=UNIT, error=ReadingsSourceError, name_flag="--instrument"
)


def spawn_capture(name: str, *, state_dir: Path) -> subprocess.Popen:
    """Start a detached capture process for ``name``, registered as ours."""
    return CONTROL.spawn_capture(name, state_dir=state_dir)


def start(
    name: str,
    *,
    state_dir: Path,
    wait_s: float = START_WAIT_S,
    spawn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """``{name, pid, state, already_running, via}``; raises ``ReadingsSourceError`` with a fix."""
    try:
        load(name, state_dir=state_dir)
    except (ConnectorNotFound, NotAReadingsConnector) as exc:
        raise ReadingsSourceError(
            str(exc), code="not-declared", fix=f"declare it with {add_hint(name)}"
        ) from None
    if not is_active(name, state_dir=state_dir):
        raise ReadingsSourceError(
            f"{name} has not passed a verify, so it is not active",
            code="not-verified",
            fix=f"run `{_command()} verify {name}`; if it fails, `{_command()} diagnose {name}` "
            "names the fix",
        )
    return CONTROL.start(name, state_dir=state_dir, wait_s=wait_s, spawn=spawn or spawn_capture)


def stop(name: str, *, state_dir: Path, wait_s: float = DRAIN_S) -> dict[str, Any]:
    """``{name, was_started, was_running, stopped, pid}``, and whether ``SIGTERM`` was sent."""
    return CONTROL.stop(name, state_dir=state_dir, wait_s=wait_s)


__all__ = ["CONTROL", "DRAIN_S", "START_WAIT_S", "TERM_WAIT_S", "spawn_capture", "start", "stop"]
