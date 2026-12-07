# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Turn the memory-store sync on and off through the platform scheduler (ADR-20261204-0239 D7).

No connector writes its own plist, lock or installer: this installs one schedule through the
``SchedulerBackend`` that ``axi schedule`` uses (launchd on macOS, a systemd timer or cron on
Linux, Windows tasks), so KEEL's unit inventory sees it like any other and one scheduler
owns every job.

The job runs ``axi connector sync run`` by its absolute path. An upgrade replaces what that
path runs, so the next run uses the new code without a reinstall; a moved or removed binary
is reported by :func:`check` and by the sync status (a run that stops arriving is overdue).
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

SCHEDULE_NAME = "memory-sync"
DEFAULT_INTERVAL_MINUTES = 15
SYNC_VERB = ("connector", "sync")
_ENABLE_HINT = "axi connector sync enable"


def _state_dir(state_dir: Path | str | None) -> Path:
    if state_dir is not None:
        return Path(state_dir)
    from axiom.infra.paths import get_user_state_dir

    return Path(get_user_state_dir()) / "connectors" / "memory-store"


def _config_path(state_dir: Path | str | None) -> Path:
    return _state_dir(state_dir) / "schedule.json"


def load_config(state_dir: Path | str | None = None) -> dict[str, Any]:
    try:
        return json.loads(_config_path(state_dir).read_text())
    except (OSError, ValueError):
        return {"enabled": False, "interval_minutes": DEFAULT_INTERVAL_MINUTES, "axi_binary": ""}


def _save_config(cfg: dict[str, Any], state_dir: Path | str | None) -> None:
    path = _config_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(cfg, indent=2, sort_keys=True) + "\n")


def _default_backend() -> tuple[Any, Any]:
    from axiom.cli.scheduling.cron import CronBackend
    from axiom.cli.scheduling.detect import detect_backend
    from axiom.cli.scheduling.launchd import LaunchdBackend
    from axiom.cli.scheduling.local import LocalRunner
    from axiom.cli.scheduling.systemd import SystemdTimerBackend
    from axiom.cli.scheduling.wintasks import WindowsTaskSchedulerBackend

    runner = LocalRunner()
    backends = {
        "launchd": LaunchdBackend, "systemd": SystemdTimerBackend,
        "cron": CronBackend, "wintasks": WindowsTaskSchedulerBackend,
    }
    return backends[detect_backend(runner)](), runner


def _axi_binary(explicit: str | None) -> str:
    return explicit or shutil.which("axi") or str(Path(sys.executable).parent / "axi")


def _first_run(axi_binary: str) -> None:
    """Start one sync now, detached, so a fresh install is not silent for a whole interval."""
    subprocess.Popen(  # noqa: S603
        [axi_binary, *SYNC_VERB, "run"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def enable(
    *,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    axi_binary: str | None = None,
    state_dir: Path | str | None = None,
    backend: Any = None,
    runner: Any = None,
    probe: Callable[..., tuple[bool, str]] | None = None,
    record: Callable[..., Any] | None = None,
    run_now: bool = True,
    first_run: Callable[[str], None] = _first_run,
) -> dict[str, Any]:
    """Install the schedule. Idempotent: running it again replaces the schedule and rebinds to
    the current ``axi``. Raises ``ValueError``, writing nothing, when that ``axi`` cannot run
    the sync (a job that can only fail is worse than no job)."""
    from axiom.infra import runtime_record

    probe = probe or runtime_record.probe_verb
    record = record or runtime_record.record_runtime
    axi = _axi_binary(axi_binary)
    ok, why = probe(axi, SYNC_VERB)
    if not ok:
        raise ValueError(
            f"refusing to turn sync on: the runtime at {axi} cannot run "
            f"`axi {' '.join(SYNC_VERB)}` ({why})."
        )
    if backend is None:
        backend, runner = _default_backend()
    minutes = max(1, int(interval_minutes))
    log = _state_dir(state_dir) / "logs" / "sync.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    command = f"{shlex.quote(axi)} {' '.join(SYNC_VERB)} run >> {shlex.quote(str(log))} 2>&1"
    backend.install(
        runner=runner, schedule_name=SCHEDULE_NAME, cron=f"*/{minutes} * * * *", command=command
    )
    cfg = {
        "enabled": True, "interval_minutes": minutes, "axi_binary": axi,
        "backend": getattr(backend, "name", ""),
    }
    _save_config(cfg, state_dir)
    try:
        record(f"com.axiom.schedule.{SCHEDULE_NAME}", axi)
    except Exception:  # noqa: BLE001 - advisory: KEEL still sees the schedule itself
        pass
    if run_now:
        try:
            first_run(axi)
        except Exception:  # noqa: BLE001 - the schedule will run it
            pass
    return {"action": "enabled", **cfg}


def disable(
    *,
    state_dir: Path | str | None = None,
    backend: Any = None,
    runner: Any = None,
    forget: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    from axiom.infra import runtime_record

    forget = forget or runtime_record.forget_runtime
    if backend is None:
        backend, runner = _default_backend()
    backend.uninstall(runner=runner, schedule_name=SCHEDULE_NAME)
    cfg = load_config(state_dir)
    cfg["enabled"] = False
    _save_config(cfg, state_dir)
    try:
        forget(f"com.axiom.schedule.{SCHEDULE_NAME}")
    except Exception:  # noqa: BLE001
        pass
    return {"action": "disabled"}


def check(*, state_dir: Path | str | None = None) -> dict[str, str]:
    """``off``, ``ok`` or ``broken`` with a sentence a person can act on."""
    cfg = load_config(state_dir)
    if not cfg.get("enabled"):
        return {"state": "off", "detail": f"Memory sync is off. Turn it on with: {_ENABLE_HINT}"}
    binary = cfg.get("axi_binary") or ""
    if not binary or not Path(binary).exists():
        return {
            "state": "broken",
            "detail": f"The scheduled job points at {binary or 'nothing'}, which no longer "
            f"exists (an upgrade or reinstall moved it). Fix with: {_ENABLE_HINT}",
        }
    if cfg.get("backend") == "launchd":
        plist = Path.home() / "Library" / "LaunchAgents" / f"com.axiom.schedule.{SCHEDULE_NAME}.plist"
        if not plist.exists():
            return {
                "state": "broken",
                "detail": f"The schedule file is missing. Fix with: {_ENABLE_HINT}",
            }
    return {
        "state": "ok",
        "detail": f"Runs every {cfg.get('interval_minutes', DEFAULT_INTERVAL_MINUTES)} minutes.",
    }


__all__ = [
    "DEFAULT_INTERVAL_MINUTES",
    "SCHEDULE_NAME",
    "check",
    "disable",
    "enable",
    "load_config",
]
