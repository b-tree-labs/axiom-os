# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``instrument video start`` and ``instrument video stop``: mark a source, and bring its capture up or down.

``start`` marks the source started and, unless a live copy already holds its
claim, spawns a capture service for it (registered in the process registry,
detached, logging to ``<state>/video/logs/<name>.log``) and waits until that
process holds the claim. ``stop`` clears the mark: the holder notices within a
second, kills its decoder and releases the claim. Only if it has not let go
within the drain time, and it is a process ``start`` spawned for this source
alone, is it sent ``SIGTERM``.

Starting and stopping is every kind's (``instrument/shared/control``, ADR-275 D8);
what is video's is the check before a start: the source is declared and verified,
and ``ffmpeg`` and ``numpy`` are installed.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from axiom.extensions.builtins.instrument.shared.control import (
    DRAIN_S,
    START_WAIT_S,
    TERM_WAIT_S,
    CaptureControl,
)

from . import state as vs
from .boot import SERVICE_MODULE, UNIT
from .connector import ConnectorNotFound, NotAVideoConnector, is_active, load
from .ffmpeg import FFmpegTool, scrub
from .frame import EXTRA, numpy_available
from .naming import command as _command
from .sources import VideoSourceError

CONTROL = CaptureControl(
    kind="video", state=vs, boot=UNIT, error=VideoSourceError, name_flag="--source", scrub=scrub
)


def service_command(names: Sequence[str]) -> list[str]:
    """The capture service for exactly these sources (no credential is on it)."""
    return CONTROL.service_command(names)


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
    """``{name, pid, state, already_running, via}``; raises ``VideoSourceError`` with a fix.

    ``via`` says who captures it: ``already-held`` (a live copy had it), ``service`` (a
    running ``--all`` service picked it up) or ``spawned`` (a process started for it).
    """
    try:
        load(name, state_dir=state_dir)
    except (ConnectorNotFound, NotAVideoConnector) as exc:
        raise VideoSourceError(
            str(exc),
            code="not-declared",
            fix=f"declare it with `{_command()} add {name} --kind rtsp --url <rtsp://host/path>`",
        ) from None
    if not is_active(name, state_dir=state_dir):
        raise VideoSourceError(
            f"{name} has not produced a frame, so it is not active",
            code="not-verified",
            fix=f"run `{_command()} verify {name}`; if it fails, `{_command()} diagnose {name}` names the fix",
        )
    FFmpegTool.locate().require()
    if not numpy_available():
        raise VideoSourceError(
            "numpy is not installed", code="numpy-missing", fix=f"pip install '{EXTRA}'"
        )
    return CONTROL.start(name, state_dir=state_dir, wait_s=wait_s, spawn=spawn or spawn_capture)


def stop(name: str, *, state_dir: Path, wait_s: float = DRAIN_S) -> dict[str, Any]:
    """``{name, was_started, was_running, stopped, pid}``, and whether ``SIGTERM`` was sent."""
    outcome = CONTROL.stop(name, state_dir=state_dir, wait_s=wait_s)
    # The shared stop answers `terminated`; video's stop skill reads the older key.
    return {**outcome, "signalled": outcome["terminated"]}


__all__ = [
    "CONTROL",
    "DRAIN_S",
    "SERVICE_MODULE",
    "START_WAIT_S",
    "TERM_WAIT_S",
    "service_command",
    "spawn_capture",
    "start",
    "stop",
]
