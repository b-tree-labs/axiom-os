# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A kind's capture that comes back after a reboot: ``capture --all`` as a unit the OS starts.

A started instrument is a durable mark (``<state>/<kind>/started/<name>``), and a
capture service in ``--all`` mode follows the marks. Registered with the platform's
service manager (``axiom.infra.services``: a systemd user unit, launchd, or Task
Scheduler) as ``<kind>-capture`` and pinned to this state directory, it picks every
started instrument back up after a reboot. Nothing else here persists a process.

A running ``--all`` service advertises itself in ``<state>/<kind>/services/<pid>.json``
(with its process start time, so a reused pid is not mistaken for it), and ``start``
hands it the instrument instead of spawning a process of its own (``control.py``).
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Providers that do not bring a process back after a reboot.
NOT_PERSISTENT = ("subprocess",)


def linger_enabled() -> bool | None:
    """Will a systemd user unit outlive the login? ``None`` where that question does not apply."""
    if not sys.platform.startswith("linux"):
        return None
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    try:
        done = subprocess.run(
            ["loginctl", "show-user", user, "--property=Linger", "--value"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip().lower() == "yes"


def linger_fix() -> str:
    user = os.environ.get("USER") or "$USER"
    return f"run `sudo loginctl enable-linger {user}` so the unit starts at boot and outlives the login"


@dataclass(frozen=True)
class BootUnit:
    """One kind's boot unit.

    ``state`` is the kind's state (``InstrumentState``, or a module with the same
    functions); ``error`` is the kind's error, raised as ``error(message, code=, fix=)``.
    """

    kind: str
    service_module: str
    naming_env: str
    carried_env: tuple[str, ...]
    state: Any
    cli_name: Callable[[], str]
    command: Callable[[], str]
    error: type[Exception]

    @property
    def service_name(self) -> str:
        """The unit's name (``neut-<kind>-capture.service`` under systemd and that brand)."""
        return f"{self.kind}-capture"

    def service_definition(self, state_dir: Path) -> dict[str, Any]:
        """``{name, binary, args, env, interval_secs}`` for the unit."""
        env = {"AXI_STATE_DIR": str(state_dir)}
        env.update({k: os.environ[k] for k in self.carried_env if os.environ.get(k)})
        env[self.naming_env] = self.cli_name()  # its fixes name the command that installed it
        return {
            "name": self.service_name,
            "binary": sys.executable,
            "args": ["-m", self.service_module, "--all"],
            "env": env,
            "interval_secs": 0,
        }

    def make_manager(self, *, state_dir: Path, name: str | None = None) -> Any:
        """The platform ``ServiceManager`` for the unit."""
        from axiom.infra.services import ServiceManager

        spec = self.service_definition(state_dir)
        return ServiceManager(
            name=name or self.service_name,
            binary=spec["binary"],
            args=spec["args"],
            env=spec["env"],
            interval_secs=spec["interval_secs"],
        )

    def _manager(self, state_dir: Path, name: str | None, make: Callable[..., Any] | None) -> Any:
        return (make or self.make_manager)(state_dir=state_dir, name=name or self.service_name)

    def install(
        self,
        state_dir: Path,
        *,
        name: str | None = None,
        make_manager: Callable[..., Any] | None = None,
        linger: Callable[[], bool | None] | None = None,
    ) -> dict[str, Any]:
        """Register and start the unit. ``{installed, started, provider, survives_reboot, fix}``.

        Raises the kind's error (with a fix) where no provider survives a reboot or
        registration fails.
        """
        name = name or self.service_name
        manager = self._manager(state_dir, name, make_manager)
        provider = manager.provider_name
        if provider in NOT_PERSISTENT:
            raise self.error(
                "this machine has no service manager that brings a process back after a reboot "
                "(a systemd user session, launchd or Task Scheduler), so capture would not survive one",
                code="no-service-manager",
                fix="enable systemd (on WSL: `[boot] systemd=true` in /etc/wsl.conf, then `wsl --shutdown`), "
                "or start a capture service from the machine's own boot scripts with "
                f"`{sys.executable} -m {self.service_module} --all`",
            )
        if not manager.install():
            raise self.error(
                f"{provider} refused to register the {name} unit",
                code="install-failed",
                fix=f"read the log of the {provider} user manager (for systemd: `journalctl --user -n 50`) and retry",
            )
        started = bool(manager.start())
        lingers = (linger or linger_enabled)() if provider == "systemd" else None
        survives = lingers is not False
        return {
            "name": name,
            "installed": True,
            "started": started,
            "provider": provider,
            "survives_reboot": survives,
            "linger": lingers,
            "state_dir": str(state_dir),
            "fix": "" if survives else linger_fix(),
        }

    def uninstall(
        self,
        state_dir: Path,
        *,
        name: str | None = None,
        make_manager: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """Stop and remove the unit; the started marks stay."""
        name = name or self.service_name
        manager = self._manager(state_dir, name, make_manager)
        stopped = bool(manager.stop())
        removed = bool(manager.uninstall())
        started = self.state.started_names(state_dir)
        note = (
            f"still started, and nothing captures them after a reboot now: {', '.join(started)}; "
            f"`{self.command()} start <name>` captures one until then"
            if started
            else ""
        )
        return {
            "name": name,
            "stopped": stopped,
            "uninstalled": removed,
            "provider": manager.provider_name,
            "started": started,
            "note": note,
        }

    def service_status(
        self,
        state_dir: Path,
        *,
        name: str | None = None,
        make_manager: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """``{installed, provider, state, running, note}``; ``running`` lists advertised --all
        services."""
        from axiom.infra.services import ServiceStatus

        name = name or self.service_name
        running = self.running_services(state_dir)
        try:
            manager = self._manager(state_dir, name, make_manager)
            info = manager.status()
            provider, state = manager.provider_name, str(info.status)
        except Exception as exc:  # noqa: BLE001 - status is a read; a broken manager is reported, not raised
            provider, state = "unknown", f"unknown ({type(exc).__name__})"
        installed = (
            state not in (ServiceStatus.NOT_INSTALLED, ServiceStatus.UNKNOWN)
            and provider not in NOT_PERSISTENT
        )
        note = (
            ""
            if installed
            else f"capture does not come back after a reboot: `{self.command()} install`"
        )
        return {
            "name": name,
            "installed": installed,
            "provider": provider,
            "state": state,
            "running": running,
            "note": note,
        }

    # ---- a running --all service ----------------------------------------------------

    def services_dir(self, state_dir: Path) -> Path:
        return Path(state_dir) / self.kind / "services"

    def advertise(self, state_dir: Path, *, mode: str) -> Path:
        """Say this process is a capture service capturing every started instrument."""
        from axiom.infra import process_registry
        from axiom.infra.state import atomic_write

        pid = os.getpid()
        info = process_registry.probe(pid)
        path = self.services_dir(state_dir) / f"{pid}.json"
        atomic_write(path, {"pid": pid, "started_at": info.start if info else None, "mode": mode})
        return path

    def withdraw(self, state_dir: Path) -> None:
        path = self.services_dir(state_dir) / f"{os.getpid()}.json"
        for p in (path, path.with_suffix(".json.lock")):
            with contextlib.suppress(FileNotFoundError):
                p.unlink()

    def running_services(self, state_dir: Path) -> list[dict[str, Any]]:
        """The advertised services whose process is still the one that advertised."""
        from axiom.infra import process_registry

        out = []
        for path in sorted(self.services_dir(state_dir).glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            pid, started_at = data.get("pid"), data.get("started_at")
            live = process_registry.probe(pid) if isinstance(pid, int) else None
            if live is None or (
                started_at is not None
                and abs(live.start - float(started_at)) > process_registry.START_TOLERANCE_S
            ):
                continue  # left by a process that is gone; a read does not tidy it away
            out.append({"pid": pid, "mode": data.get("mode", "all")})
        return out


__all__ = ["BootUnit", "NOT_PERSISTENT", "linger_enabled", "linger_fix"]
