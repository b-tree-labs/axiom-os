# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Starting and stopping a kind's capture process (ADR-275 D8).

``start`` marks the instrument started and, unless a live copy already holds its claim,
hands it to a running ``--all`` service or spawns a capture process for it (registered
in the process registry, detached, logging to ``<state>/<kind>/logs/<name>.log``), and
waits until that process holds the claim. ``stop`` clears the mark: the holder notices
within a second and releases the claim. Only if it has not let go within the drain time,
and it is a process ``start`` spawned for this instrument alone, is it sent ``SIGTERM``.

What a kind checks before it starts (that the instrument is declared and verified, that
its tools are installed) is the kind's, before it calls :meth:`CaptureControl.start`.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .boot import BootUnit

#: How long ``stop`` waits for the holder to let go (the manifest's ``drain_s``).
DRAIN_S = 10.0
#: How long ``start`` waits for the spawned service to hold the claim.
START_WAIT_S = 20.0
#: How long a holder gets to exit after ``SIGTERM``.
TERM_WAIT_S = 5.0


def _same(text: str) -> str:
    return text


@dataclass(frozen=True)
class CaptureControl:
    """One kind's start and stop.

    ``state`` is the kind's state (``InstrumentState``, or a module with the same
    functions); ``error`` is the kind's error; ``name_flag`` is how the capture service is
    told which instrument to capture; ``scrub`` cleans a log line before a fix quotes it.
    """

    kind: str
    state: Any
    boot: BootUnit
    error: type[Exception]
    name_flag: str = "--source"
    scrub: Callable[[str], str] = field(default=_same)

    def singleton(self, name: str) -> str:
        return f"{self.kind}:{name}"

    def service_command(self, names: Sequence[str]) -> list[str]:
        """The capture service for exactly these instruments (no credential is on it)."""
        cmd = [sys.executable, "-m", self.boot.service_module]
        for name in names:
            cmd += [self.name_flag, name]
        return cmd

    def spawn_capture(self, name: str, *, state_dir: Path) -> subprocess.Popen:
        """Start a detached capture process for ``name``, registered as ours."""
        from axiom.infra import process_registry

        log_file = self.state.log_path(name, state_dir)
        log_file.parent.mkdir(parents=True, exist_ok=True)
        registry = process_registry.ProcessRegistry(state_dir)
        record_id, env = process_registry.prepare_spawn(scope=registry.scope)
        env["AXI_STATE_DIR"] = str(state_dir)
        env[self.boot.naming_env] = self.boot.cli_name()  # it names the command that started it
        cmd = self.service_command([name])
        detach: dict[str, Any]
        if os.name == "nt":  # pragma: no cover - exercised on Windows nodes only
            detach = {
                "creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            }
        else:
            detach = {"start_new_session": True}
        with open(log_file, "ab") as out:
            proc = subprocess.Popen(  # noqa: S603 - argv list; the command holds only the name
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
                env=env,
                close_fds=True,
                **detach,
            )
        process_registry.try_register(
            proc.pid,
            registry=registry,
            record_id=record_id,
            kind="service",
            purpose=f"{self.kind} capture {name}",
            extension=self.kind,
            detached=True,
            singleton_key=self.singleton(name),
            command=cmd,
        )
        return proc

    def log_tail(self, name: str, state_dir: Path, lines: int = 5) -> str:
        try:
            text = self.state.log_path(name, state_dir).read_text(
                encoding="utf-8", errors="replace"
            )
        except OSError:
            return ""
        tail = " / ".join(line.strip() for line in text.splitlines()[-lines:] if line.strip())
        return self.scrub(tail)

    def start(
        self,
        name: str,
        *,
        state_dir: Path,
        wait_s: float = START_WAIT_S,
        spawn: Callable[..., Any] | None = None,
    ) -> dict[str, Any]:
        """``{name, pid, state, already_running, via}``; raises the kind's error with a fix.

        ``via`` says who captures it: ``already-held`` (a live copy had it), ``service`` (a
        running ``--all`` service picked it up) or ``spawned`` (a process started for it).
        """
        command = self.boot.command()
        self.state.mark_started(name, state_dir)
        holder = self.state.claim_holder(name, state_dir)
        if holder and holder["alive"]:
            live = self.state.read_live(name, state_dir) or {}
            return {
                "name": name,
                "pid": holder["pid"],
                "state": live.get("state", "connecting"),
                "already_running": True,
                "via": "already-held",
            }

        services = self.boot.running_services(state_dir)
        if services:
            return self._hand_to_service(name, services, state_dir=state_dir, wait_s=wait_s)

        proc = (spawn or self.spawn_capture)(name, state_dir=state_dir)
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            holder = self.state.claim_holder(name, state_dir)
            if holder and holder["alive"] and holder["pid"] == proc.pid:
                live = self.state.read_live(name, state_dir) or {}
                return {
                    "name": name,
                    "pid": proc.pid,
                    "state": live.get("state", "connecting"),
                    "already_running": False,
                    "via": "spawned",
                }
            code = proc.poll()
            if code is not None:
                raise self.error(
                    f"the capture process exited ({code}) before it held {name}: "
                    f"{self.log_tail(name, state_dir) or 'no output'}",
                    code="error",
                    fix=f"read {self.state.log_path(name, state_dir)}; `{command} diagnose {name}` "
                    "names what is wrong",
                )
            time.sleep(0.1)
        raise self.error(
            f"the capture process {proc.pid} did not take {name} within {wait_s:.0f} s",
            code="timeout",
            fix=f"`{command} status {name}` shows whether another copy holds it; the log is "
            f"{self.state.log_path(name, state_dir)}",
        )

    def _hand_to_service(
        self, name: str, services: list[dict[str, Any]], *, state_dir: Path, wait_s: float
    ) -> dict[str, Any]:
        """The instrument is marked; a service capturing every started one picks it up."""
        pids = {s["pid"] for s in services}
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            holder = self.state.claim_holder(name, state_dir)
            if holder and holder["alive"] and holder["pid"] in pids:
                live = self.state.read_live(name, state_dir) or {}
                return {
                    "name": name,
                    "pid": holder["pid"],
                    "state": live.get("state", "connecting"),
                    "already_running": False,
                    "via": "service",
                }
            time.sleep(0.1)
        unit = f"neut-{self.boot.service_name}"  # the systemd provider's unit name
        raise self.error(
            f"the capture service (pid {', '.join(map(str, sorted(pids)))}) did not take {name} "
            f"within {wait_s:.0f} s",
            code="timeout",
            fix=f"`{self.boot.command()} status {name}` shows what holds it; the service's own log "
            f"is in its service manager (for systemd: `journalctl --user -u {unit}`)",
        )

    def _ours(self, name: str, pid: int, state_dir: Path) -> bool:
        """Is ``pid`` a capture process ``start`` spawned for ``name`` alone, and still that one?"""
        from axiom.infra import process_registry

        for rec in process_registry.ProcessRegistry(state_dir).records():
            if rec.pid == pid and rec.singleton_key == self.singleton(name):
                return process_registry.verify_ours(rec)[0]
        return False

    def _wait_released(self, name: str, pid: int, state_dir: Path, wait_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        while True:
            holder = self.state.claim_holder(name, state_dir)
            if holder is None or not holder["alive"] or holder["pid"] != pid:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.1)

    def stop(self, name: str, *, state_dir: Path, wait_s: float = DRAIN_S) -> dict[str, Any]:
        """``{name, was_started, was_running, stopped, pid}``, and whether ``SIGTERM`` was sent."""
        was_started = self.state.clear_started(name, state_dir)
        holder = self.state.claim_holder(name, state_dir)
        if holder is None or not holder["alive"]:
            self.state.release_claim(name, state_dir)
            return _stopped(name, was_started, running=False, stopped=True, pid=None, sent=False)
        pid = holder["pid"]
        if self._wait_released(name, pid, state_dir, wait_s):
            return _stopped(name, was_started, running=True, stopped=True, pid=pid, sent=False)
        sent = False
        if isinstance(pid, int) and self._ours(name, pid, state_dir):
            try:
                os.kill(pid, signal.SIGTERM)
                sent = True
            except OSError:
                pass
        stopped = self._wait_released(name, pid, state_dir, TERM_WAIT_S if sent else 0.0)
        return _stopped(name, was_started, running=True, stopped=stopped, pid=pid, sent=sent)


def _stopped(
    name: str, was_started: bool, *, running: bool, stopped: bool, pid: Any, sent: bool
) -> dict[str, Any]:
    return {
        "name": name,
        "was_started": was_started,
        "was_running": running,
        "stopped": stopped,
        "pid": pid,
        "terminated": sent,
    }


__all__ = ["CaptureControl", "DRAIN_S", "START_WAIT_S", "TERM_WAIT_S"]
