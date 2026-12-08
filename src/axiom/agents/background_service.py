# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Per-slot agent Background Service — the single launchd/systemd/Task Scheduler entry point.

**This is OS-level plumbing, not an agent.** No persona, no LLM, no
judgment. The Background Service is a deterministic dispatcher: wakes
on a timer, checks state, spawns due heartbeats as subprocesses,
records timestamps, exits. AXI (the conversational coordinator who
talks to humans) is a different role at a different layer.

Replaces the pre-0.11.1 pattern of one OS-service-registration per
always-on agent. The OS-level Login Items / systemd surface now shows
exactly one entry per installed Axiom slot, regardless of how many
agents the install hosts (per the 2026-04-29 UX fix: "a single
coordinating surface per installed OS").

How it is woken: on macOS and Linux the OS fires one tick per interval (launchd
``StartInterval``, a systemd timer). On Windows, Task Scheduler starts one hidden
``--loop`` process at logon (``pythonw``, so no console window) and the loop ticks on
the interval; a loop already running is never doubled.

Each tick (default cadence 30s):
  1. Discover all agent extensions on this slot.
  2. For each always-on agent with a heartbeat_command, check the
     last-run timestamp in ~/.axi/agents/.background-service/state.json.
  3. If (now - last_run) >= heartbeat_interval, spawn the agent's
     heartbeat command as a subprocess and record the new last_run.
  4. Persist a tick log entry to
     ~/.axi/agents/.background-service/ticks.jsonl for observability.

Each agent runs as a subprocess (preserves isolation: one bad agent
doesn't kill the dispatcher). Agents that exit non-zero are still
considered "ran successfully from the dispatcher's POV" — non-zero
just means the agent surfaced findings (RIVET exits 2 on red CI;
TRIAGE exits 2 on critical findings).

This is also the implementation seam where ADR-036 §D3 slot identity
becomes operationally visible (Phase 2 work).
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from axiom.agents.sandbox_spawn import sandbox_command
from axiom.extensions.builtins.agents.consent import load_consent
from axiom.extensions.builtins.settings.store import autonomy_enabled
from axiom.infra.branding import get_branding
from axiom.infra.paths import get_user_state_dir
from axiom.infra.pid import pid_alive

log = logging.getLogger(__name__)


@dataclass
class StateStore:
    """JSON-backed last-run-timestamp store for the background service.

    Atomic via write-then-rename. Corrupted state (truncated write,
    partial JSON) is treated as empty rather than fatal — the worst
    case is one extra agent invocation on the next tick.
    """

    path: Path

    def load(self) -> dict[str, float]:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def save(self, state: dict[str, float]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(state, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)


def is_due(last_run: float, interval_secs: int, now: float) -> bool:
    return (now - last_run) >= interval_secs


def _discover_daemon_extensions():
    """Return all extensions whose [agent] block declares always-on + a heartbeat_command."""
    from axiom.extensions.discovery import discover_extensions

    return [
        ext
        for ext in discover_extensions()
        if ext.agent is not None and ext.agent.is_registrable and ext.enabled
    ]


#: Agents dispatched per tick. Re-enabling autonomy makes every agent with no
#: recorded ``last_run`` due at once (see first-tick semantics below), so a fleet
#: that opts in would stampede on the same tick. A small budget spreads that over
#: a few ticks without making the first run feel delayed.
MAX_DISPATCH_PER_TICK = 2


def select_due(names: list[str], *, max_per_tick: int = MAX_DISPATCH_PER_TICK) -> list[str]:
    """Bound one tick's dispatch. Stable order, so the remainder follows next tick."""
    if max_per_tick <= 0:
        return list(names)
    return list(names)[:max_per_tick]


def _run_heartbeat(cmd: list[str], *, agent: str):
    """Run one heartbeat, recorded in the process registry while it runs, so a
    heartbeat that outlives its timeout is visible to ``axi process``."""
    from axiom.infra.process_registry import run_registered

    return run_registered(
        cmd, timeout=120, kind="agent", agent=agent, extension=agent,
        purpose=f"agent heartbeat: {agent}",
    )


def dispatch_due_agents(
    extensions,
    store: StateStore,
    cli_binary: str,
    now: float | None = None,
    enabled: set[str] | None = None,
    max_per_tick: int = MAX_DISPATCH_PER_TICK,
) -> list[str]:
    """Dispatch every due agent as a subprocess; return names dispatched.

    One bad agent does not block the others — exceptions and non-zero
    exits are logged but don't propagate. State is updated only for
    agents that actually ran (subprocess.run did not raise).

    ``enabled`` is the à-la-carte consent filter: ``None`` means no recorded
    choice (dispatch all — a pre-consent install must not be silently
    neutered by an upgrade); a set restricts dispatch to those agent names
    (an empty set therefore dispatches nothing, i.e. opted out).

    ``max_per_tick`` bounds one tick's dispatch so re-enabling autonomy ramps
    instead of stampeding; the remainder follows on subsequent ticks.
    """
    if now is None:
        now = time.time()
    state = store.load()
    dispatched: list[str] = []

    # Two passes: decide what is due, then bound how much of it runs this tick.
    # Deciding first is what lets the budget apply to the whole due set rather
    # than to whatever the iteration order happened to reach.
    due: dict[str, Any] = {}
    for ext in extensions:
        if not (ext.agent and ext.agent.is_registrable):
            continue
        if enabled is not None and ext.name not in enabled:
            continue
        # First-tick semantics: an agent with no recorded last_run is
        # always due — fires promptly after install/reboot rather than
        # making the operator wait a full interval before the first
        # tick. Subsequent ticks honor the declared interval.
        if ext.name not in state:
            pass  # fall through to dispatch
        elif not is_due(state[ext.name], ext.agent.heartbeat_interval, now):
            continue
        due[ext.name] = ext

    for name in select_due(list(due), max_per_tick=max_per_tick):
        ext = due[name]
        cmd = [cli_binary, *ext.agent.heartbeat_command.split()]
        # ADR-036 §D10: the agent's OWN sandbox, not the dispatcher's. Every
        # heartbeat used to inherit this process's unit, so a relaxation one
        # manifest declared was either inert or applied to all of them.
        try:
            cmd, sandbox = sandbox_command(
                cmd,
                # getattr, because an agent config that predates the field
                # must degrade to the HARDENED default rather than crash the
                # tick. A missing declaration means more sandbox, not less,
                # which is the only safe direction for an absent value here.
                getattr(ext.agent, "sandbox", None),
                description=f"Axiom agent heartbeat: {ext.name}",
            )
        except ValueError as exc:
            # A manifest that declares a sandbox it cannot get is the failure
            # this mechanism exists to prevent, so it is refused rather than
            # run wide open. Skipping one agent keeps the others dispatching.
            log.error("background-service refused to dispatch %s: %s", ext.name, exc)
            continue
        try:
            result = _run_heartbeat(cmd, agent=ext.name)
            log.info(
                "background-service dispatched %s rc=%s sandbox=%s",
                ext.name,
                result.returncode,
                sandbox,
            )
        except Exception as exc:
            log.warning("background-service failed to dispatch %s: %s", ext.name, exc)
            continue
        state[ext.name] = now
        dispatched.append(ext.name)

    store.save(state)
    return dispatched


# ---------------------------------------------------------------------------
# The scheduler (PULSE), hosted here
# ---------------------------------------------------------------------------
#
# The data orchestrator is the scheduler's only host, and it installed only as a
# systemd unit, so on a Mac every registered cadence was a row that never fired. A
# launch agent of its own would add a login item and another macOS "background
# items" notice; this service is the install's one launch agent by design, so it
# runs the scheduler: one pass per tick, as a child process, like a heartbeat.

PULSE_MODULE = "axiom.extensions.builtins.data_platform.orchestration"
#: How often a pass also re-registers every extension's declared schedules.
PULSE_SYNC_INTERVAL_SECS = 600
_PULSE_SYNC_KEY = "__pulse_sync__"
_PULSE_LOG_MAX_BYTES = 1_000_000


def _pulse_pid_path() -> Path:
    return _bg_dir() / "pulse.pid"


def _spawn_child(argv: list[str], log_name: str) -> int:
    """Start *argv* detached from this tick, its output in a bounded log beside the state."""
    import subprocess

    log_path = _bg_dir() / log_name
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if log_path.exists() and log_path.stat().st_size > _PULSE_LOG_MAX_BYTES:
        log_path.write_text("")  # bounded: the database holds the record
    # Detached from this tick; on Windows also with no console window, which would
    # otherwise flash on the screen every pass.
    detach: dict = (
        {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {"start_new_session": True}
    )
    with log_path.open("a") as out:
        proc = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, **detach)
    return proc.pid


def _spawn_pulse(argv: list[str]) -> int:
    return _spawn_child(argv, "pulse.log")


# ---------------------------------------------------------------------------
# The schema, kept at the version of the code
# ---------------------------------------------------------------------------
#
# `axi update` migrates; an install updated any other way (a source checkout moved with
# git, a package upgraded in place) did not, and fell behind until every job touching a
# new column failed. This service runs on every install kind, so it notices new
# migrations on disk and runs the schema update (axiom.infra.schema_currency) as a child.

#: How long a failed update waits before the same migrations are tried again.
SCHEMA_RETRY_SECS = 3600
SCHEMA_MODULE = "axiom.infra.schema_currency"


def _schema_state_path() -> Path:
    return _bg_dir() / "schema.json"


def _schema_pid_path() -> Path:
    return _bg_dir() / "schema.pid"


def dispatch_schema(*, now: float, spawn=None, fingerprint=None) -> str:
    """Start a schema update when the migrations on disk are new; never two at once."""
    pid_path = _schema_pid_path()
    if pid_path.exists():
        try:
            running = int(pid_path.read_text().strip() or 0)
        except ValueError:
            running = 0
        if running and pid_alive(running):
            return "skipped: a schema update is still running"
    if fingerprint is None:
        from axiom.infra.schema_currency import migration_fingerprint as fingerprint
    current = fingerprint()
    try:
        last = json.loads(_schema_state_path().read_text())
    except (OSError, ValueError):
        last = {}
    if last.get("fingerprint") == current:
        if last.get("ok"):
            return "current"
        if now - float(last.get("at") or 0.0) < SCHEMA_RETRY_SECS:
            return "waiting to retry the last schema update"
    argv = [sys.executable, "-m", SCHEMA_MODULE, "--state", str(_schema_state_path()), "--fingerprint", current]
    pid = (spawn or (lambda a: _spawn_child(a, "schema.log")))(argv)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(pid))
    return "started"


def _other_orchestrators() -> list[int]:
    from axiom.extensions.builtins.data_platform.services.orchestrator_unit import running_orchestrators

    return running_orchestrators()


def dispatch_pulse(store: StateStore, *, now: float, spawn=None, others=None) -> str:
    """Start one scheduler pass, unless one is still running or a standalone host runs."""
    pid_path = _pulse_pid_path()
    previous = 0
    if pid_path.exists():
        try:
            previous = int(pid_path.read_text().strip() or 0)
        except ValueError:
            previous = 0
        if previous and pid_alive(previous):
            return "skipped: the previous pass is still running"
    standalone = [p for p in (others or _other_orchestrators)() if p != previous]
    if standalone:
        return "skipped: a standalone orchestrator runs the scheduler here"

    state = store.load()
    sync = is_due(state.get(_PULSE_SYNC_KEY, 0.0), PULSE_SYNC_INTERVAL_SECS, now)
    argv = [sys.executable, "-m", PULSE_MODULE, "--once", *(["--sync"] if sync else [])]
    pid = (spawn or _spawn_pulse)(argv)
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    pid_path.write_text(str(pid))
    if sync:
        state[_PULSE_SYNC_KEY] = now
        store.save(state)
    return "started with a schedule sync" if sync else "started"


def _bg_dir() -> Path:
    return get_user_state_dir() / "agents" / ".background-service"


def _state_path() -> Path:
    return _bg_dir() / "state.json"


def _ticks_log_path() -> Path:
    return _bg_dir() / "ticks.jsonl"


def background_service_main(argv: list[str] | None = None) -> int:
    """One background-service tick — what the launchd/systemd timer fires.

    Returns 0 on success (whether agents ran or not — having no work
    to do is normal). Returns non-zero only on background-service-level errors
    (discovery crashes, state-store corruption that can't be recovered).
    """
    parser = argparse.ArgumentParser(
        prog=f"{get_branding().product_name}-Background-Service",
        description="Background Service — dispatches due heartbeats",
    )
    parser.add_argument("--loop", action="store_true",
                        help="keep running, one tick per interval (Windows starts it this way at logon)")
    parser.add_argument("--interval", type=int, default=TICK_INTERVAL_SECS,
                        help=f"seconds between ticks with --loop (default {TICK_INTERVAL_SECS})")
    args = parser.parse_args(argv)
    if args.loop:
        return run_loop(interval_secs=max(1, args.interval))

    coord_dir = _bg_dir()
    coord_dir.mkdir(parents=True, exist_ok=True)

    # Master autonomy gate. When OFF (the default), dispatch nothing — a timer
    # surviving from a prior install becomes a no-op within one tick. Belt to
    # the install-time suspenders in register_all_daemon_agents.
    if not autonomy_enabled():
        _append_tick_log(
            {"ts": time.time(), "agent_count": 0, "dispatched": [], "skipped": "autonomy_disabled"}
        )
        return 0

    store = StateStore(_state_path())

    cli_binary = get_branding().cli_name

    try:
        extensions = _discover_daemon_extensions()
    except Exception as exc:
        log.exception("background-service discovery failed")
        _append_tick_log(
            {
                "ts": time.time(),
                "agent_count": 0,
                "dispatched": [],
                "error": f"discovery failed: {exc}",
            }
        )
        return 2

    # Respect the operator's à-la-carte consent: decided -> only approved
    # agents; opted out -> empty set (nothing); undecided/no file -> None
    # (dispatch all, so a pre-consent install keeps ticking after upgrade).
    consent = load_consent()
    if consent.opted_out:
        enabled: set[str] | None = set()
    elif consent.decided:
        enabled = set(consent.enabled)
    else:
        enabled = None

    try:
        dispatched = dispatch_due_agents(extensions, store, cli_binary, enabled=enabled)
    except Exception as exc:
        log.exception("background-service dispatch failed")
        _append_tick_log(
            {
                "ts": time.time(),
                "agent_count": len(extensions),
                "dispatched": [],
                "error": f"dispatch failed: {exc}",
            }
        )
        return 3

    try:
        schema = dispatch_schema(now=time.time())
    except Exception as exc:  # noqa: BLE001 - the schema step failing must not stop the agents' tick
        log.exception("background-service schema update failed to start")
        schema = f"error: {exc}"

    try:
        pulse = dispatch_pulse(store, now=time.time())
    except Exception as exc:  # noqa: BLE001 - the scheduler failing must not stop the agents' tick
        log.exception("background-service scheduler pass failed to start")
        pulse = f"error: {exc}"

    _append_tick_log(
        {
            "ts": time.time(),
            "agent_count": len(extensions),
            "dispatched": dispatched,
            "schema": schema,
            "pulse": pulse,
        }
    )
    return 0


def _append_tick_log(entry: dict) -> None:
    """Best-effort append to the ticks JSONL log; never raises."""
    try:
        path = _ticks_log_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Loop mode (Windows)
# ---------------------------------------------------------------------------
#
# macOS and Linux fire one tick per interval from the OS (launchd StartInterval, a
# systemd timer). Windows Task Scheduler has no repeating trigger that runs a program
# without showing its console window, so there the task starts one hidden loop at logon
# and the loop keeps the cadence.

#: Seconds between ticks. The launchd/systemd registration uses the same value.
TICK_INTERVAL_SECS = 30


def _loop_pid_path() -> Path:
    return _bg_dir() / "loop.pid"


def run_loop(*, interval_secs: int = TICK_INTERVAL_SECS, tick=None, sleep=None, max_ticks: int | None = None) -> int:
    """Tick every ``interval_secs`` until stopped. One bad tick never ends the loop.

    A loop already running for this user (started by an earlier logon) is left alone:
    this one exits quietly instead of doubling every heartbeat.
    """
    pid_path = _loop_pid_path()
    pid_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        other = int(pid_path.read_text().strip() or 0)
    except (OSError, ValueError):
        other = 0
    if other and other != os.getpid() and pid_alive(other):
        log.info("a background-service loop is already running (pid %s); not starting another", other)
        return 0
    pid_path.write_text(str(os.getpid()))
    tick = tick or (lambda: background_service_main([]))
    sleep = sleep or time.sleep
    done = 0
    try:
        while max_ticks is None or done < max_ticks:
            try:
                tick()
            except Exception:  # noqa: BLE001 - one bad tick never ends the loop
                log.exception("background-service tick failed; the loop continues")
            done += 1
            if max_ticks is None or done < max_ticks:
                sleep(interval_secs)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            if pid_path.read_text().strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass
    return 0


def console_main() -> None:
    """Console_scripts entry point.

    pyproject.toml adds (per-package, brand-aware):
        Axiom-Background-Service = "axiom.agents.background_service:console_main"

    A domain consumer adds its own (e.g. Consumer-Background-Service) in its
    own pyproject; both reuse this same main so the dispatcher logic
    lives in one place.
    """
    sys.exit(background_service_main(sys.argv[1:]))
