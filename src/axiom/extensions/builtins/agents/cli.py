# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""CLI handler for `axi agents` — agent service lifecycle management.

Usage:
    axi agents status              Show running/stopped state for all agents
    axi agents start [name]        Start one or all always-on agents
    axi agents stop [name]         Stop one or all always-on agents
    axi agents logs [name]         Tail service log output
    axi agents roster [--json]     Every agent: role, domain, owner, tools
    axi agents register            Register all daemon agents as system services
    axi agents unregister [name]   Remove service registrations
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from axiom.extensions.builtins.settings.store import autonomy_enabled
from axiom.extensions.contracts import Extension


@dataclass
class RegistrationResult:
    """Outcome of registering a single daemon agent as an OS service."""

    agent_name: str
    registered: bool  # install() returned True
    started: bool  # start() returned True
    provider: str = ""
    error: str = ""
    unchanged: bool = False  # service was already in desired state — no user-visible work
    #: A plain-English line for the person, printed as is (the launch-agent tidy summary).
    note: str = ""

    @property
    def ok(self) -> bool:
        return self.registered and self.started


def register_all_daemon_agents() -> list[RegistrationResult]:
    """Register a single per-slot Background Service (idempotent).

    Background Service pattern — replaces the pre-0.11.1 model of one OS-level
    service registration per always-on agent. After this call:
      - There is exactly one launchd plist / systemd timer per slot.
      - That background-service process discovers all daemon agents at runtime
        and dispatches due heartbeats every 30 seconds.
      - Any pre-0.11.1 per-agent service registrations are cleaned up
        automatically (per Ben 2026-04-29: "automatically fix whatever
        you see, today").

    The reason for the change is operator-visible: in macOS Login Items
    each per-agent registration appeared as its own "axi" entry; with N
    daemon agents the list bloated to N indistinguishable entries. The
    Background Service collapses that to one entry per slot, named
    "{ProductName}-Background-Service" (Axiom-Background-Service for
    axi-platform; a consumer layer's own brand when rebranded — host
    admins see who to call for help).

    Never raises; failures are reported in returned results.
    """
    # Master autonomy gate. When OFF (the default), never write an OS timer —
    # so a fresh install registers nothing and macOS shows no Login-Items /
    # "Background Items Added" pop-up. A surviving timer from a prior install
    # is separately neutered at runtime (background_service_main). The
    # onboarding interview / `axi settings set autonomy.enabled true` flips it.
    # The site's agent policy comes first, with its own reason: on a node whose
    # site declared no agents, "turn autonomy on" would be the wrong advice.
    try:
        from axiom.infra import node_functions as _nf

        _policy = _nf.load().agent_policy
    except Exception:  # noqa: BLE001
        _policy = "local"
    if _policy != "local":
        return [
            RegistrationResult(
                agent_name="background-service",
                registered=False,
                started=False,
                error=f'skipped: this site declared agents = "{_policy}"; no agents run on this machine',
            )
        ]
    if not autonomy_enabled():
        return [
            RegistrationResult(
                agent_name="background-service",
                registered=False,
                started=False,
                error="skipped: autonomy disabled (set autonomy.enabled true to enable)",
            )
        ]

    cleanup_results = _cleanup_legacy_per_agent_services()
    results: list[RegistrationResult] = list(cleanup_results)

    try:
        agents = _discover_agent_extensions()
    except Exception as exc:  # pragma: no cover — discovery should not crash
        results.append(
            RegistrationResult(
                agent_name="<discovery>", registered=False, started=False, error=str(exc)
            )
        )
        return results

    # Daemon agents whose manifests *would* be registered (visible to operator
    # in `axi agents status`). The background service dispatches them at runtime.
    daemons = [e for e in agents if e.agent and e.agent.is_always_on and e.agent.is_registrable]
    if not daemons:
        # No daemon agents → no background service needed.
        return results

    try:
        mgr = _make_background_service_manager()
        # Snapshot the prior state so we can flag truly-unchanged runs as
        # such — keeps the CLI quiet on idempotent re-runs (no toast,
        # no "✓ registered" line) per #208.
        try:
            prior_status = mgr.status().status
        except Exception:
            prior_status = None
        from axiom.infra.services import ServiceStatus

        was_running = prior_status == ServiceStatus.RUNNING

        installed = mgr.install()
        started = mgr.start() if installed else False
        results.append(
            RegistrationResult(
                agent_name="background-service",
                registered=bool(installed),
                started=bool(started),
                provider=mgr.provider_name,
                unchanged=bool(was_running and installed and started),
                error=""
                if installed and started
                else "background-service install or start returned False",
            )
        )
    except Exception as exc:
        results.append(
            RegistrationResult(
                agent_name="background-service",
                registered=False,
                started=False,
                error=str(exc),
            )
        )
    return results


def _cleanup_legacy_per_agent_services() -> list[RegistrationResult]:
    """Remove any pre-0.11.1 per-agent OS service registrations on this slot.

    Pre-0.11.1 we installed one service per agent (com.axi-platform.<agent>-agent.plist
    on macOS, neut-<agent>-agent.{service,timer} on Linux). Post-0.11.1 there
    is exactly one background service. This function scans for the legacy pattern
    and cleans up; idempotent.

    Returns a RegistrationResult per cleanup so the operator sees what was
    removed. Never raises.
    """
    import platform

    results: list[RegistrationResult] = []
    if platform.system() == "Darwin":
        results.extend(_cleanup_legacy_launchd())
    elif platform.system() == "Linux":
        results.extend(_cleanup_legacy_systemd())
    return results


def _cleanup_legacy_launchd() -> list[RegistrationResult]:
    """Remove stale launchd plists from this slot.

    Two cleanup passes:
      1. **Pre-0.11.1 per-agent plists** — `com.<pkg>.<agent>-agent.plist`
         from any installed portfolio member.
      2. **Cross-brand Background Service plists** — when the operator
         installed (e.g.) a consumer layer over Axiom, the previously-registered
         `com.axi-platform.background-service.plist` is now stale and
         must be replaced by `com.consumer-layer.background-service.plist`.
         This pass finds and removes any portfolio-member Background
         Service plist that doesn't match the *current* brand.

    Both passes are driven by the entry-points-discovered portfolio
    member list, so future products (X-Foo, Y-Bar, ...) participate
    automatically without axi-platform changes.
    """
    import subprocess
    from pathlib import Path

    from axiom.infra.branding import discover_portfolio_members, get_branding

    current_pkg = get_branding().package_name
    launch_agents_dir = Path.home() / "Library" / "LaunchAgents"
    if not launch_agents_dir.exists():
        return []

    current_bg_plist = f"com.{current_pkg}.background-service.plist"
    members = discover_portfolio_members()
    # Always include the current brand even if entry-points discovery
    # hasn't propagated (e.g., on first install before the new wheel
    # is fully imported).
    portfolio_pkgs = {m.package_name for m in members} | {current_pkg}

    results: list[RegistrationResult] = []

    # Pass 1: pre-0.11.1 per-agent plists from any portfolio member.
    for pkg in portfolio_pkgs:
        legacy_pattern = f"com.{pkg}.*-agent.plist"
        for plist_path in launch_agents_dir.glob(legacy_pattern):
            results.extend(_unload_and_remove_plist(plist_path))

    # Pass 2: every Background Service plist that is not the current brand's.
    #
    # Driven by a filesystem glob, NOT by the discovered portfolio list. A plist
    # left behind by a package that has since been *renamed or uninstalled* can
    # never appear in `portfolio_pkgs` — entry-points discovery only sees what is
    # installed now — so the previous package-enumerated pass could not reach it
    # and it double-dispatched forever. Observed in the wild: a
    # `com.axiom-os.background-service.plist` from the pre-rename package kept
    # ticking alongside `com.axiom-os-lm.…` for ~4 months, so every heartbeat ran
    # twice from two different interpreters.
    #
    # Exactly one Background Service may own this slot, so anything else matching
    # the pattern is stale by construction. The binary-name guard keeps the glob
    # from touching an unrelated vendor's `com.*.background-service.plist`.
    known_packages = _portfolio_package_names()
    for plist_path in sorted(launch_agents_dir.glob("com.*.background-service.plist")):
        if plist_path.name == current_bg_plist:
            continue  # the survivor
        if not _is_portfolio_background_service(plist_path, known_packages):
            continue  # not ours — leave it alone
        results.extend(_unload_and_remove_plist(plist_path))

    # Pass 3: an old-name duplicate of a service now registered under the current
    # name, with the same program. Agents Axiom did not write are only listed.
    results.extend(tidy_launch_agents())

    _ = portfolio_pkgs  # still used by pass 1
    _ = subprocess  # used inside the helper
    return results


TIDY_SUMMARY = "<launch-agent-tidy>"


def tidy_launch_agents() -> list[RegistrationResult]:
    """Remove old-name duplicate launch agents; one summary result when anything changed."""
    import platform

    if platform.system() != "Darwin":
        return []
    from axiom.infra import launch_agents as la

    try:
        report = la.repair()
    except Exception as exc:  # noqa: BLE001 - tidying must never block registration
        return [RegistrationResult(agent_name=TIDY_SUMMARY, registered=False, started=False,
                                   error=f"background-item tidy failed: {exc}")]
    text = la.summary(report)
    if not text and not report.errors:
        return []
    return [RegistrationResult(agent_name=TIDY_SUMMARY, registered=False, started=False,
                               error="; ".join(report.errors), note=text or "")]


def _portfolio_package_names() -> set[str]:
    """Package names of portfolio members visible right now.

    Only ever a *positive* signal. A package absent here may simply have been
    renamed — which is the very case this cleanup exists for — so absence
    proves nothing and is never on its own grounds for deletion.
    """
    from axiom.infra import branding as _branding

    names: set[str] = set()
    try:
        for member in _branding.discover_portfolio_members():
            pkg = getattr(member, "package_name", None)
            if pkg:
                names.add(str(pkg))
    except Exception:  # noqa: BLE001 - discovery is best-effort
        pass
    try:
        current = getattr(_branding.get_branding(), "package_name", None)
        if current:
            names.add(str(current))
    except Exception:  # noqa: BLE001
        pass
    return names


def _is_portfolio_background_service(plist_path, known_packages=None) -> bool:
    """Whether this Background Service plist is one of ours.

    Two independent positive signals, because neither covers the other's case:

    1. **The plist launches one of our wrapper binaries.** Read as bytes and
       matched on the executable name, so the check survives plistlib,
       XML-vs-binary format, and whichever interpreter installed it. This is
       the signal that catches a *renamed or uninstalled* package, whose name
       can no longer be discovered at all.

    2. **The label's package segment is a portfolio package we can see.** This
       is the signal that catches a stale plist left by another brand in the
       portfolio, whose body may not name a wrapper binary.

    Conservative when neither fires: an unreadable plist, or one belonging to
    an unrecognised vendor, is left alone rather than removed.
    """
    try:
        blob = plist_path.read_bytes()
    except Exception:  # noqa: BLE001 - unreadable: not ours to delete
        return False

    if b"Background-Service" in blob:
        return True

    name = getattr(plist_path, "name", "")
    prefix, suffix = "com.", ".background-service.plist"
    if not (name.startswith(prefix) and name.endswith(suffix)):
        return False
    package = name[len(prefix) : -len(suffix)]
    if known_packages is None:
        known_packages = _portfolio_package_names()
    return package in known_packages


def _unload_and_remove_plist(plist_path) -> list[RegistrationResult]:
    """Helper: unload a plist via launchctl, remove the file, return one result."""
    import subprocess

    label = plist_path.stem
    try:
        subprocess.run(
            ["launchctl", "unload", str(plist_path)],
            capture_output=True,
            timeout=10,
        )
        plist_path.unlink(missing_ok=True)
        return [
            RegistrationResult(
                agent_name=f"<legacy-cleanup:{label}>",
                registered=False,
                started=False,
                error="",
            )
        ]
    except Exception as exc:
        return [
            RegistrationResult(
                agent_name=f"<legacy-cleanup:{label}>",
                registered=False,
                started=False,
                error=f"cleanup failed: {exc}",
            )
        ]


def _cleanup_legacy_systemd() -> list[RegistrationResult]:
    """Remove stale systemd user units from this slot.

    Two cleanup passes (mirror of the launchd path):
      1. **Pre-0.11.1 per-agent timers** — `neut-<agent>-agent.{service,timer}`
         under any prefix the portfolio uses (currently `neut-` for both
         axi-platform and a consumer layer; future portfolio members may use
         a different prefix and self-declare via entry-points).
      2. **Cross-brand Background Service units** — if a previous brand
         registered `<other-prefix>-background-service.{service,timer}`
         and the current brand is different, clean up the stale.
    """
    import subprocess
    from pathlib import Path

    from axiom.infra.branding import get_branding

    unit_dir = Path.home() / ".config" / "systemd" / "user"
    if not unit_dir.exists():
        return []

    # The unit-prefix is currently "neut-" for both portfolio members
    # we ship today (axi-platform + a consumer layer both use it for back-compat
    # with consumer-rebrand expectations). Future portfolio members
    # using a different unit prefix should declare it in their portfolio
    # entry-point metadata; tracked as a follow-up.
    bg_basename = "neut-background-service"
    legacy_pattern_service = "neut-*-agent.service"
    legacy_pattern_timer = "neut-*-agent.timer"

    results: list[RegistrationResult] = []
    seen_units: set[str] = set()
    for pattern in (legacy_pattern_service, legacy_pattern_timer):
        for unit_path in unit_dir.glob(pattern):
            stem = unit_path.stem
            if stem == bg_basename:
                continue
            if stem in seen_units:
                continue
            seen_units.add(stem)
            try:
                subprocess.run(
                    ["systemctl", "--user", "disable", "--now", f"{stem}.timer"],
                    capture_output=True,
                    timeout=10,
                )
                (unit_dir / f"{stem}.service").unlink(missing_ok=True)
                (unit_dir / f"{stem}.timer").unlink(missing_ok=True)
                results.append(
                    RegistrationResult(
                        agent_name=f"<legacy-cleanup:{stem}>",
                        registered=False,
                        started=False,
                        error="",
                    )
                )
            except Exception as exc:
                results.append(
                    RegistrationResult(
                        agent_name=f"<legacy-cleanup:{stem}>",
                        registered=False,
                        started=False,
                        error=f"cleanup failed: {exc}",
                    )
                )

    _ = get_branding  # cross-brand systemd cleanup is a follow-up; today both
    # portfolio members use the same `neut-` prefix and the BS unit name is
    # the same, so the cross-brand case reduces to "BS unit gets rewritten
    # in place" — no cross-prefix cleanup needed yet.

    if results:
        try:
            subprocess.run(
                ["systemctl", "--user", "daemon-reload"], capture_output=True, timeout=10
            )
        except Exception:
            pass
    return results


def missing_daemon_agents() -> list[str]:
    """Return names of always-on agents whose OS service is not installed.

    Used by the CLI self-heal hook as a cheap drift detector. Never raises.
    """
    try:
        agents = _discover_agent_extensions()
    except Exception:
        return []
    missing: list[str] = []
    for ext in agents:
        if not (ext.agent and ext.agent.is_always_on):
            continue
        try:
            mgr = _make_service_manager(ext)
            info = mgr.status()
            if info.status == "not_installed":
                missing.append(ext.name)
        except Exception:
            # Treat errors as "unknown" — don't add to missing list to avoid noise.
            pass
    return missing


def _registrable_agent_names() -> list[str]:
    """Names of always-on agents that *can* be registered (have a heartbeat).

    The candidate set the operator chooses from in `agents register`.
    """
    try:
        agents = _discover_agent_extensions()
    except Exception:
        return []
    return [ext.name for ext in agents if ext.agent and ext.agent.is_registrable]


# ---------------------------------------------------------------------------
# Discovery helpers
# ---------------------------------------------------------------------------


def _discover_agent_extensions() -> list[Extension]:
    """Find all extensions with an [agent] section.

    Lifecycle visibility is gated on the presence of `[agent]` in the
    manifest, NOT on the top-level `[extension] kind` (which defaults
    to "tool" for every agent-bearing extension we ship — release,
    hygiene, publishing, signals, model_corral). Daemon vs. lazy is
    further filtered downstream by `agent.is_always_on`.
    """
    from axiom.extensions.discovery import discover_extensions

    return [ext for ext in discover_extensions() if ext.agent is not None]


def _surfaced_agent_extensions() -> list[Extension]:
    """Brand-scoped agent *listing* for `agents status` (ADR-048 / AEOS §2.10).

    A sibling product's agents stay discovered + invocable, but are not shown
    under another brand's status. Action verbs (register/start/stop, drift
    detection) use `_discover_agent_extensions` so they remain universal.
    """
    from axiom.extensions.discovery import surfaced_extensions

    return [ext for ext in surfaced_extensions() if ext.agent is not None]


from axiom.agents.background_service import TICK_INTERVAL_SECS as _BACKGROUND_SERVICE_INTERVAL_SECS  # noqa: E402


def _background_service_binary_name() -> str:
    """Brand-aware wrapper binary name installed via console_scripts.

    Axiom installs ship `Axiom-Background-Service`. Consumer-layer installs
    add their own (e.g., `ConsumerLayer-Background-Service`) in their
    pyproject and we use that instead — host admins reading macOS Login
    Items see who to call for help based on what they think they
    installed.
    """
    from axiom.infra.branding import get_branding

    product = get_branding().product_name.replace(" ", "-")
    return f"{product}-Background-Service"


def _make_background_service_manager():
    """Create a ServiceManager for the per-slot Background Service.

    The Background Service is a single OS service that wakes every 30s and
    dispatches all due agent heartbeats. One entry per slot in macOS
    Login Items (vs. one per agent before 0.11.1); same scaling on
    Linux systemd. ADR-036 §D3 slot identity becomes operationally
    visible here once F7 (slot-aware service naming) ships in Phase 2.

    Wrapper-binary resolution order (handles the brand-installed-but-
    its-own-wrapper-not-yet-present case):

      1. Try the current brand's wrapper (e.g., `ConsumerLayer-Background-Service`
         when a consumer layer is the active brand).
      2. Fall back to `Axiom-Background-Service` — always present
         because axi-platform is a transitive dep of every portfolio
         package, and axi-platform always installs this wrapper. Logs a
         one-line warning so the operator sees the fallback was used.
      3. Last resort: pass the literal name to the OS service manager;
         the registration will fail loudly with "binary not found"
         rather than silently mis-fire.
    """
    import logging
    import shutil

    from axiom.infra.branding import get_branding
    from axiom.infra.services import ServiceManager

    log = logging.getLogger(__name__)
    binary_name = _background_service_binary_name()
    binary_path = shutil.which(binary_name)
    used_fallback = False
    if binary_path is None:
        fallback = "Axiom-Background-Service"
        fallback_path = shutil.which(fallback)
        if fallback_path is not None:
            # DEBUG: on any install where the brand ships no wrapper of its
            # own this is the normal path, and it fired on every agents
            # command. The condition worth a warning is having no service at
            # all, which the status line already reports.
            log.debug(
                "Wrapper binary %r not found; falling back to %r.",
                binary_name,
                fallback,
            )
            binary_path = fallback_path
            used_fallback = True
        else:
            binary_path = binary_name  # let ServiceManager surface the error

    # The service_id has to name the service that is actually REGISTERED.
    # It was built from the active brand's package while the binary fell back
    # to the platform's, so `neut agents status` looked up
    # a service id under the consumer's package — never installed — and said "not
    # installed" plus "nothing will dispatch", on a machine where the Axiom
    # service was running and dispatching all six agents. Following the
    # binary keeps the identity and the thing it manages in agreement.
    pkg = get_branding().package_name
    if used_fallback:
        from axiom.infra.branding import BrandingConfig

        pkg = BrandingConfig.package_name

    return ServiceManager(
        name="background-service",
        binary=binary_path,
        args=[],
        interval_secs=_BACKGROUND_SERVICE_INTERVAL_SECS,
        service_id=f"com.{pkg}.background-service",
        # Windows has no window-free repeating trigger; it starts this loop at logon.
        loop_module="axiom.agents.background_service",
    )


def _make_service_manager(ext: Extension):
    """Create a ServiceManager for an agent extension (LEGACY).

    Pre-0.11.1 used per-agent service registration. Post-0.11.1 we use
    the Background Service pattern (`_make_background_service_manager`). This
    legacy helper is kept only for callers that still need per-agent
    paths (e.g., introspection of legacy registrations during cleanup).
    Do NOT use for new registrations — use the Background Service.
    """
    import os
    import re

    from axiom.infra.branding import get_branding
    from axiom.infra.services import ServiceManager

    cli = get_branding().cli_name

    # Resolve [agent.env] from the manifest with ${VAR} substitution from
    # the operator's current os.environ at install time. ADR-036 §D9 makes
    # this the auditable, manifest-declared opt-in path for any env beyond
    # the bounded PATH + LANG/LC_ALL the platform always provides.
    env: dict[str, str] = {}
    if ext.agent and ext.agent.env:
        var_re = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
        for key, value in ext.agent.env.items():
            env[key] = var_re.sub(lambda m: os.environ.get(m.group(1), ""), value)

    return ServiceManager(
        name=f"{ext.name}-agent",
        binary=cli,
        args=_agent_service_args(ext),
        env=env,
        interval_secs=ext.agent.heartbeat_interval if ext.agent else 0,
    )


def _agent_service_args(ext: Extension) -> list[str]:
    """Build the argv the systemd timer fires on each heartbeat tick.

    Reads ``[agent] heartbeat_command`` from the extension manifest — a
    space-separated string like ``"tidy health --json"`` that becomes a
    oneshot command. Callers MUST gate registration on
    ``ext.agent.is_registrable`` so agents without a declared
    heartbeat_command don't end up with a crash-looping invocation (the
    v0.9.0–v0.10.2 regression that motivated this design).
    """
    if ext.agent and ext.agent.heartbeat_command:
        return ext.agent.heartbeat_command.split()
    # Defensive: if caller failed to gate on is_registrable, emit a
    # command that will fail fast and obviously rather than loop.
    return ["--invalid-no-heartbeat-command-configured"]


def _get_service_status(ext: Extension) -> str:
    """Get the service status string for an agent."""

    mgr = _make_service_manager(ext)
    info = mgr.status()
    return info.status


def _find_agent(agents: list[Extension], name: str) -> Extension | None:
    """Find an agent by name (matches extension name or CLI noun)."""
    for ext in agents:
        if ext.name == name:
            return ext
        for cmd in ext.cli_commands:
            if cmd.noun == name:
                return ext
    return None


# ---------------------------------------------------------------------------
# Command handlers
# ---------------------------------------------------------------------------


def _consent_status_line(consent) -> str:
    """One-line summary of the recorded consent decision + how to change it."""
    cli = _cli_name()
    if not consent.decided:
        return f"not yet decided — run `{cli} agents register` to choose"
    if consent.opted_out:
        return f"opted out (no agents run) — `{cli} agents register` to enable"
    ver = f" · since {consent.decided_version}" if consent.decided_version else ""
    enabled = ", ".join(consent.enabled) or "(none)"
    return f"enabled: {enabled}{ver} — `{cli} agents register` to change"


#: How each non-applying host state reads to an operator, and what to do.
_SANDBOX_ABSENCE = {
    "unsandboxed:not-linux": (
        "this host is not Linux, so per-agent sandboxing is not available "
        "(ADR-036 D10 ships the hardened profile on systemd only)"
    ),
    "unsandboxed:no-systemd-run": (
        "systemd-run is not on PATH, so agents run unconfined; install systemd "
        "or accept that this host applies no sandbox"
    ),
    "unsandboxed:no-user-manager": (
        "no systemd user manager is reachable (XDG_RUNTIME_DIR / "
        "DBUS_SESSION_BUS_ADDRESS unset), so agents run unconfined"
    ),
}


def sandbox_status_lines(agents, *, host_state: str) -> list[str]:
    """What sandbox each agent gets, and whether it is actually in force.

    ADR-036 D10 requires declared relaxations to be auditable here: a
    relaxation visible only in a TOML file nobody opens is the runtime escape
    the decision set out to prevent.

    Two facts, and the second governs the first. WHAT each manifest declared
    is a property of the install. WHETHER any of it is applied is a property
    of the host, and on a host that cannot sandbox at all the declarations are
    inert. Printing them without saying so would let a reader take the list
    for a description of what is in force, which is the one wrong conclusion
    this surface can produce.
    """
    from axiom.agents.sandbox_spawn import APPLIED

    applied = host_state == APPLIED
    from axiom.infra.cli_format import section_header

    lines: list[str] = section_header("Sandbox (ADR-036 D10)").splitlines()

    if applied:
        lines.append("  Per-agent transient units; hardened defaults unless relaxed below.")
    else:
        why = _SANDBOX_ABSENCE.get(host_state, f"unavailable ({host_state})")
        lines.append(f"  \033[33mNOT APPLIED\033[0m — {why}.")

    relaxed = []
    for ext in agents:
        agent = getattr(ext, "agent", None)
        sandbox = getattr(agent, "sandbox", None) if agent is not None else None
        if sandbox is None:
            continue
        parts = []
        home = getattr(sandbox, "protect_home", None)
        if home and home != "read-only":
            parts.append(f"ProtectHome={home}")
        for path in getattr(sandbox, "read_write_paths", None) or []:
            parts.append(f"writable {path}")
        if parts:
            relaxed.append((getattr(ext, "name", "?"), parts))

    if relaxed:
        lines.append("")
        lines.append("  Declared relaxations (manifest-only; auditable before install):")
        for name, parts in relaxed:
            mark = "" if applied else "  (inert on this host)"
            lines.append(f"    {name:<18} {', '.join(parts)}{mark}")
    elif applied:
        lines.append("  No agent relaxes the defaults.")

    return lines


def autonomy_status_lines(autonomy_on: bool) -> list[str]:
    """The master gate, stated before anything else — in BOTH states.

    ``autonomy_registration_warning`` below shouts about the one incoherent
    pairing (on, but no timer). This line exists for the coherent-but-silent
    one: autonomy OFF while the screen reads "running", lists consented agents
    and their intervals, and shows last-run times — every line true, the whole
    implying that dispatch is happening. It is the first gate; consent is the
    second. A reader who does not know the first exists cannot explain why
    nothing has run for a month.
    """
    cli = _cli_name()
    if autonomy_on:
        return ["  Autonomy:  \033[32mON\033[0m — due agents below are dispatched"]
    return [
        "  Autonomy:  \033[33mOFF\033[0m — nothing dispatches, whatever "
        "consent or intervals say",
        f"             turn on with `{cli} settings --global set "
        "autonomy.enabled true`",
        "             global, not project: the service runs with no "
        "working directory",
    ]


def autonomy_registration_warning(autonomy_on: bool, service_status: str) -> str | None:
    """Warn when the setting says yes but nothing is registered to act on it.

    Autonomy is gated at runtime *and* at OS-timer registration. The pairing
    "enabled, but no timer" produces total silence: no dispatch, no error, no
    clue. That combination is the one state worth shouting about — every other
    pairing is coherent.
    """
    if autonomy_on and service_status == "not_installed":
        return (
            "autonomy is enabled but no background service is registered — "
            "nothing will dispatch. Run `axi agents register` to install the timer."
        )
    return None


def _cmd_status(args) -> int:
    agents = _surfaced_agent_extensions()  # listing surface -> brand-scoped
    if not agents:
        print("No agent extensions with lifecycle configuration found.")
        return 0

    # Background Service status — the single OS-level surface (Login Items / systemd timer).
    coord_mgr = _make_background_service_manager()
    coord_info = coord_mgr.status()
    coord_color_map = {
        "running": "\033[32m",
        "starting": "\033[33m",
        "stopped": "\033[33m",
        "failed": "\033[31m",
        "not_installed": "\033[90m",
        "unknown": "\033[90m",
    }
    coord_color = coord_color_map.get(coord_info.status, "")
    coord_label = "not installed" if coord_info.status == "not_installed" else coord_info.status
    coord_status_str = f"{coord_color}{coord_label}\033[0m" if coord_color else coord_label
    binary_name = _background_service_binary_name()

    from axiom.infra.cli_format import section_header

    print(section_header(f"Background Service: {binary_name}"))
    print(f"  Status:    {coord_status_str} ({coord_info.provider})")
    print(f"  Cadence:   every {_BACKGROUND_SERVICE_INTERVAL_SECS}s")

    autonomy_on = autonomy_enabled()
    for line in autonomy_status_lines(autonomy_on):
        print(line)

    warning = autonomy_registration_warning(autonomy_on, coord_info.status)
    if warning:
        print(f"  \033[33mWARNING:\033[0m   {warning}")
    print()

    # Consent — the operator's recorded decision about host-persistent agents,
    # and how to revise it. This is the surface for "what did I agree to?".
    from axiom.extensions.builtins.agents.consent import (
        load_consent,
        never_offered,
    )

    consent = load_consent()
    print(f"  Consent:   {_consent_status_line(consent)}")

    # Core by manifest and absent from the operator's list, so the service
    # does not dispatch them. The record cannot tell "declined" from
    # "shipped after I decided", so the platform neither enables them
    # behind the operator nor stays quiet.
    unoffered = never_offered(consent)
    if unoffered:
        print(
            f"  NOT DISPATCHED: {', '.join(sorted(unoffered))} — "
            f"core by manifest, absent from a decision made at "
            f"{consent.decided_version or 'an earlier version'}"
        )
        print(
            "               these are local-only by the core-tier rule; "
            f"`{_cli_name()} agents register` to decide"
        )
    print()
    approved = None if not consent.decided else set(consent.enabled)

    # Per-agent view — what the Background Service is dispatching, not what's
    # registered as an OS service (those are no longer per-agent).
    print(section_header("Agents (dispatched by Background Service)"))
    print(f"  {'Agent':<20} {'Startup':<10} {'Interval':<10} {'Last run':<20}")
    print(f"  {'-' * 20} {'-' * 10} {'-' * 10} {'-' * 20}")

    last_runs = _bg_last_runs()
    now = time.time()
    for ext in agents:
        interval = f"{ext.agent.heartbeat_interval}s"
        startup = ext.agent.startup
        last_run = last_runs.get(ext.name)
        if last_run is None:
            last_run_str = "—"
        else:
            elapsed = now - last_run
            last_run_str = _format_elapsed(elapsed) + " ago"
        # State, not a flag. `(not enabled)` printed beside a last-run time
        # said nothing about the relationship between them, and a reader has
        # to infer one — a real reader inferred "never enabled" for an agent
        # the same row showed had run 110 times. Four states, told apart:
        #
        #   never run    — no dispatch has ever happened
        #   STOPPED      — it ran, and no longer does; the date is the fact
        #                  that distinguishes this from "never"
        #   running      — enabled, and the service has dispatched it
        #   enabled      — approved, no dispatch recorded yet
        #
        # Reporting state a caller can act on is the point: an agent that
        # stopped on a date is a question with an answer, where "(not
        # enabled)" is a condition with no history.
        gated = approved is not None and ext.agent.is_registrable and ext.name not in approved
        if gated and last_run is None:
            note = "  \033[90mnever run — not dispatched\033[0m"
        elif gated:
            stopped = time.strftime("%Y-%m-%d", time.localtime(last_run))
            note = f"  \033[33mSTOPPED — ran until {stopped}, not dispatched since\033[0m"
        elif last_run is None:
            note = "  \033[90menabled — no run recorded yet\033[0m"
        else:
            note = ""
        print(f"  {ext.name:<20} {startup:<10} {interval:<10} {last_run_str:<20}{note}")

    # Two different things share the word "running", and showing only one
    # of them is what made this command misleading. An agent runs UNATTENDED
    # on a heartbeat; an extension is USED when a person or a harness calls
    # its capabilities. They move independently: `vault`'s heartbeat stopped
    # on 2026-09-21 while its verbs were still being invoked, and `secrets`
    # — the store people mean when they say "the vault" — has no agent at
    # all and so never appeared above.
    #
    # The ledger behind this has recorded every invocation all along,
    # including from an external harness over MCP. Nothing ever showed it.
    print()
    print(section_header("Capability use (who is calling, over which surface)"))
    try:
        from axiom.infra.capability_telemetry import access_ledger, default_state_dir

        ledger = access_ledger(state_dir=default_state_dir())
    except Exception:  # noqa: BLE001 — a status view must not fail on telemetry
        ledger = []
    # The ledger is PARTIAL and must say so. It records what passes through
    # `invoke_capability`, and roughly half the builtin CLIs do not route
    # there yet, so an absence here is not evidence that nothing happened.
    # Measured 2026-10-02: a day on which the operator used a verb shows
    # zero rows. A partial ledger presented as a total is how a reader
    # concludes something did not run.
    print(
        "  PARTIAL: records only what passes through invoke_capability. "
        "Verbs that dispatch directly are absent, so a gap here is not "
        "proof of no activity."
    )
    if not ledger:
        print("  no invocations recorded — telemetry may be disabled")
    else:
        from axiom.extensions.builtins.scidisplay.table_spec import tabulate

        table = tabulate(
            [
                {
                    "extension": r["extension"],
                    "last_used": _format_elapsed(now - r["last_ts"]) + " ago",
                    "calls": r["calls"],
                    # `mcp` is a harness rather than a person, and that is
                    # the distinction an operator is actually asking about.
                    "surfaces": ", ".join(
                        f"{k}:{v}" for k, v in sorted(r["surfaces"].items())
                    ),
                    "callers": ", ".join(r["principals"][:2]) or "—",
                }
                for r in ledger[:12]
            ],
            columns=(
                ("extension", "extension", True, "left"),
                ("last_used", "last used", True, "left"),
                ("calls", "calls", True, "right"),
                ("surfaces", "surfaces", True, "left"),
                ("callers", "callers", True, "left"),
            ),
            title="capability use",
            show_title=False,
            show_footer=False,
            page_size=max(len(ledger[:12]), 1),
        )
        for line in table["text"].splitlines():
            print(f"  {line}")

    # What sandbox those dispatches actually get (ADR-036 D10 requires the
    # declared relaxations to be auditable from this command).
    print()
    from axiom.agents.sandbox_spawn import sandbox_state

    for line in sandbox_status_lines(agents, host_state=sandbox_state()):
        print(line)

    # Watchers summary
    print()
    for ext in agents:
        if ext.agent.watchers:
            enabled = [w for w in ext.agent.watchers if w.enabled]
            if enabled:
                names = ", ".join(w.name for w in enabled)
                print(f"  {ext.name} watchers: {names}")

    print()
    return 0


def _bg_last_runs() -> dict[str, float]:
    """Read the background service's per-agent last-run timestamps."""
    from axiom.agents.background_service import StateStore, _state_path

    try:
        return StateStore(_state_path()).load()
    except Exception:
        return {}


def _format_elapsed(seconds: float) -> str:
    """Compact human-friendly elapsed-time formatter."""
    if seconds < 60:
        return f"{seconds:.0f}s"
    if seconds < 3600:
        return f"{seconds / 60:.0f}m"
    if seconds < 86400:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds / 86400:.1f}d"


def _cmd_start(args) -> int:
    """Start the per-slot Background Service (which dispatches all daemon agents).

    Pre-0.11.1 this command accepted an agent name to start an individual
    agent; post-0.11.1 there is exactly one Background Service per slot. The
    name argument is accepted but ignored (with a one-line note) so old
    muscle memory doesn't error out.
    """
    name = getattr(args, "name", None)
    if name:
        print(
            f"Note: post-0.11.1 there is exactly one Background Service per slot "
            f"(starting it; '{name}' would be dispatched by the Background Service)."
        )

    print("Starting Background Service...")
    results = register_all_daemon_agents()
    rc = 0
    for r in results:
        if r.agent_name.startswith("<legacy-cleanup:"):
            print(f"  Cleaned up legacy unit: {r.agent_name[16:-1]}")
        elif r.ok:
            print(f"  Background Service: running ({r.provider})")
        else:
            print(f"  Failed: {r.agent_name} — {r.error or 'unknown'}")
            rc = 1
    return rc


def _cmd_stop(args) -> int:
    """Stop the per-slot Background Service. Stops all agents because they're
    dispatched by the Background Service.
    """
    name = getattr(args, "name", None)
    if name:
        print(
            f"Note: post-0.11.1 there is exactly one Background Service per slot "
            f"(stopping it; '{name}' was dispatched by the Background Service)."
        )

    mgr = _make_background_service_manager()
    if mgr.stop():
        print("  background-service: stopped")
        return 0
    print("  background-service: failed to stop (may not be running)")
    return 1


# ---------------------------------------------------------------------------
# Informed-consent surface: describe each agent so the operator knows what
# they're granting host-persistent execution to before they enable it.
# ---------------------------------------------------------------------------


def _cli_name() -> str:
    try:
        from axiom.infra.branding import get_branding

        return (get_branding().cli_name or "axi").strip()
    except Exception:
        return "axi"


def _humanize_interval(secs: int) -> str:
    if secs % 3600 == 0 and secs >= 3600:
        return f"every {secs // 3600}h"
    if secs % 60 == 0 and secs >= 60:
        return f"every {secs // 60}m"
    return f"every {secs}s"


def _persona_summary(ext: Extension) -> str:
    """First prose paragraph of the agent's persona.md (best-effort, '' if none)."""
    try:
        for persona in sorted(ext.root.glob("agents/*/persona.md")):
            lines = persona.read_text(encoding="utf-8").splitlines()
            para: list[str] = []
            for line in lines:
                s = line.strip()
                if s.startswith("#") or s.startswith("---") or (not s and not para):
                    if para:
                        break
                    continue
                if not s and para:
                    break
                para.append(s)
            if para:
                return " ".join(para)
    except Exception:
        pass
    return ""


def _agent_brief(idx: int, ext: Extension) -> str:
    """One-line, list-friendly summary for the picker."""
    cadence = _humanize_interval(ext.agent.heartbeat_interval) if ext.agent else "?"
    desc = (ext.description or ext.name).rstrip(".")
    return f"  {idx}. {ext.name} — {desc}  · {cadence}"


def _print_agent_detail(ext: Extension) -> None:
    """Full drill-in detail: what it is, how often, and exactly what it runs."""
    cli = _cli_name()
    print(f"\n  {ext.name}")
    if ext.description:
        print(f"    {ext.description}")
    summary = _persona_summary(ext)
    if summary:
        print(f"    {summary[:400]}{'…' if len(summary) > 400 else ''}")
    if ext.agent:
        print(f"    Cadence : {_humanize_interval(ext.agent.heartbeat_interval)}")
        print(f"    Each tick runs: {cli} {ext.agent.heartbeat_command}")
    print(
        "    Safety  : reversible actions run autonomously; consequential ones "
        "ask first (ADR-045 D6)."
    )
    print()


def _cmd_info(args) -> int:
    """`axi agents info [name]` — learn what an agent does before enabling it."""
    name = getattr(args, "name", None)
    agents = [ext for ext in _discover_agent_extensions() if ext.agent and ext.agent.is_registrable]
    if name:
        match = next((e for e in agents if e.name == name), None)
        if match is None:
            print(f"Unknown agent: {name}")
            print(f"Available: {', '.join(e.name for e in agents)}")
            return 1
        agents = [match]
    if not agents:
        print("No registrable daemon agents found.")
        return 0
    for ext in agents:
        _print_agent_detail(ext)
    return 0


def _print_registration_results(results) -> int:
    rc = 0
    for r in results:
        if r.agent_name == TIDY_SUMMARY:
            if r.note:
                print(f"  {r.note}")
            if r.error:
                print(f"  {r.error}")
            continue
        if r.agent_name.startswith("<legacy-cleanup:"):
            # Legacy cleanup is success when error is empty; the
            # RegistrationResult.ok=False is misleading here because nothing
            # was meant to be "registered" — cleanup is removal, not install.
            label = r.agent_name[len("<legacy-cleanup:") : -1]
            if not r.error:
                print(f"  Cleaned up legacy unit: {label}")
            else:
                print(f"  Cleanup failed: {label} — {r.error}")
                rc = 1
        elif r.ok:
            print(f"  Registered: {r.agent_name} ({r.provider})")
        else:
            detail = r.error or "install or start failed"
            print(f"  Failed: {r.agent_name} — {detail}")
            rc = 1
    return rc


def _interactive_select(candidates: list[Extension]) -> tuple[list[str], bool]:
    """Prompt loop with per-agent drill-in. Returns (enabled, opted_out).

    Typing ``?N`` shows agent N's full detail then re-prompts, so the operator
    can learn about each agent before committing. Raises ``Deferred`` for
    "later" or a bare Enter, and ``ValueError`` for an answer that did not
    parse; both leave everything unchanged.

    Three things are said here that were not, because somebody meeting this for
    the first time could not answer it: what each agent would do, that "later"
    is an answer and that Enter is how to give it, and how to undo the thing
    being asked for. Agreeing to a service that survives reboots is reasonable
    only if you know how to stop it.
    """
    from axiom.extensions.builtins.agents.consent import parse_register_selection

    cli = _cli_name()
    names = [e.name for e in candidates]
    print("Daemon agents available as background services:")
    for i, ext in enumerate(candidates, 1):
        print(_agent_brief(i, ext))
    print()
    print("  Registering installs an operating-system task that survives reboots")
    print("  and runs on this machine. Undo any of it at any time with")
    print(f"  `{cli} agents stop <name>`, or all of it with `{cli} agents register --none`.")
    print("  Nothing is running now, and nothing is waiting on this answer.")
    while True:
        # Spelled as words rather than [a]ll / [n]one. The bracketed style hid
        # the answer that was missing: `[l]ater` does not read as "later" to
        # somebody scanning for permission to postpone, and postponing is what
        # they want.
        raw = input(
            "Enable which? all / none, never ask again / later, just press Enter / "
            "numbers e.g. 1,3 / ?N for details: "
        ).strip()
        if raw.startswith("?"):
            target = raw[1:].strip()
            if target.isdigit() and 1 <= int(target) <= len(candidates):
                _print_agent_detail(candidates[int(target) - 1])
            else:
                for ext in candidates:  # bare "?" -> describe them all
                    _print_agent_detail(ext)
            continue
        return parse_register_selection(raw, names)


def _apply_registration_decision(selected: list[str], opted_out: bool) -> int:
    """Record the consent decision, then install or tear down accordingly."""
    from axiom.extensions.builtins.agents.consent import record_decision

    record_decision(enabled=selected, opted_out=opted_out)
    if opted_out or not selected:
        # Opted out / nothing chosen: ensure no background service lingers.
        try:
            _make_background_service_manager().uninstall()
        except Exception:
            pass
        print("Opted out — no agent background services will run.")
        return 0
    print(f"Enabling: {', '.join(selected)}")
    print("Registering Background Service...")
    return _print_registration_results(register_all_daemon_agents())


def run_interactive_registration() -> int:
    """Discover candidates, run the informed picker, apply the decision.

    Shared by `agents register` (TTY) and the startup prompt's "yes" path so
    granting host-persistent execution always goes through the same informed,
    à-la-carte surface (with ?N drill-in) — never a blind enable-all.
    """
    candidates = [
        ext for ext in _discover_agent_extensions() if ext.agent and ext.agent.is_registrable
    ]
    if not candidates:
        print("No daemon agents to register.")
        return 0
    return run_interactive_registration_over(candidates)


def run_interactive_registration_over(candidates: list[Extension]) -> int:
    """The picker over an explicit candidate list — the seam discovery hides.

    Separated so the prompt's wording can be exercised without a discovery
    walk. What it says is the part that failed, so it is the part that needs a
    test.
    """
    from axiom.extensions.builtins.agents.consent import Deferred

    try:
        selected, opted_out = _interactive_select(candidates)
    except Deferred:
        # Whichever way this goes, say what just happened. Not knowing was the
        # defect: pressing Enter left somebody unable to tell whether he had
        # opted out, which is worse than not deciding because he thought he had.
        cli = _cli_name()
        print("Nothing changed, and the offer comes back next time.")
        print(f"  Decide whenever you like with `{cli} agents register`.")
        return 0
    except (ValueError, EOFError, KeyboardInterrupt):
        print("No changes.")
        return 0
    return _apply_registration_decision(selected, opted_out)


def _cmd_register(args) -> int:
    """Register daemon agents as background services — consent-gated.

    Never installs without an explicit choice: ``--all`` / ``--agents`` /
    ``--none``, an interactive picker (with ``?N`` drill-in) on a TTY, or — when
    non-interactive with no flags — a detect-and-instruct listing that installs
    nothing.
    """
    candidates = [
        ext for ext in _discover_agent_extensions() if ext.agent and ext.agent.is_registrable
    ]
    if not candidates:
        print("No daemon agents to register.")
        return 0
    names = [e.name for e in candidates]

    if getattr(args, "all", False):
        return _apply_registration_decision(list(names), False)
    if getattr(args, "none", False):
        return _apply_registration_decision([], True)
    if getattr(args, "agents", None):
        requested = [a.strip() for a in args.agents.split(",") if a.strip()]
        unknown = [a for a in requested if a not in names]
        if unknown:
            print(f"Unknown agent(s): {', '.join(unknown)}")
            print(f"Available: {', '.join(names)}")
            return 1
        return _apply_registration_decision(requested, False)
    if sys.stdin.isatty() and sys.stdout.isatty():
        return run_interactive_registration()

    # Non-interactive, no flag: never install silently — list + instruct.
    cli = _cli_name()
    print("Daemon agents available as background services:")
    for i, ext in enumerate(candidates, 1):
        print(_agent_brief(i, ext))
    print(f"\n  {cli} agents info [name]       learn what each agent does")
    print(f"  {cli} agents register --all     enable all")
    print(f"  {cli} agents register --agents <a,b>   enable a subset")
    print(f"  {cli} agents register --none    opt out (no startup prompt)")
    return 0


def _cmd_unregister(args) -> int:
    """Unregister the per-slot Background Service + clean up any legacy per-agent units."""
    name = getattr(args, "name", None)
    if name:
        print(
            f"Note: post-0.11.1 there is exactly one Background Service per slot "
            f"(unregistering it; '{name}' was dispatched by the Background Service)."
        )

    rc = 0
    cleanup = _cleanup_legacy_per_agent_services()
    for r in cleanup:
        print(
            f"  Cleaned up legacy unit: {r.agent_name[16:-1] if r.agent_name.startswith('<legacy-cleanup:') else r.agent_name}"
        )

    mgr = _make_background_service_manager()
    if mgr.uninstall():
        print("  Unregistered: background-service")
    else:
        print("  Failed to unregister background-service")
        rc = 1
    return rc


def _cmd_logs(args) -> int:
    from axiom.infra.paths import get_user_state_dir

    agents = _discover_agent_extensions()
    name = getattr(args, "name", None)

    if name:
        ext = _find_agent(agents, name)
        if ext is None:
            print(f"Unknown agent: {name}")
            return 1
        agents = [ext]

    services_dir = get_user_state_dir() / "services"
    for ext in agents:
        stdout_log = services_dir / f"{ext.name}-agent.stdout.log"
        stderr_log = services_dir / f"{ext.name}-agent.stderr.log"

        print(f"--- {ext.name} ---")
        for log_path in (stdout_log, stderr_log):
            if log_path.exists():
                lines = log_path.read_text(encoding="utf-8").splitlines()
                for line in lines[-20:]:
                    print(f"  {line}")
            else:
                print(f"  No log: {log_path.name}")
        print()

    return 0


# ---------------------------------------------------------------------------
# CLI parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=f"{_cli_name()} agents",
        description="Manage always-on agent services",
        epilog=(
            "Full on/off runbook (two gates, verify, field notes): "
            f"{Path(__file__).with_name('README.md')}"
        ),
    )
    sub = parser.add_subparsers(dest="action")

    sub.add_parser("status", help="Show agent service status")

    start_p = sub.add_parser("start", help="Start one or all agents")
    start_p.add_argument("name", nargs="?", help="Agent name (omit for all)")

    stop_p = sub.add_parser("stop", help="Stop one or all agents")
    stop_p.add_argument("name", nargs="?", help="Agent name (omit for all)")

    info_p = sub.add_parser("info", help="Describe agents (what they do) before enabling them")
    info_p.add_argument("name", nargs="?", help="Agent name (omit for all)")

    reg_p = sub.add_parser(
        "register", help="Register daemon agents as background services (consent-gated)"
    )
    reg_p.add_argument("--all", action="store_true", help="Enable all daemon agents")
    reg_p.add_argument(
        "--none",
        "--opt-out",
        dest="none",
        action="store_true",
        help="Opt out — install nothing and don't prompt at startup",
    )
    reg_p.add_argument(
        "--agents",
        metavar="A,B",
        help="Comma-separated subset to enable (à la carte)",
    )

    unreg_p = sub.add_parser("unregister", help="Remove service registrations")
    unreg_p.add_argument("name", nargs="?", help="Agent name (omit for all)")

    logs_p = sub.add_parser("logs", help="Tail agent service logs")
    logs_p.add_argument("name", nargs="?", help="Agent name (omit for all)")

    roster_p = sub.add_parser(
        "roster", help="List every agent with its role, domain, owning extension and tools"
    )
    roster_p.add_argument("--json", action="store_true", help="Print the full records as JSON")

    ask_p = sub.add_parser(
        "ask",
        help="Ask a subject-matter-expert agent to do something, and print its answer",
    )
    ask_p.add_argument("agent", help="Agent to address, e.g. rivet, tidy, triage")
    ask_p.add_argument("request", nargs="+", help="What to ask it to do")

    return parser


def _cmd_roster(args) -> int:
    """CLI face of `agents.roster` — the same records the MCP tool returns."""
    import json
    import logging

    from axiom.extensions.builtins.agents import skills as agent_skills
    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
    from axiom.infra.skills import SkillContext

    registry = agent_skills.bind_default()
    ctx = SkillContext(
        registry=registry,
        state_dir=get_user_state_dir(),
        logger=logging.getLogger("axi.agents"),
        user_prompt=None,
    )
    result = invoke_capability(registry, "agents.roster", {}, ctx, surface=CLI_SURFACE)
    payload = getattr(result, "value", None) or {}
    records = payload.get("records") or []
    if getattr(args, "json", False):
        print(json.dumps(records, indent=2, sort_keys=True))
        return 0 if result.ok else 1
    for r in records:
        print(f"{r['display']:<8} @{r['handle']:<8} {r['role']}")
        print(f"         owns: {r['domain']}")
        print(f"         extension: {', '.join(r['extensions']) or '-'}"
              f"   tools: {len(r.get('tools') or [])}")
        if r.get("asks"):
            print(f"         ask: {'; '.join(r['asks'])}")
    print(f"\n{_cli_name()} agents ask <handle> \"<request>\"  to consult one.")
    return 0 if result.ok else 1


def _cmd_ask(args) -> int:
    """Address an agent directly and print what it says.

    Before this, a persona could only be reached from inside a chat session,
    which is why nobody noticed RIVET had not run in 23 days: the agent whose
    job is watching CI could not be asked about CI. An addressable roster is
    the difference between seven cron jobs and a team.
    """
    import logging

    from axiom.extensions.builtins.agents import skills as agent_skills
    from axiom.infra.paths import get_user_state_dir
    from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
    from axiom.infra.skills import SkillContext

    # Through the chokepoint, not around it: the authority gate, the action
    # audit and the capability telemetry all live in `invoke_capability`, and a
    # delegation surface is the last thing that should sit outside them. "Which
    # agent was asked to do what, by whom" is the question an audit answers.
    registry = agent_skills.bind_default()
    ctx = SkillContext(
        registry=registry,
        state_dir=get_user_state_dir(),
        logger=logging.getLogger("axi.agents"),
        user_prompt=None,
    )
    params = {"agent": args.agent, "request": " ".join(args.request).strip()}
    result = invoke_capability(registry, "agents.ask", params, ctx, surface=CLI_SURFACE)

    payload = getattr(result, "value", None) or {}
    if not payload.get("ok", False):
        print(f"✗ {payload.get('error', 'delegation failed')}")
        if payload.get("did_you_mean"):
            print(f"  did you mean: {', '.join(payload['did_you_mean'])}")
        return 2
    print(payload["answer"])
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not args.action:
        args.action = "status"

    handlers = {
        "status": _cmd_status,
        "start": _cmd_start,
        "stop": _cmd_stop,
        "info": _cmd_info,
        "register": _cmd_register,
        "unregister": _cmd_unregister,
        "logs": _cmd_logs,
        "ask": _cmd_ask,
        "roster": _cmd_roster,
    }

    handler = handlers.get(args.action)
    if handler is None:
        parser.print_help()
        return 1

    return handler(args)


if __name__ == "__main__":
    sys.exit(main())
