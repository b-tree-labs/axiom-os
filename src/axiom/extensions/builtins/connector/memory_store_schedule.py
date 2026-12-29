# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Turn the memory-store sync on and off; it runs on the platform scheduler (ADR-20261204-0239 D7).

The sync used to install its own operating-system job: a launch agent on macOS, a systemd
timer or cron line on Linux, a Windows task. Each was one more login item, and on macOS one
more "background items" notice. It now runs on the platform scheduler (PULSE), which the
install's one background service hosts: the connector extension declares a hosted schedule
that calls ``connector.sync`` with ``action=tick`` every few minutes, and :func:`tick` runs
the sync when the person's interval has passed.

An install that still has the old operating-system job loses it on the first scheduled tick:
that tick is itself the proof the scheduler is running, so removing the old job then can
never leave the sync with nothing to run it. Turning sync off removes it too.
"""

from __future__ import annotations

import json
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


#: The operating-system schedulers the sync used to install itself into.
LEGACY_BACKENDS = frozenset({"launchd", "systemd", "cron", "wintasks"})
#: The scheduler checks every five minutes, so no interval can be shorter.
MIN_INTERVAL_MINUTES = 5


def _default_backend() -> tuple[Any, Any]:
    """The operating-system scheduler an old install used, for removing its job only."""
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


def _retire_legacy(cfg: dict[str, Any], backend: Any, runner: Any) -> str:
    """Remove the operating-system job an old install made. Returns which kind, or ""."""
    kind = cfg.get("backend") or ""
    if kind not in LEGACY_BACKENDS:
        return ""
    if backend is None:
        backend, runner = _default_backend()
    backend.uninstall(runner=runner, schedule_name=SCHEDULE_NAME)
    try:
        from axiom.infra import runtime_record

        runtime_record.forget_runtime(f"com.axiom.schedule.{SCHEDULE_NAME}")
    except Exception:  # noqa: BLE001 - advisory bookkeeping only
        pass
    cfg["backend"] = "scheduler"
    return kind


def _first_run() -> None:
    """Start one sync now, detached, so a fresh install is not silent for a whole interval."""
    import os

    axi = shutil.which("axi") or str(Path(sys.executable).parent / "axi")
    # Detached; on Windows also with no console window flashing on the screen.
    detach: dict = (
        {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    )
    subprocess.Popen(  # noqa: S603
        [axi, *SYNC_VERB, "run"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **detach,
    )


def enable(
    *,
    interval_minutes: int = DEFAULT_INTERVAL_MINUTES,
    state_dir: Path | str | None = None,
    run_now: bool = True,
    first_run: Callable[[], None] = _first_run,
) -> dict[str, Any]:
    """Turn sync on at an interval. Installs nothing: the platform scheduler runs it."""
    cfg = load_config(state_dir)
    minutes = max(MIN_INTERVAL_MINUTES, int(interval_minutes))
    cfg.update(enabled=True, interval_minutes=minutes)
    cfg.setdefault("backend", "scheduler")
    _save_config(cfg, state_dir)
    if run_now:
        try:
            first_run()
        except Exception:  # noqa: BLE001 - the scheduler will run it
            pass
    return {"action": "enabled", "enabled": True, "interval_minutes": minutes, "backend": cfg["backend"]}


def disable(
    *,
    state_dir: Path | str | None = None,
    backend: Any = None,
    runner: Any = None,
) -> dict[str, Any]:
    cfg = load_config(state_dir)
    cfg["enabled"] = False
    retired = _retire_legacy(cfg, backend, runner)
    _save_config(cfg, state_dir)
    return {"action": "disabled", **({"retired": retired} if retired else {})}


def tick(
    *,
    run: Callable[[], Any],
    now: float | None = None,
    state_dir: Path | str | None = None,
    backend: Any = None,
    runner: Any = None,
) -> dict[str, Any]:
    """What the scheduler calls every few minutes: run the sync when its interval has passed."""
    import time

    cfg = load_config(state_dir)
    if not cfg.get("enabled"):
        return {"sync": "off"}
    now = time.time() if now is None else now
    out: dict[str, Any] = {}
    retired = _retire_legacy(cfg, backend, runner)
    if retired:
        out["retired"] = retired
        _save_config(cfg, state_dir)
    interval = 60 * max(MIN_INTERVAL_MINUTES, int(cfg.get("interval_minutes") or DEFAULT_INTERVAL_MINUTES))
    last = float(cfg.get("last_tick_run_at") or 0.0)
    if last and now - last < interval:
        return {"sync": "not due", **out}
    cfg["last_tick_run_at"] = now
    _save_config(cfg, state_dir)
    run()
    return {"sync": "ran", **out}


def check(*, state_dir: Path | str | None = None) -> dict[str, str]:
    """``off`` or ``ok`` with a sentence a person can act on."""
    cfg = load_config(state_dir)
    if not cfg.get("enabled"):
        return {"state": "off", "detail": f"Memory sync is off. Turn it on with: {_ENABLE_HINT}"}
    minutes = cfg.get("interval_minutes", DEFAULT_INTERVAL_MINUTES)
    detail = f"Runs every {minutes} minutes on the scheduler."
    if (cfg.get("backend") or "") in LEGACY_BACKENDS:
        detail += " The older separate background job is removed on the next scheduled run."
    return {"state": "ok", "detail": detail}


__all__ = [
    "DEFAULT_INTERVAL_MINUTES",
    "LEGACY_BACKENDS",
    "MIN_INTERVAL_MINUTES",
    "SCHEDULE_NAME",
    "check",
    "disable",
    "enable",
    "load_config",
    "tick",
]
