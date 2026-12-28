# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Managed service lifecycle — provider pattern with platform backends.

Supports launchd (macOS), systemd (Linux), and Windows Task Scheduler.
Providers are tried in order with automatic fallback.

Service definitions live in ~/<state-dir>/services/.

Usage:
    from axiom.infra.services import get_service_manager

    svc = get_service_manager("ollama", binary="ollama", args=["serve"])
    svc.install()   # Register with OS (persists across reboots)
    svc.start()     # Start the service
    svc.stop()      # Stop the service
    svc.status()    # Returns ServiceInfo
    svc.uninstall() # Remove registration
"""

from __future__ import annotations

import abc
import logging
import os
import platform
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from axiom.infra.branding import get_branding
from axiom.infra.paths import get_user_state_dir

log = logging.getLogger(__name__)


# On Windows, every subprocess of a console-mode executable (schtasks.exe,
# pip-generated console_scripts, etc.) pops a new cmd window unless the
# parent passes CREATE_NO_WINDOW. The visual flash is jarring and
# Austin's 2026-05-22 onboarding pass surfaced it during `axi install`.
# Spread `**_WIN_NO_WINDOW` across every Windows-side subprocess call to
# suppress.
if platform.system() == "Windows":
    _WIN_NO_WINDOW: dict = {"creationflags": subprocess.CREATE_NO_WINDOW}
else:
    _WIN_NO_WINDOW = {}


def _get_services_dir() -> Path:
    return get_user_state_dir() / "services"


# ---------------------------------------------------------------------------
# Bounded service-env contract (ADR-036 §D9)
# ---------------------------------------------------------------------------

# Curated PATH allow-list: directories the platform considers safe enough to
# inject into a daemon's persistent service definition. The bake-in survives
# reboots, so anything writable by an attacker (or by a forgetful operator)
# becomes a long-lived foothold — the allow-list is what prevents that.
_PATH_ALLOW_LIST: tuple[str, ...] = (
    "/usr/bin",
    "/usr/sbin",
    "/usr/local/bin",
    "/usr/local/sbin",
    "/opt/homebrew/bin",
    "/opt/homebrew/sbin",
    "/bin",
    "/sbin",
)


def bounded_path(captured_path: str, venv_bin: str | os.PathLike) -> tuple[str, list[str]]:
    """Intersect ``captured_path`` with the curated allow-list.

    Returns ``(bounded, dropped)`` where ``bounded`` is the safe PATH string to
    inject into a service env, and ``dropped`` is the list of entries that were
    refused so the caller can warn the operator.

    The venv's ``bin/`` is always prepended (the install's own venv is trusted
    by definition). ``~/.local/bin`` is allowed (per-user, owned by the user).
    Empty segments and ``.`` are refused — both are shorthand for
    "current working directory at exec time," a textbook footgun.
    World-writable directories (mode bit 0o002) are refused with a warning.

    See ADR-036 §D9 for the full contract.
    """
    venv_bin = str(venv_bin)
    user_local_bin = os.path.expanduser("~/.local/bin")
    allow_set: set[str] = set(_PATH_ALLOW_LIST) | {venv_bin, user_local_bin}

    kept: list[str] = []
    dropped: list[str] = []

    # venv_bin first; always trusted.
    if venv_bin not in kept:
        kept.append(venv_bin)

    for raw in captured_path.split(":"):
        entry = raw.strip()
        if not entry or entry == ".":
            dropped.append(entry or "")
            continue
        # Refuse paths starting with a literal '~' — never expand at install
        # time, since shell expansion semantics differ from launchd/systemd.
        if entry.startswith("~"):
            dropped.append(entry)
            continue
        if entry not in allow_set:
            dropped.append(entry)
            continue
        # Refuse world-writable directories. If the dir doesn't exist on this
        # host, that's fine — including a non-existent allow-listed path is
        # harmless (PATH lookup just skips it), and the operator may install
        # to it later (e.g., homebrew not yet installed at register time).
        # Dropping non-existent allow-listed dirs would create a brittle
        # PATH that depends on install-time filesystem state.
        try:
            mode = os.stat(entry).st_mode
            if mode & 0o002:
                dropped.append(entry)
                continue
        except OSError:
            pass  # Doesn't exist; harmless — keep it.
        if entry not in kept:
            kept.append(entry)

    return ":".join(kept), dropped


def _resolve_venv_bin(binary_path: str) -> str:
    """Best-effort: derive the venv's bin/ directory from the resolved binary.

    Returns the directory containing ``binary_path``. For typical
    ``<venv>/bin/axi`` that's ``<venv>/bin/``; for system installs it's
    whatever directory the binary resolves to (still safe; the binary
    itself is what the plist will exec).
    """
    return str(Path(binary_path).resolve().parent)


def _platform_env_for_service(svc_env: dict[str, str], binary_path: str) -> dict[str, str]:
    """Compute the env dict to inject into a managed service per ADR-036 §D9.

    - PATH is always present, computed from os.environ at install time and
      bounded by the allow-list.
    - HOME is NOT default-injected; only present if explicitly in svc_env.
    - LANG / LC_ALL pass through if set in os.environ.
    - All other svc_env entries pass through verbatim (extension-declared env).

    svc_env wins on conflicts (an extension that explicitly sets PATH
    overrides the platform default; this is intentional and warned here, so
    the operator sees the relaxation). The routine dropping of
    non-allow-listed entries is logged at DEBUG — it is the bound working.
    """
    env: dict[str, str] = {}

    venv_bin = _resolve_venv_bin(binary_path)
    captured = os.environ.get("PATH", "")
    bounded, dropped = bounded_path(captured, venv_bin=venv_bin)
    if dropped:
        # DEBUG, not warning. Dropping non-allow-listed entries is this
        # function working, not a problem with it: any developer machine has
        # a dozen of them — homebrew, conda, cryptexes, a terminal app's own
        # bin — and naming all ten in front of an unrelated command trains
        # the reader to skip platform output entirely. The relaxation below
        # is the event worth interrupting for.
        log.debug(
            "Bounded service PATH dropped %d non-allow-listed entries: %s",
            len(dropped),
            ", ".join(d if d else "<empty>" for d in dropped),
        )
    env["PATH"] = bounded

    for key in ("LANG", "LC_ALL"):
        if val := os.environ.get(key):
            env[key] = val

    # Extension-declared env wins last so it overrides platform defaults.
    # An extension replacing PATH discards the bound entirely, which is the
    # relaxation the docstring promises to be loud about — and was not: the
    # warning sat on the routine case instead, so the event that actually
    # widens a service's reach passed silently.
    if "PATH" in svc_env and svc_env["PATH"] != bounded:
        log.warning(
            "Service PATH replaced by extension declaration — the allow-list "
            "bound does not apply to this service: %s",
            svc_env["PATH"],
        )
    env.update(svc_env)
    return env


def _resolve_exec_binary(svc: ServiceDef) -> str | None:
    """Resolve ``svc.binary`` to a runnable path, or ``None`` if it can't run.

    A service definition may carry either a bare command name (``"axi"``) or an
    absolute path. Every OS service manager fails *at launch* — not at install
    — when the launch target doesn't exist: systemd 203/EXEC, launchd can't
    posix_spawn, Task Scheduler 0x2 (ERROR_FILE_NOT_FOUND). Those failures are
    silent until the timer/agent first fires, which is exactly how a "healthy"
    install turns into a dead service after the next reboot.

    Resolution is cross-platform:
    - ``shutil.which`` honours ``PATH`` and, on Windows, ``PATHEXT`` (so a bare
      ``"foo"`` correctly resolves ``foo.exe`` / ``foo.cmd``).
    - An absolute/relative path that is a real file is accepted directly. The
      executable-bit check is POSIX-only; on Windows the +x bit is meaningless
      (``os.access(_, X_OK)`` just re-tests existence), so we accept an
      existing file outright there.
    """
    resolved = shutil.which(svc.binary)
    if resolved is not None:
        return resolved
    candidate = Path(svc.binary)
    if candidate.is_file():
        if platform.system() == "Windows" or os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _require_exec_binary(svc: ServiceDef) -> str | None:
    """``_resolve_exec_binary`` plus a uniform refusal log on failure.

    Used by every provider's install/start guard so a service whose launch
    target cannot run is refused with one consistent, actionable message
    rather than being written to disk and silently failing later.
    """
    binary_path = _resolve_exec_binary(svc)
    if binary_path is None:
        log.error(
            "Refusing to install service %r: launch target %r is not on PATH "
            "and is not an executable file — the service would fail at launch "
            "(systemd 203/EXEC, launchd spawn error, or Task Scheduler 0x2). "
            "Fix the binary before install.",
            svc.name,
            svc.binary,
        )
    return binary_path


def sandbox_directives(
    sandbox: object | None, *, subject: object = "sandbox"
) -> list[tuple[str, str]]:
    """The ADR-036 §D10 hardening set, as ordered ``(key, value)`` pairs.

    ONE source for two renderers. A persistent unit file writes these as
    ``Key=Value`` lines; a transient per-dispatch unit passes each as
    ``systemd-run --property=Key=Value``. They must express the same
    sandbox, and the only way to guarantee that is for neither to compute
    it. A second copy is how a relaxation comes to apply on one path and
    not the other, which is worse than having no relaxation at all because
    the manifest still says it is there.

    ``subject`` names whatever is being hardened, for error messages.

    Notes on each directive:
    - NoNewPrivileges: blocks the daemon from gaining privilege via setuid
      binaries it might exec (gh, glab, etc).
    - PrivateTmp: per-service /tmp that is unlinked on stop; prevents
      cross-service temp-file leakage.
    - ProtectSystem=strict: most of /, /usr, /boot becomes read-only.
    - ProtectHome=read-only: $HOME is read-only by default. The slot's
      state dir is added to ReadWritePaths so the agent can write its
      persistent state.
    - RestrictAddressFamilies: the agent only needs UNIX (IPC), INET (HTTP),
      INET6. No raw sockets, no netlink, no AF_PACKET.
    - RestrictNamespaces: refuses CLONE_NEW* — the agent has no business
      creating namespaces.
    - LockPersonality: blocks personality(2) changes that confuse syscall
      filtering.
    - MemoryDenyWriteExecute: blocks W^X violations — a defense against
      JIT-ROP and similar memory-corruption exploitation primitives.
    """
    state_dir = get_user_state_dir()

    # ---- the relaxable axes -------------------------------------------
    protect_home = "read-only"
    extra_paths: list[str] = []
    wants_network = True
    if sandbox is not None:
        protect_home = str(getattr(sandbox, "protect_home", "read-only") or "read-only")
        if protect_home not in _PROTECT_HOME_VALUES:
            # Refused, not ignored. Ignoring applies the default while the
            # manifest claims otherwise, which leaves an operator auditing a
            # statement that was never true.
            raise ValueError(
                f"{subject!r}: protect_home={protect_home!r} is not one of "
                f"{sorted(_PROTECT_HOME_VALUES)}"
            )
        extra_paths = [str(p) for p in getattr(sandbox, "read_write_paths", []) or []]
        # The one axis that tightens. A manifest may give the network up; it
        # may not ask for more than the platform already grants, so only
        # `False` is read and anything else leaves the default.
        wants_network = getattr(sandbox, "network", True) is not False

    for path in extra_paths:
        if _grants_too_much(path):
            # A relaxation wide enough to defeat ProtectSystem is a removal
            # wearing a relaxation's clothes. Refused at generation time
            # rather than written into a unit that survives reboots.
            raise ValueError(
                f"{subject!r}: read_write_paths entry {path!r} is too broad and is refused — "
                "a path that grants the filesystem removes the sandbox it claims to relax"
            )

    # The state dir is ALWAYS present. An agent that gained a config path and
    # lost its own state directory could not run at all, and one directive
    # wins over two because systemd takes the last.
    writable = " ".join([str(state_dir), *extra_paths])

    # ---- the axes no manifest can reach -------------------------------
    directives = [
        ("NoNewPrivileges", "true"),
        ("PrivateTmp", "true"),
        ("ProtectSystem", "strict"),
        ("ProtectHome", protect_home),
        ("ReadWritePaths", writable),
        ("RestrictAddressFamilies", "AF_UNIX AF_INET AF_INET6"),
        ("RestrictNamespaces", "true"),
        ("LockPersonality", "true"),
        ("MemoryDenyWriteExecute", "true"),
    ]

    if not wants_network:
        # Three directives rather than one, because each closes a different
        # door and the weakest of them is the one that decides:
        #   PrivateNetwork  — an empty network namespace: loopback only.
        #   RestrictAddressFamilies — AF_UNIX alone, so a socket of a
        #     routable family cannot even be created.
        #   IPAddressDeny   — the BPF filter, which still applies if a later
        #     relaxation ever reintroduced a namespace.
        #
        # ProtectHome=read-only lets a scanning agent read the home
        # directory, which is what it is for. That makes egress, not writes,
        # the thing worth removing from it.
        overrides = {
            "RestrictAddressFamilies": "AF_UNIX",
            "PrivateNetwork": "true",
            "IPAddressDeny": "any",
        }
        directives = [(k, overrides.pop(k, v)) for k, v in directives]
        directives.extend(overrides.items())

    return directives


def _systemd_sandbox_directives(svc: object) -> str:
    """The same hardening, rendered as unit-file lines."""
    pairs = sandbox_directives(getattr(svc, "sandbox", None), subject=svc)
    return "\n".join(f"{key}={value}" for key, value in pairs)


# ---------------------------------------------------------------------------
# Readiness gates (ADR-182 D3 "wait for readiness", per declared dependency)
# ---------------------------------------------------------------------------


def _platform_cli_path() -> str:
    """The absolute path of this install's CLI, for a unit's ``ExecStartPre``.

    The CLI beside the running interpreter is the one this install owns; a
    bare name would resolve against the unit's bounded PATH at boot, which is
    exactly when it must not be a guess.
    """
    import sys

    cli = get_branding().cli_name or "axi"
    sibling = Path(sys.executable).with_name(cli)
    if sibling.is_file():
        return str(sibling)
    return shutil.which(cli) or str(sibling)


class UndeclaredDependency(ValueError):
    """A service waits for a dependency the node has not declared."""


def readiness_gates(svc: ServiceDef) -> list[str]:
    """The ``ExecStartPre`` lines that wait for each declared dependency.

    One line per ``depends_on`` entry, in order, each running the platform's
    own ``node wait-for`` with the dependency's declared timeout (or the
    service's shorter patience). An undeclared name raises rather than
    rendering a gate that would fail at every boot.
    """
    if not svc.depends_on:
        return []
    from axiom.infra.readiness import dependencies

    declared = dependencies()
    missing = [name for name in svc.depends_on if name not in declared]
    if missing:
        cli = get_branding().cli_name or "axi"
        raise UndeclaredDependency(
            f"service {svc.name!r} depends on {', '.join(repr(m) for m in missing)}, which this "
            f"node has not declared; declare each with `{cli} node dependency declare {missing[0]} "
            "--http <url> | --tcp host:port | --command <cmd> | --file <path>`"
        )
    cli_path = _platform_cli_path()
    lines = []
    for name in svc.depends_on:
        timeout = svc.ready_timeout_secs
        if timeout is None:
            timeout = int(declared[name].timeout)
        lines.append(f"ExecStartPre={cli_path} node wait-for {name} --timeout {timeout}")
    return lines


def _restart_policy(svc: ServiceDef) -> str:
    """Retry with backoff and never lock out while a dependency is late.

    A gate that times out fails the unit; ``Restart=on-failure`` tries again
    after a growing delay, and ``StartLimitIntervalSec=0`` keeps systemd from
    marking the unit failed-for-good after five quick attempts, which is what
    a runtime that is simply slow to boot would otherwise earn it.
    ``RestartSteps``/``RestartMaxDelaySec`` are the backoff (systemd 254+;
    older systemd ignores them and keeps the fixed ``RestartSec``).
    """
    return "Restart=on-failure\nRestartSec=10\nRestartSteps=5\nRestartMaxDelaySec=300"


#: What `protect_home` may say. ADR-036 §D10 names these three.
_PROTECT_HOME_VALUES = frozenset({"read-only", "tmpfs", "off"})


def _grants_too_much(path: str) -> bool:
    """Is this writable path wide enough to make the sandbox meaningless?

    Not a security boundary on its own — a determined manifest can still name
    a directory it should not have. It refuses the cases that are not a
    judgement call: the filesystem root, the system directories
    ``ProtectSystem=strict`` exists to protect, and anything that climbs.
    """
    import posixpath

    cleaned = posixpath.normpath(path.strip())
    if not cleaned or cleaned in {"/", "//", "."}:
        return True
    if ".." in cleaned.split("/"):
        return True
    # The root itself, not anything beneath it: /etc is refused, /etc/myagent
    # is a judgement call the operator makes when they read the manifest.
    return cleaned in _PROTECTED_ROOTS


#: What ProtectSystem=strict makes read-only. Naming one of these as writable
#: is asking for the directive to be undone.
_PROTECTED_ROOTS = frozenset({"/usr", "/boot", "/etc", "/bin", "/sbin", "/lib"})


class ServiceStatus:
    RUNNING = "running"
    STARTING = "starting"  # intermediate: activating, queued; not yet running
    FAILED = "failed"  # service exited with an error
    STOPPED = "stopped"
    NOT_INSTALLED = "not_installed"
    UNKNOWN = "unknown"


@dataclass
class ServiceInfo:
    """Status of a managed service."""

    name: str
    status: str  # ServiceStatus value
    pid: int = 0
    message: str = ""
    provider: str = ""  # Which backend is managing this


# ---------------------------------------------------------------------------
# Abstract provider
# ---------------------------------------------------------------------------


class ServiceProvider(abc.ABC):
    """Abstract base for platform-specific service management."""

    @abc.abstractmethod
    def name(self) -> str:
        """Provider name (e.g., 'launchd', 'systemd', 'subprocess')."""

    @abc.abstractmethod
    def available(self) -> bool:
        """Whether this provider works on the current platform."""

    @abc.abstractmethod
    def install(self, svc: ServiceDef) -> bool:
        """Register the service for persistent startup."""

    @abc.abstractmethod
    def start(self, svc: ServiceDef) -> bool:
        """Start the service."""

    @abc.abstractmethod
    def stop(self, svc: ServiceDef) -> bool:
        """Stop the service."""

    @abc.abstractmethod
    def status(self, svc: ServiceDef) -> ServiceInfo:
        """Check if the service is running."""

    @abc.abstractmethod
    def uninstall(self, svc: ServiceDef) -> bool:
        """Remove the service registration."""


@dataclass
class ServiceDef:
    """Definition of a managed service.

    `interval_secs > 0` flips the service into **periodic mode**: providers
    register a timer that fires the command on schedule as a one-shot
    process instead of a long-running daemon. This matters for two reasons:

    1. Robustness: a crashing oneshot is retried on the next timer fire
       instead of entering a crash-restart loop.
    2. Auto-upgrade: each fire spawns a fresh interpreter, so
       `pip install -U ...` automatically takes effect on the next tick.
       No explicit service restart is needed after upgrades.

    `interval_secs == 0` preserves the original long-running-daemon
    semantics for services that genuinely need a persistent process
    (e.g., an HTTP server).
    """

    name: str
    binary: str
    args: list[str]
    env: dict[str, str]
    service_id: str = ""
    interval_secs: int = 0
    #: D10 relaxations from the agent's manifest, or None for the uniform
    #: hardened default. Carried on the service rather than looked up, so a
    #: provider writing a unit cannot forget to consult it.
    sandbox: object | None = None
    #: Names of dependencies the node declares (``[dependencies.<name>]`` in
    #: ``node.toml``, see :mod:`axiom.infra.readiness`). The unit waits for
    #: each, with that dependency's own probe, before ``ExecStart`` runs.
    depends_on: tuple[str, ...] = ()
    #: Other units this one is ordered after (``After=``), by full unit name.
    #: Ordering among the node's own units, not only after the network.
    after: tuple[str, ...] = ()
    #: How long this service is willing to wait for each dependency. ``None``
    #: takes the dependency's own declared timeout.
    ready_timeout_secs: int | None = None
    #: A module that runs this periodic service as one long-lived loop
    #: (``python -m <module> --loop --interval N``). Windows uses it: Task
    #: Scheduler has no repeating trigger that runs a program without showing a
    #: console window, so the task starts the loop, hidden, at logon.
    loop_module: str = ""

    def __post_init__(self):
        if not self.service_id:
            pkg = get_branding().package_name
            self.service_id = f"com.{pkg}.{self.name}"

    @property
    def is_periodic(self) -> bool:
        return self.interval_secs > 0


# ---------------------------------------------------------------------------
# macOS: launchd provider
# ---------------------------------------------------------------------------


class LaunchdProvider(ServiceProvider):
    """macOS launchd service management."""

    def name(self) -> str:
        return "launchd"

    def available(self) -> bool:
        return platform.system() == "Darwin"

    def _plist_path(self, svc: ServiceDef) -> Path:
        return Path.home() / "Library" / "LaunchAgents" / f"{svc.service_id}.plist"

    def _compute_plist(self, svc: ServiceDef) -> str:
        """Render the plist XML body for `svc`. Pure function — no I/O —
        so install() can compare against an existing on-disk file for
        idempotence."""
        binary_path = _resolve_exec_binary(svc) or svc.binary

        # Bounded service env per ADR-036 §D9 — bounded PATH always present;
        # HOME not default-injected; LANG/LC_ALL pass through; svc.env wins.
        full_env = _platform_env_for_service(svc.env, binary_path)
        entries = "\n".join(
            f"            <key>{k}</key>\n            <string>{v}</string>"
            for k, v in full_env.items()
        )
        env_xml = f"""
        <key>EnvironmentVariables</key>
        <dict>
{entries}
        </dict>"""

        args_xml = "\n".join(f"        <string>{a}</string>" for a in [binary_path] + svc.args)
        log_dir = _get_services_dir()
        log_dir.mkdir(parents=True, exist_ok=True)

        # Periodic mode: oneshot fired by StartInterval. KeepAlive here would
        # hot-loop the heartbeat (launchd respawns the moment it exits, hammering
        # any external API the heartbeat polls). Mirrors the systemd .timer path.
        if svc.is_periodic:
            schedule_xml = (
                f"    <key>StartInterval</key>\n    <integer>{svc.interval_secs}</integer>"
            )
        else:
            schedule_xml = "    <key>KeepAlive</key>\n    <true/>"

        # Sandbox-light per ADR-036 §D10:
        # - ProcessType=Background marks this as a non-interactive daemon
        #   (lower scheduling priority than UI/Standard processes).
        # - LowPriorityIO yields the disk to interactive workloads.
        # - Future: SandboxProfilePath hook for sandbox-exec profiles
        #   authored in Phase 2/3 (RIVET vs KEEL have different shapes).
        sandbox_xml = """    <key>ProcessType</key>
    <string>Background</string>
    <key>LowPriorityIO</key>
    <true/>"""
        return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>{svc.service_id}</string>
    <key>ProgramArguments</key>
    <array>
{args_xml}
    </array>
    <key>RunAtLoad</key>
    <true/>
{schedule_xml}
{sandbox_xml}{env_xml}
    <key>StandardOutPath</key>
    <string>{log_dir / f"{svc.name}.stdout.log"}</string>
    <key>StandardErrorPath</key>
    <string>{log_dir / f"{svc.name}.stderr.log"}</string>
</dict>
</plist>
"""

    def install(self, svc: ServiceDef) -> bool:
        """Write the plist iff its content would change.

        macOS surfaces the "App Background Activity" toast every time a
        plist in `~/Library/LaunchAgents/` is touched — write + load.
        Skipping no-op writes silences the toast on re-installs /
        upgrades / repeated `axi install` runs (issue #208).
        """
        # Reliability contract: a plist whose ProgramArguments[0] can't be
        # spawned loads clean but never runs — refuse rather than write it.
        if _require_exec_binary(svc) is None:
            return False
        plist = self._compute_plist(svc)
        plist_path = self._plist_path(svc)
        try:
            if plist_path.exists() and plist_path.read_text(encoding="utf-8") == plist:
                log.debug("plist unchanged for %s — skipping write", svc.name)
                return True
        except OSError:
            pass  # unreadable → fall through to write
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_text(plist, encoding="utf-8")
        log.info("Wrote launchd plist: %s", plist_path)
        # ADR-036 D10 says the platform "emits a warning when no tightened
        # profile is loaded". It did not, which is how `ProcessType` came to
        # read as a sandbox. It is a scheduling class; `LowPriorityIO` is a
        # disk hint. Neither bounds what this agent may read, open or send.
        #
        # Said at INSTALL, not only in `axi agents status`, because install
        # is where somebody is deciding whether to run the thing.
        if getattr(svc, "sandbox", None) is not None or getattr(svc, "is_agent", False):
            log.warning(
                "%s: launchd has no sandbox profile on this host. "
                "ProcessType/LowPriorityIO are scheduling hints, not a "
                "security boundary — this agent can read anything you can. "
                "Per-agent confinement (ADR-036 D10) ships on systemd only.",
                svc.name,
            )
        return True

    def _is_loaded(self, svc: ServiceDef) -> bool:
        """True iff `launchctl list <label>` exits 0 (agent loaded into
        the current session)."""
        try:
            result = subprocess.run(
                ["launchctl", "list", svc.service_id],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.returncode == 0
        except Exception:
            return False

    def start(self, svc: ServiceDef) -> bool:
        # If the agent is already loaded, `launchctl load` would re-fire
        # the Login Items toast on macOS (issue #208). Probe + skip.
        if self._is_loaded(svc):
            log.debug("already loaded: %s — skipping launchctl load", svc.name)
            return True
        try:
            result = subprocess.run(
                ["launchctl", "load", "-w", str(self._plist_path(svc))],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception as e:
            log.warning("launchctl load failed: %s", e)
            return False

        # This used to `return True` here, unconditionally. The return code was
        # never read and `capture_output` swallowed the error, so a refused load
        # — a malformed plist, a bad path, a disabled label — was reported to
        # every caller as a successful start.
        if result.returncode != 0:
            log.warning(
                "launchctl load refused %s: %s",
                svc.name,
                (result.stderr or "").strip() or f"exit {result.returncode}",
            )
            return False

        # And the exit code is only the claim. launchctl has exited 0 while
        # loading nothing; whether the agent is loaded is the fact, and it is
        # one probe away. The systemd provider alongside this one already
        # verifies its own equivalent rather than trusting the call.
        if not self._is_loaded(svc):
            log.warning(
                "launchctl load reported success for %s but the agent is not "
                "loaded — treating as a failed start rather than a false "
                "'running'",
                svc.name,
            )
            return False

        return True

    def stop(self, svc: ServiceDef) -> bool:
        # Mirrors start(): read the exit code, then confirm the fact. launchctl
        # exits non-zero for a plist that is not loaded, a label it refuses to
        # touch, or a path that no longer resolves — and `capture_output`
        # swallowed every one of those while this returned True.
        try:
            result = subprocess.run(
                ["launchctl", "unload", str(self._plist_path(svc))],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception as e:  # noqa: BLE001 - launchctl missing / timed out
            log.warning("launchctl unload failed: %s", e)
            return False

        if result.returncode != 0:
            log.warning(
                "launchctl unload refused %s: %s",
                svc.name,
                (result.stderr or "").strip() or f"exit {result.returncode}",
            )
            return False

        # The exit code is the claim; whether the agent is still loaded is the
        # fact. launchctl has exited 0 while unloading nothing.
        if self._is_loaded(svc):
            log.warning(
                "launchctl reported a clean unload of %s but the agent is still "
                "loaded — reporting failure rather than a false 'stopped'",
                svc.name,
            )
            return False
        return True

    def status(self, svc: ServiceDef) -> ServiceInfo:
        if not self._plist_path(svc).exists():
            return ServiceInfo(
                name=svc.name, status=ServiceStatus.NOT_INSTALLED, provider="launchd"
            )
        try:
            result = subprocess.run(
                ["launchctl", "list", svc.service_id],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if result.returncode == 0:
                return ServiceInfo(name=svc.name, status=ServiceStatus.RUNNING, provider="launchd")
            return ServiceInfo(name=svc.name, status=ServiceStatus.STOPPED, provider="launchd")
        except Exception:
            return ServiceInfo(name=svc.name, status=ServiceStatus.UNKNOWN, provider="launchd")

    def uninstall(self, svc: ServiceDef) -> bool:
        # stop() returns whether the agent actually came down. Discarding that
        # meant a still-running agent had its plist deleted out from under it
        # while the operator was told it was uninstalled — still running, no
        # plist left to inspect, and nothing to retry against.
        stopped = self.stop(svc)

        # Remove the plist either way: a reported failure is recoverable, but a
        # failure that also left everything in place is hard to tell from
        # having done nothing at all.
        self._plist_path(svc).unlink(missing_ok=True)

        if not stopped:
            log.warning(
                "uninstall %s: the agent did not come down, so it may still be "
                "running with its plist now removed",
                svc.name,
            )
            return False
        return True


# ---------------------------------------------------------------------------
# Linux: systemd provider
# ---------------------------------------------------------------------------


class SystemdProvider(ServiceProvider):
    """Linux systemd user service management."""

    def name(self) -> str:
        return "systemd"

    def available(self) -> bool:
        return platform.system() == "Linux" and shutil.which("systemctl") is not None

    def _unit_dir(self) -> Path:
        return Path.home() / ".config" / "systemd" / "user"

    def _unit_path(self, svc: ServiceDef) -> Path:
        return self._unit_dir() / f"neut-{svc.name}.service"

    def _timer_path(self, svc: ServiceDef) -> Path:
        return self._unit_dir() / f"neut-{svc.name}.timer"

    def _primary_unit_name(self, svc: ServiceDef) -> str:
        """The unit systemctl commands should target.

        For periodic services we target the timer (enable/start/status
        operate on the scheduler). For long-running daemons we target the
        service directly.
        """
        suffix = "timer" if svc.is_periodic else "service"
        return f"neut-{svc.name}.{suffix}"

    @staticmethod
    def _write_if_changed(path: Path, content: str) -> bool:
        """Write content to path only if it differs from current.

        Returns True if the file was written (or created), False if the
        existing content already matched — the caller can use this to skip
        daemon-reload when nothing actually changed.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            if path.exists() and path.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass  # fall through to write
        path.write_text(content, encoding="utf-8")
        return True

    def _linger_enabled(self) -> bool:
        """Check whether lingering is enabled for the current user.

        Without linger, user services die when the SSH/login session ends and
        do NOT restart on reboot — the common root cause of daemon agents
        disappearing after a headless server reboot.
        """
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        if not user:
            return False
        try:
            result = subprocess.run(
                ["loginctl", "show-user", user, "--property=Linger", "--value"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.stdout.strip().lower() == "yes"
        except Exception:
            return False

    def _try_enable_linger(self) -> tuple[bool, str]:
        """Attempt to enable linger via passwordless sudo.

        Returns (success, message). On failure, message is the exact command
        the operator should run manually. Never raises.
        """
        user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
        if not user:
            return False, "Could not determine $USER to enable linger"
        cmd_str = f"sudo loginctl enable-linger {user}"
        try:
            result = subprocess.run(
                ["sudo", "-n", "loginctl", "enable-linger", user],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode == 0:
                return True, f"Enabled linger for {user}"
            return False, (
                f"Linger not enabled; user services will NOT survive logout/reboot. "
                f"Run manually: {cmd_str}"
            )
        except Exception as exc:
            return False, f"{exc}; run manually: {cmd_str}"

    def install(self, svc: ServiceDef) -> bool:
        # Reliability contract: never register a unit whose ExecStart cannot
        # run. A bare/unresolvable binary yields ``ExecStart=<name>`` which
        # systemd fails at start with status=203/EXEC — silent until the
        # timer/daemon first fires. Refuse rather than write a doomed unit.
        binary_path = _require_exec_binary(svc)
        if binary_path is None:
            return False
        exec_start = f"{binary_path} {' '.join(svc.args)}".strip()
        # Bounded service env per ADR-036 §D9 — bounded PATH always present;
        # HOME not default-injected; LANG/LC_ALL pass through; svc.env wins.
        full_env = _platform_env_for_service(svc.env, binary_path)
        env_lines = "\n".join(f"Environment={k}={v}" for k, v in full_env.items())
        # Sandbox-light defaults per ADR-036 §D10 — daemon agents must not have
        # unbounded read access to the user's filesystem. Manifests may relax
        # via [agent.sandbox] in Phase 2/3; Phase 0 is uniform per provider.
        sandbox_lines = _systemd_sandbox_directives(svc)
        product = get_branding().product_name

        # Readiness gates, from the dependencies the node declares. Refused
        # before anything is written: a unit waiting for an undeclared name
        # would fail at every boot, which is the defect this exists to end.
        try:
            gate_lines = readiness_gates(svc)
        except (UndeclaredDependency, ValueError) as exc:
            log.error("Refusing to install service %r: %s", svc.name, exc)
            return False
        gates = "\n".join(gate_lines)
        after_units = " ".join(["network.target", *svc.after])
        gated = bool(gate_lines)

        changed = False

        if svc.is_periodic:
            # Type=oneshot + .timer pattern. Each tick spawns a fresh
            # process — resilient to crashes and auto-picks up new code
            # after `pip install -U`, without needing a restart.
            #
            # A gated oneshot also retries: the timer fires it, the gate
            # waits for the dependency, and if that is not up yet the unit
            # fails and comes back with backoff instead of waiting a whole
            # period or locking itself out at boot.
            unit_extra = f"After={after_units}\nStartLimitIntervalSec=0\n" if gated else ""
            service_extra = f"{gates}\n" if gated else ""
            restart = f"{_restart_policy(svc)}\n" if gated else ""
            service_unit = f"""[Unit]
Description={product} managed: {svc.name} (periodic)
{unit_extra}
[Service]
Type=oneshot
{service_extra}ExecStart={exec_start}
{restart}{env_lines}
{sandbox_lines}
"""
            timer_unit = f"""[Unit]
Description={product} managed: {svc.name} timer — every {svc.interval_secs}s

[Timer]
OnBootSec=60
OnActiveSec={svc.interval_secs}
OnUnitActiveSec={svc.interval_secs}
Persistent=true
Unit=neut-{svc.name}.service

[Install]
WantedBy=timers.target
"""
            changed |= self._write_if_changed(self._unit_path(svc), service_unit)
            changed |= self._write_if_changed(self._timer_path(svc), timer_unit)
        else:
            # Original long-running daemon semantics — keep for services
            # that genuinely need a persistent process (e.g., HTTP server).
            # A daemon that waits for a dependency must not be locked out by
            # the five-in-300s start limit while that dependency is late at
            # boot; it retries with backoff instead. One with no declared
            # dependency keeps the bounded limit, which is what catches a
            # crash loop that is the daemon's own.
            if gated:
                limits = "StartLimitIntervalSec=0"
                restart = _restart_policy(svc)
                service_extra = f"{gates}\n"
            else:
                limits = "StartLimitIntervalSec=300\nStartLimitBurst=5"
                restart = "Restart=on-failure\nRestartSec=5"
                service_extra = ""
            service_unit = f"""[Unit]
Description={product} managed: {svc.name}
After={after_units}
{limits}

[Service]
Type=simple
{service_extra}ExecStart={exec_start}
{restart}
{env_lines}
{sandbox_lines}

[Install]
WantedBy=default.target
"""
            # If a stale timer exists from a previous periodic config,
            # remove it so we don't end up with a double-schedule.
            stale_timer = self._timer_path(svc)
            if stale_timer.exists():
                subprocess.run(
                    ["systemctl", "--user", "disable", "--now", f"neut-{svc.name}.timer"],
                    capture_output=True,
                )
                stale_timer.unlink(missing_ok=True)
                changed = True
            changed |= self._write_if_changed(self._unit_path(svc), service_unit)

        if changed:
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
            log.info("Wrote systemd unit(s) for %s", svc.name)
        else:
            log.debug("Unit content unchanged for %s — skipping daemon-reload", svc.name)

        # `enable` is the step that makes the unit come back after a reboot.
        # This used to discard the result and return True regardless, so a
        # refused symlink or a malformed unit produced a service that ran now
        # and vanished at the next restart — invisible for as long as the
        # machine stayed up.
        enabled = subprocess.run(
            ["systemctl", "--user", "enable", self._primary_unit_name(svc)],
            capture_output=True,
            text=True,
        )
        if enabled.returncode != 0:
            log.error(
                "install %s: systemctl refused to enable the unit, so it will "
                "not start after a reboot: %s",
                svc.name,
                (enabled.stderr or "").strip() or "no detail given",
            )
            # The unit file stays on disk: a reported failure should leave
            # something to inspect and retry, not an empty directory.
            return False

        # Ensure linger is enabled so user services survive logout + reboot.
        # Unlike `enable`, this one is advisory — plenty of hosts forbid
        # linger outright, and refusing to install there would be worse than
        # installing a service that only runs while the operator is logged in.
        if not self._linger_enabled():
            ok, msg = self._try_enable_linger()
            if ok:
                log.info(msg)
            else:
                log.warning(msg)
        return True

    def start(self, svc: ServiceDef) -> bool:
        try:
            result = subprocess.run(
                ["systemctl", "--user", "start", self._primary_unit_name(svc)],
                capture_output=True,
                timeout=10,
            )
            if result.returncode != 0:
                return False
        except Exception:
            return False
        if svc.interval_secs and not self._timer_will_fire(svc):
            log.warning(
                "timer %s is active but has no NextElapse — it will never fire "
                "(stale OnBootSec + never-run service). Reporting start as failed; "
                "one `systemctl --user start %s` kicks the chain, and units "
                "rendered with OnActiveSec (0.42.1+) do not stall.",
                self._primary_unit_name(svc),
                self._primary_unit_name(svc).replace(".timer", ".service"),
            )
            return False
        return True

    def _timer_will_fire(self, svc: ServiceDef) -> bool:
        """A started periodic timer must have a scheduled next elapse.

        `OnUnitActiveSec` alone schedules nothing until the service has run
        once this boot; with `OnBootSec` long past, `systemctl start` succeeds
        while NEXT stays "-" forever. Surface that as a start failure instead
        of a false "running".
        """
        try:
            result = subprocess.run(
                [
                    "systemctl",
                    "--user",
                    "show",
                    self._primary_unit_name(svc),
                    "--property=NextElapseUSecMonotonic",
                    "--property=NextElapseUSecRealtime",
                    "--value",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            return True  # can't tell — don't turn a probe error into a failure
        values = [v.strip().lower() for v in (result.stdout or "").splitlines()]
        return any(v and v not in ("0", "n/a", "infinity") for v in values)

    def stop(self, svc: ServiceDef) -> bool:
        try:
            result = subprocess.run(
                ["systemctl", "--user", "stop", self._primary_unit_name(svc)],
                capture_output=True,
                timeout=10,
            )
            return result.returncode == 0
        except Exception:
            return False

    def status(self, svc: ServiceDef) -> ServiceInfo:
        if not self._unit_path(svc).exists():
            return ServiceInfo(
                name=svc.name, status=ServiceStatus.NOT_INSTALLED, provider="systemd"
            )
        try:
            # For periodic services the timer is the thing that's "active".
            # For one-shot services driven by a timer the .service itself is
            # rarely "active" (it runs briefly then returns inactive). So we
            # probe the primary unit (timer for periodic, service for daemon).
            result = subprocess.run(
                ["systemctl", "--user", "is-active", self._primary_unit_name(svc)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            active = result.stdout.strip()
            # Map systemd states onto our coarse ServiceStatus values.
            # See systemd.unit(5): active | reloading | inactive |
            # failed | activating | deactivating.
            status_map = {
                "active": ServiceStatus.RUNNING,
                "reloading": ServiceStatus.RUNNING,
                "activating": ServiceStatus.STARTING,
                "deactivating": ServiceStatus.STOPPED,
                "inactive": ServiceStatus.STOPPED,
                "failed": ServiceStatus.FAILED,
            }
            mapped = status_map.get(active, ServiceStatus.UNKNOWN)
            return ServiceInfo(
                name=svc.name,
                status=mapped,
                provider="systemd",
                message=active,
            )
        except Exception:
            return ServiceInfo(name=svc.name, status=ServiceStatus.UNKNOWN, provider="systemd")

    def uninstall(self, svc: ServiceDef) -> bool:
        # Stop + disable both the service and the timer so we don't leave an
        # orphaned periodic schedule behind.
        #
        # This used to return True without reading a single return code. A
        # disable that failed left a timer still firing on a schedule nobody
        # was watching, against unit files that had been deleted, while the
        # operator was told the service was uninstalled — the failure
        # invisible and the evidence removed.
        disable_failed: list[str] = []
        for unit_suffix in ("timer", "service"):
            unit = f"neut-{svc.name}.{unit_suffix}"
            result = subprocess.run(
                ["systemctl", "--user", "disable", "--now", unit],
                capture_output=True,
                text=True,
            )
            # A unit that was never installed is not a failure to remove it.
            stderr = (result.stderr or "").lower()
            if result.returncode != 0 and "does not exist" not in stderr:
                disable_failed.append(unit)

        # Cleanup happens either way. A half-removed service that reports
        # failure is recoverable; one that reports failure and also left
        # everything in place is hard to tell from having done nothing.
        self._unit_path(svc).unlink(missing_ok=True)
        self._timer_path(svc).unlink(missing_ok=True)
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)

        if disable_failed:
            log.warning(
                "uninstall %s: systemctl refused to disable %s — the unit files "
                "are gone but the schedule may still be live",
                svc.name,
                ", ".join(disable_failed),
            )
            return False

        # Deleting the unit file is not uninstalling: systemd holds the loaded
        # unit until a reload, so ask after reloading rather than assuming.
        if self._still_loaded(svc):
            log.warning(
                "uninstall %s: unit still loaded after daemon-reload — "
                "reporting failure rather than a false 'removed'",
                svc.name,
            )
            return False
        return True

    def _still_loaded(self, svc: ServiceDef) -> bool:
        """Whether systemd still holds either unit after the reload."""
        for unit_suffix in ("timer", "service"):
            unit = f"neut-{svc.name}.{unit_suffix}"
            try:
                result = subprocess.run(
                    ["systemctl", "--user", "list-units", "--all", "--no-legend", unit],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except Exception:  # noqa: BLE001 - cannot check is not still-loaded
                return False
            if (result.stdout or "").strip():
                return True
        return False


# ---------------------------------------------------------------------------
# Windows: Task Scheduler provider
# ---------------------------------------------------------------------------


class WindowsTaskProvider(ServiceProvider):
    """Windows Task Scheduler service management."""

    def name(self) -> str:
        return "windows_task"

    def available(self) -> bool:
        return platform.system() == "Windows"

    def _loop_action(self, svc: ServiceDef) -> tuple[str, str]:
        """The hidden loop a periodic service with ``loop_module`` runs: (command, arguments)."""
        python = Path(sys.executable)
        pythonw = python.with_name("pythonw.exe")
        if pythonw.exists():
            command = str(pythonw)
        else:
            command = str(python)
            log.warning(
                "%s: pythonw.exe is missing beside %s, so the task runs python.exe and a "
                "console window will show while it runs",
                svc.name, python,
            )
        return command, f"-m {svc.loop_module} --loop --interval {svc.interval_secs}"

    def _registered_action(self, task_name: str) -> str:
        """The task's current action as XML text, or "" when there is no such task."""
        try:
            result = subprocess.run(
                ["schtasks", "/Query", "/TN", task_name, "/XML"],
                capture_output=True, text=True, timeout=10, **_WIN_NO_WINDOW,
            )
        except Exception:  # noqa: BLE001 - treated as not registered
            return ""
        if result.returncode != 0:
            return ""
        out = result.stdout
        if isinstance(out, bytes):
            out = out.decode("utf-8", errors="replace")
        import html

        return html.unescape(out or "")

    def install(self, svc: ServiceDef) -> bool:
        # Reliability contract: Task Scheduler happily registers a task whose
        # action target doesn't exist and only fails at run with 0x2
        # (ERROR_FILE_NOT_FOUND) — invisible until the next logon. Refuse up
        # front. Resolving to an absolute path also insulates the task action
        # from a logon PATH that differs from the install-time PATH.
        binary_path = _require_exec_binary(svc)
        if binary_path is None:
            return False
        task_name = f"{get_branding().product_name}_{svc.name}"
        if svc.is_periodic and svc.loop_module:
            # A logon trigger alone ran a periodic service once per login and never
            # again; a repeating trigger would flash a console window every time. One
            # hidden loop, started at logon, keeps the cadence instead.
            command, arguments = self._loop_action(svc)
        else:
            if svc.is_periodic:
                log.warning(
                    "%s: Windows runs this periodic service once per logon; it declares no "
                    "loop_module to keep its %ss cadence", svc.name, svc.interval_secs,
                )
            command, arguments = binary_path, " ".join(svc.args)
        existing = self._registered_action(task_name)
        if existing and f"<Command>{command}</Command>" in existing and (
            not arguments or f"<Arguments>{arguments}</Arguments>" in existing
        ):
            log.debug("Windows task unchanged for %s; not recreating it", svc.name)
            return True
        try:
            subprocess.run(
                [
                    "schtasks",
                    "/Create",
                    "/TN",
                    task_name,
                    "/TR",
                    f'"{command}" {arguments}'.rstrip(),
                    "/SC",
                    "ONLOGON",
                    "/RL",
                    "LIMITED",
                    "/F",
                ],
                capture_output=True,
                check=True,
                timeout=15,
                **_WIN_NO_WINDOW,
            )
            log.info("Created Windows task: %s", task_name)
            return True
        except Exception as e:
            log.warning("schtasks create failed: %s", e)
            return False

    def start(self, svc: ServiceDef) -> bool:
        try:
            result = subprocess.run(
                ["schtasks", "/Run", "/TN", f"{get_branding().product_name}_{svc.name}"],
                capture_output=True,
                timeout=10,
                **_WIN_NO_WINDOW,
            )
            return result.returncode == 0
        except Exception:
            return False

    def stop(self, svc: ServiceDef) -> bool:
        try:
            result = subprocess.run(
                ["schtasks", "/End", "/TN", f"{get_branding().product_name}_{svc.name}"],
                capture_output=True,
                timeout=10,
                **_WIN_NO_WINDOW,
            )
            return result.returncode == 0
        except Exception:
            return False

    def status(self, svc: ServiceDef) -> ServiceInfo:
        try:
            result = subprocess.run(
                [
                    "schtasks",
                    "/Query",
                    "/TN",
                    f"{get_branding().product_name}_{svc.name}",
                    "/FO",
                    "CSV",
                    "/NH",
                ],
                capture_output=True,
                text=True,
                timeout=5,
                **_WIN_NO_WINDOW,
            )
            if result.returncode != 0:
                return ServiceInfo(
                    name=svc.name, status=ServiceStatus.NOT_INSTALLED, provider="windows_task"
                )
            if "Running" in result.stdout:
                return ServiceInfo(
                    name=svc.name, status=ServiceStatus.RUNNING, provider="windows_task"
                )
            return ServiceInfo(name=svc.name, status=ServiceStatus.STOPPED, provider="windows_task")
        except Exception:
            return ServiceInfo(name=svc.name, status=ServiceStatus.UNKNOWN, provider="windows_task")

    def uninstall(self, svc: ServiceDef) -> bool:
        self.stop(svc)
        try:
            deleted = subprocess.run(
                ["schtasks", "/Delete", "/TN", f"{get_branding().product_name}_{svc.name}", "/F"],
                capture_output=True,
                text=True,
                timeout=10,
                **_WIN_NO_WINDOW,
            )
        except Exception as e:  # noqa: BLE001 - schtasks missing / timed out
            log.warning("schtasks delete failed: %s", e)
            return False

        # A refused delete leaves the task registered and firing on logon while
        # the operator is told the service was removed.
        if deleted.returncode != 0:
            log.warning(
                "schtasks refused to delete the task for %s: %s",
                svc.name,
                (deleted.stderr or "").strip() or f"exit {deleted.returncode}",
            )
            return False
        return True


# ---------------------------------------------------------------------------
# Fallback: subprocess provider (no persistence)
# ---------------------------------------------------------------------------


class SubprocessProvider(ServiceProvider):
    """Fallback: raw background process. Does not survive reboots."""

    def name(self) -> str:
        return "subprocess"

    def available(self) -> bool:
        return True  # Always available as last resort

    def install(self, svc: ServiceDef) -> bool:
        return True  # No-op — subprocess doesn't persist

    def start(self, svc: ServiceDef) -> bool:
        # Resolve to an absolute path so the launch doesn't depend on the
        # child inheriting the same PATH (honours PATHEXT on Windows). Popen
        # still raises FileNotFoundError if it truly can't run — caught below.
        binary_path = _resolve_exec_binary(svc) or svc.binary
        try:
            env = {**os.environ, **svc.env}
            subprocess.Popen(
                [binary_path] + svc.args,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=env,
                **_WIN_NO_WINDOW,
            )
            return True
        except Exception as e:
            log.warning("subprocess start failed: %s", e)
            return False

    def stop(self, svc: ServiceDef) -> bool:
        return False  # Can't reliably stop a detached subprocess

    def status(self, svc: ServiceDef) -> ServiceInfo:
        return ServiceInfo(name=svc.name, status=ServiceStatus.UNKNOWN, provider="subprocess")

    def uninstall(self, svc: ServiceDef) -> bool:
        return True  # Nothing to uninstall


# ---------------------------------------------------------------------------
# Provider factory
# ---------------------------------------------------------------------------

_PROVIDERS: list[ServiceProvider] = [
    LaunchdProvider(),
    SystemdProvider(),
    WindowsTaskProvider(),
    SubprocessProvider(),  # Always-available fallback
]


class ServiceManager:
    """Facade that picks the best available provider and delegates."""

    def __init__(
        self,
        name: str,
        binary: str,
        args: list[str] | None = None,
        env: dict[str, str] | None = None,
        interval_secs: int = 0,
        service_id: str = "",
        depends_on: tuple[str, ...] | list[str] = (),
        after: tuple[str, ...] | list[str] = (),
        ready_timeout_secs: int | None = None,
        loop_module: str = "",
    ):
        self._svc = ServiceDef(
            name=name,
            binary=binary,
            args=args or [],
            env=env or {},
            interval_secs=interval_secs,
            service_id=service_id,
            depends_on=tuple(depends_on),
            after=tuple(after),
            ready_timeout_secs=ready_timeout_secs,
            loop_module=loop_module,
        )
        self._provider = self._pick_provider()

    def _pick_provider(self) -> ServiceProvider:
        for p in _PROVIDERS:
            if p.available():
                return p
        return SubprocessProvider()  # Should never happen

    @property
    def provider_name(self) -> str:
        return self._provider.name()

    def install(self) -> bool:
        return self._provider.install(self._svc)

    def start(self) -> bool:
        return self._provider.start(self._svc)

    def stop(self) -> bool:
        return self._provider.stop(self._svc)

    def status(self) -> ServiceInfo:
        return self._provider.status(self._svc)

    def uninstall(self) -> bool:
        return self._provider.uninstall(self._svc)
