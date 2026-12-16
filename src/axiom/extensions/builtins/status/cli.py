# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""CLI handler for `axi status` — system health dashboard.

Usage:
    axi status              Show all service health
    axi status --db         Check database only
    axi status --api        Check API server only
    axi status --services   Check all background services
    axi status --watch      Continuously monitor (refresh every 5s)
    axi status --json       Output as JSON (for automation)
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

from axiom.infra.cli_format import Glyph, section_header, separator
from axiom.llm.local_models import QUICK as _QUICK_MODEL  # ADR-140
from axiom.llm.local_models import QUICK_SETTING as _QUICK_SETTING


def _brand_cli() -> str:
    """The command the operator actually typed.

    These lines said "axi" unconditionally, so a consumer distribution's CLI
    told the operator to run a command that does not exist on their machine.
    """
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name
    except Exception:  # noqa: BLE001
        return "axi"


class HealthStatus(Enum):
    """Health status levels."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"
    UNKNOWN = "unknown"


@dataclass
class ServiceHealth:
    """Health status of a single service."""

    name: str
    status: HealthStatus
    message: str
    latency_ms: float | None = None
    details: dict = field(default_factory=dict)
    checked_at: str = ""

    def __post_init__(self):
        if not self.checked_at:
            self.checked_at = datetime.now(UTC).isoformat()

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "status": self.status.value,
            "message": self.message,
            "latency_ms": self.latency_ms,
            "details": self.details,
            "checked_at": self.checked_at,
        }

    @property
    def icon(self) -> str:
        from axiom.infra.cli_format import Glyph

        return {
            HealthStatus.HEALTHY: Glyph.OK,
            HealthStatus.DEGRADED: Glyph.WARN,
            HealthStatus.UNHEALTHY: Glyph.FAIL,
            HealthStatus.UNKNOWN: Glyph.UNKNOWN,
        }.get(self.status, Glyph.UNKNOWN)

    @property
    def color_code(self) -> str:
        """ANSI color codes."""
        colors = {
            HealthStatus.HEALTHY: "\033[92m",  # Green
            HealthStatus.DEGRADED: "\033[93m",  # Yellow
            HealthStatus.UNHEALTHY: "\033[91m",  # Red
            HealthStatus.UNKNOWN: "\033[90m",  # Gray
        }
        return colors.get(self.status, "")


@dataclass
class SystemHealth:
    """Aggregated system health."""

    services: list[ServiceHealth] = field(default_factory=list)
    overall: HealthStatus = HealthStatus.UNKNOWN
    checked_at: str = ""

    def __post_init__(self):
        if not self.checked_at:
            self.checked_at = datetime.now(UTC).isoformat()

    def compute_overall(self) -> None:
        """Compute overall health from services."""
        if not self.services:
            self.overall = HealthStatus.UNKNOWN
            return

        statuses = [s.status for s in self.services]

        # Worst determinable state wins, and UNKNOWN is not a state — it means
        # "could not determine", which is not evidence of anything.
        #
        # This used to require EVERY service to be HEALTHY before saying so, so
        # a machine with a working database, a working provider and an optional
        # server deliberately not running reported ❓ UNKNOWN. A verdict that
        # says "unknown" while everything measured is fine is one people learn
        # to ignore, which costs you the times it is real.
        if any(s == HealthStatus.UNHEALTHY for s in statuses):
            self.overall = HealthStatus.UNHEALTHY
        elif any(s == HealthStatus.DEGRADED for s in statuses):
            self.overall = HealthStatus.DEGRADED
        elif any(s == HealthStatus.HEALTHY for s in statuses):
            self.overall = HealthStatus.HEALTHY
        else:
            self.overall = HealthStatus.UNKNOWN

    def to_dict(self) -> dict:
        return {
            "overall": self.overall.value,
            "services": [s.to_dict() for s in self.services],
            "checked_at": self.checked_at,
        }


# A probe that accepts and then says nothing used to be waited out for five
# seconds, and the probes run one after another. Two of those, in front of
# building the tool surface, is how `axi status` spent a caller's whole 15s
# and got killed before it printed. One second tells "down" from "slow", and
# it is a budget for the service, not for each of its addresses.
_PROBE_S = 1.0


def _port_accepts(host: str, port: int, timeout: float = _PROBE_S) -> bool:
    """Whether ``host:port`` accepts a TCP connection within ``timeout`` total.

    ``socket.create_connection`` applies its timeout to every address, so a
    name that resolves to a silent IPv6 and a silent IPv4 costs the timeout
    twice. This spends the budget once across all of them.
    """
    deadline = time.monotonic() + timeout
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    for family, socktype, proto, _canon, sockaddr in infos:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(remaining)
            if sock.connect_ex(sockaddr) == 0:
                return True
        except OSError:
            continue
        finally:
            sock.close()
    return False


class HealthChecker:
    """Checks health of platform services."""

    def __init__(self, repo_root: Path | None = None):
        from axiom import REPO_ROOT

        self.repo_root = repo_root or REPO_ROOT

    def check_all(self) -> SystemHealth:
        """Check all services, together, and report them in a fixed order.

        Each check waits on its own service (a probe, a connect timeout), so run one after another
        status took the sum of every silent service's wait. Run together it takes about as long as
        the slowest one. A check that raises is reported as that service's failure; it never takes
        the rest of the report down.
        """
        from concurrent.futures import ThreadPoolExecutor

        checks = (
            # LLM and routing — most important for new users
            self.check_llm_providers,
            self.check_ollama,
            self.check_routing,
            # Infrastructure
            self.check_database,
            self.check_api_server,
            self.check_sense_server,
            self.check_mcp_server,
            self.check_mo,
            self.check_disk_ladder,
        )

        def run(check) -> ServiceHealth:
            try:
                return check()
            except Exception as exc:  # noqa: BLE001 - one broken probe is that service's failure
                label = check.__name__.removeprefix("check_").replace("_", " ")
                return ServiceHealth(
                    name=label, status=HealthStatus.UNHEALTHY, message=f"the check failed: {exc}"
                )

        health = SystemHealth()
        with ThreadPoolExecutor(max_workers=len(checks), thread_name_prefix="status-check") as pool:
            futures = [pool.submit(run, check) for check in checks]
            health.services.extend(f.result() for f in futures)

        health.compute_overall()
        return health

    def check_llm_providers(self) -> ServiceHealth:
        """Check if any LLM providers are configured and reachable."""
        try:
            from axiom.infra.gateway import Gateway

            gw = Gateway()

            if not gw.providers:
                return ServiceHealth(
                    name="LLM Providers",
                    status=HealthStatus.UNHEALTHY,
                    message="No providers configured",
                    details={
                        "fix": f"Set ANTHROPIC_API_KEY or OPENAI_API_KEY, then run `{_brand_cli()} config`",
                    },
                )

            # The gateway's own definition of usable: a key, or no key needed.
            # Checking `p.api_key` alone failed every keyless provider — a
            # local server, a self-hosted endpoint — and reported the whole
            # system UNHEALTHY while it was serving requests perfectly well.
            available = [p for p in gw.providers if p.is_usable]
            unavailable = [p for p in gw.providers if not p.is_usable]

            if not available:
                return ServiceHealth(
                    name="LLM Providers",
                    status=HealthStatus.UNHEALTHY,
                    message=f"{len(unavailable)} configured but no API keys set",
                    details={
                        "providers": [p.name for p in unavailable],
                        "fix": "Set the API key env var for at least one provider",
                    },
                )

            names = [p.name for p in available]
            vpn_providers = [p for p in available if getattr(p, "requires_vpn", False)]
            vpn_reachable = []
            vpn_unreachable = []
            for p in vpn_providers:
                if gw._check_vpn(p):
                    vpn_reachable.append(p.name)
                else:
                    vpn_unreachable.append(p.name)

            details: dict = {"providers": names}
            if vpn_reachable:
                details["vpn_reachable"] = vpn_reachable
            if vpn_unreachable:
                details["vpn_unreachable"] = vpn_unreachable

            status = HealthStatus.HEALTHY
            msg = f"{len(available)} provider{'s' if len(available) != 1 else ''} ready"
            if vpn_unreachable:
                status = HealthStatus.DEGRADED
                msg += f" ({', '.join(vpn_unreachable)} unreachable)"

            return ServiceHealth(
                name="LLM Providers",
                status=status,
                message=msg,
                details=details,
            )

        except Exception as e:
            return ServiceHealth(
                name="LLM Providers",
                status=HealthStatus.UNKNOWN,
                message=str(e)[:50],
            )

    def check_ollama(self) -> ServiceHealth:
        """Check if Ollama is running for local routing classification."""
        import urllib.request

        start = time.time()
        try:
            # urlopen is the probe. A TCP pre-check in front of it reported
            # "not running" on a machine where the test (and a caller) had
            # replaced urlopen and Ollama was answering through that.
            req = urllib.request.Request("http://localhost:11434/api/tags")
            with urllib.request.urlopen(req, timeout=_PROBE_S) as resp:
                data = json.loads(resp.read())
            latency = (time.time() - start) * 1000

            models = [m.get("name", "") for m in data.get("models", [])]
            # Check if the configured routing model is available
            try:
                from axiom.extensions.builtins.settings.store import SettingsStore

                wanted = SettingsStore().get(_QUICK_SETTING, _QUICK_MODEL)
            except Exception:
                wanted = _QUICK_MODEL

            has_model = any(wanted.split(":")[0] in m for m in models)

            if has_model:
                return ServiceHealth(
                    name="Ollama (local classifier)",
                    status=HealthStatus.HEALTHY,
                    message=f"Running, {wanted} available",
                    latency_ms=latency,
                    details={"models": models[:5], "routing_model": wanted},
                )
            else:
                return ServiceHealth(
                    name="Ollama (local classifier)",
                    status=HealthStatus.DEGRADED,
                    message=f"Running but {wanted} not pulled",
                    latency_ms=latency,
                    details={
                        "models": models[:5],
                        "routing_model": wanted,
                        "fix": f"ollama pull {wanted}",
                    },
                )

        except Exception:
            return ServiceHealth(
                name="Ollama (local classifier)",
                status=HealthStatus.DEGRADED,
                message="Not running (routing uses keyword-only fallback)",
                details={
                    "note": "Optional — improves export-control classification accuracy",
                    "fix": "brew install ollama && ollama serve",
                },
            )

    def check_routing(self) -> ServiceHealth:
        """Check routing configuration and sensitivity."""
        try:
            from axiom.extensions.builtins.settings.store import SettingsStore

            store = SettingsStore()
            sensitivity = store.get("routing.sensitivity", "balanced")
            vpn_policy = store.get("routing.on_vpn_unavailable", "warn")

            return ServiceHealth(
                name="Routing",
                status=HealthStatus.HEALTHY,
                message=f"sensitivity={sensitivity}, on_vpn_unavailable={vpn_policy}",
                details={
                    "sensitivity": sensitivity,
                    "on_vpn_unavailable": vpn_policy,
                },
            )
        except Exception:
            return ServiceHealth(
                name="Routing",
                status=HealthStatus.HEALTHY,
                message="Using defaults (sensitivity=balanced, on_vpn_unavailable=warn)",
            )

    def check_database(self) -> ServiceHealth:
        """Check PostgreSQL database connectivity."""
        try:
            from axiom.infra import node_functions as _nf

            _cfg = _nf.load()
            if not _nf.needs_database(_cfg):
                # A role node whose functions keep no state in the database
                # (a collector, say) runs without one. Calling it unhealthy for
                # that read as a fault on every such node.
                return ServiceHealth(
                    name="PostgreSQL",
                    status=HealthStatus.HEALTHY,
                    message=f"not used by this node's role ({', '.join(_cfg.functions)})",
                )
        except Exception:  # noqa: BLE001 - an unreadable role falls through to the real check
            pass
        db_url = os.environ.get(
            "AXIOM_DB_URL", "postgresql+psycopg2://axiom:axiom@localhost:5432/axiom_db"
        )

        start = time.time()

        try:
            import psycopg2  # type: ignore[import-not-found]

            from axiom.infra.db import libpq_url

            # The platform URL names its SQLAlchemy driver. libpq rejects that
            # spelling before connecting, so this check used to report
            # "invalid dsn" for a database that was simply down. connect_timeout
            # only covers the handshake; a query that waits on a lock does not,
            # and status sat there until its caller gave up. One second for the
            # query, two for the handshake (libpq's own minimum).
            conn = psycopg2.connect(
                libpq_url(db_url),
                connect_timeout=2,
                options="-c statement_timeout=1000",
            )
            cursor = conn.cursor()

            # Check basic connectivity
            cursor.execute("SELECT 1")

            # Get version
            cursor.execute("SELECT version()")
            version_row = cursor.fetchone()
            pg_version = version_row[0].split()[1] if version_row else "unknown"

            # Check pgvector
            cursor.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            row = cursor.fetchone()
            pgvector_version = row[0] if row else None

            # Get table counts
            cursor.execute("""
                SELECT
                    (SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = 'public')
            """)
            count_row = cursor.fetchone()
            table_count = count_row[0] if count_row else 0

            conn.close()
            latency = (time.time() - start) * 1000

            return ServiceHealth(
                name="PostgreSQL",
                status=HealthStatus.HEALTHY,
                message="Connected",
                latency_ms=latency,
                details={
                    "version": pg_version,
                    "pgvector": pgvector_version or "not installed",
                    "tables": table_count,
                    "url": self._mask_url(db_url),
                },
            )

        except ImportError:
            return ServiceHealth(
                name="PostgreSQL",
                status=HealthStatus.UNKNOWN,
                message="psycopg2 not installed",
                details={"fix": "pip install psycopg2-binary"},
            )
        except Exception as e:
            latency = (time.time() - start) * 1000
            error_msg = str(e).split("\n", maxsplit=1)[0][:80]

            # Check if it's just not running vs connection refused
            if "could not connect" in str(e).lower() or "connection refused" in str(e).lower():
                return ServiceHealth(
                    name="PostgreSQL",
                    status=HealthStatus.UNHEALTHY,
                    message="Not running",
                    latency_ms=latency,
                    details={
                        "error": error_msg,
                        "fix": f"{_brand_cli()} db up",
                    },
                )

            return ServiceHealth(
                name="PostgreSQL",
                status=HealthStatus.UNHEALTHY,
                message=f"Error: {error_msg}",
                latency_ms=latency,
            )

    def check_api_server(self, host: str = "localhost", port: int = 8000) -> ServiceHealth:
        """Check main API server (future web/mobile backend)."""
        url = f"http://{host}:{port}"

        import urllib.error
        import urllib.request

        start = time.time()

        # First check if port is open. One second across every address, not
        # two seconds on whichever address getaddrinfo returned first.
        try:
            if not _port_accepts(host, port):
                return ServiceHealth(
                    name="API Server",
                    status=HealthStatus.UNKNOWN,
                    message=f"Not running (port {port})",
                    details={"port": port, "note": "API server not yet implemented"},
                )

            # Port is open, try HTTP health check
            try:
                import urllib.request

                req = urllib.request.Request(f"{url}/health", method="GET")
                req.add_header("Accept", "application/json")

                with urllib.request.urlopen(req, timeout=_PROBE_S) as resp:
                    latency = (time.time() - start) * 1000
                    data = json.loads(resp.read().decode())

                    return ServiceHealth(
                        name="API Server",
                        status=HealthStatus.HEALTHY,
                        message="Running",
                        latency_ms=latency,
                        details={"url": url, "response": data},
                    )

            except urllib.error.HTTPError as e:
                latency = (time.time() - start) * 1000
                return ServiceHealth(
                    name="API Server",
                    status=HealthStatus.DEGRADED,
                    message=f"HTTP {e.code}",
                    latency_ms=latency,
                    details={"url": url, "error": str(e)},
                )
            except TimeoutError:
                # Accepted the connection and then said nothing. That is not
                # "running, but no /health": we never got a response to read.
                return ServiceHealth(
                    name="API Server",
                    status=HealthStatus.UNKNOWN,
                    message=f"No answer (port {port})",
                    details={"port": port},
                )
            except Exception:
                latency = (time.time() - start) * 1000
                return ServiceHealth(
                    name="API Server",
                    status=HealthStatus.DEGRADED,
                    message="Running but no /health endpoint",
                    latency_ms=latency,
                    details={"url": url},
                )

        except Exception:
            return ServiceHealth(
                name="API Server",
                status=HealthStatus.UNKNOWN,
                message="Not running",
                details={"port": port, "note": "API server not yet implemented"},
            )

    def check_sense_server(self, host: str = "localhost", port: int = 8765) -> ServiceHealth:
        """Check Sense inbox server."""
        import urllib.error
        import urllib.request

        url = f"http://{host}:{port}"

        start = time.time()

        try:
            if not _port_accepts(host, port):
                raise urllib.error.URLError("signal server is not accepting connections")
            req = urllib.request.Request(f"{url}/status", method="GET")

            with urllib.request.urlopen(req, timeout=_PROBE_S) as resp:
                latency = (time.time() - start) * 1000
                resp.read().decode()

                return ServiceHealth(
                    name="Signal Server",
                    status=HealthStatus.HEALTHY,
                    message="Running",
                    latency_ms=latency,
                    details={"url": url, "port": port},
                )

        except (TimeoutError, urllib.error.URLError):
            return ServiceHealth(
                name="Signal Server",
                status=HealthStatus.UNKNOWN,
                message=f"Not running (port {port})",
                details={
                    "port": port,
                    "fix": f"{_brand_cli()} signal serve &",
                },
            )
        except Exception as e:
            return ServiceHealth(
                name="Signal Server",
                status=HealthStatus.UNHEALTHY,
                message=str(e)[:50],
                details={"port": port},
            )

    def check_mcp_server(self) -> ServiceHealth:
        """Check MCP server status.

        Reports what the server actually offers rather than whether a module
        imports. The old check imported `axiom.mcp_server`, a path that no
        longer exists — the server lives under the mcp extension — so it
        reported "Not installed, pip install mcp" on machines where `mcp` was
        installed and serving sixteen tools. A health check that names a
        remedy which cannot help is worse than one that says nothing.
        """
        start = time.time()
        try:
            from axiom.extensions.builtins.mcp.cli import _load_or_build_surface

            surface = _load_or_build_surface()
            latency = (time.time() - start) * 1000
            tools = len(surface.tools)
            if not tools:
                return ServiceHealth(
                    name="MCP Server",
                    status=HealthStatus.DEGRADED,
                    message="No tools published",
                    latency_ms=latency,
                    details={"fix": f"{_brand_cli()} mcp regenerate"},
                )
            return ServiceHealth(
                name="MCP Server",
                status=HealthStatus.HEALTHY,
                message=(
                    f"{tools} tool{'s' if tools != 1 else ''} "
                    f"from {len(surface.sources)} contributors (on-demand)"
                ),
                latency_ms=latency,
                details={"mode": "stdio", "tools": tools},
            )
        except ImportError as e:
            return ServiceHealth(
                name="MCP Server",
                status=HealthStatus.UNKNOWN,
                message="Not installed",
                details={"error": str(e), "fix": "pip install mcp"},
            )
        except Exception as e:
            return ServiceHealth(
                name="MCP Server",
                status=HealthStatus.DEGRADED,
                message=str(e)[:50],
            )

    def check_disk_ladder(self) -> ServiceHealth:
        """The disk-pressure ladder, as the node timer last measured it (one line).

        Reads the saved reading rather than probing: the probes ask the cluster
        API and the runtime, and ``status`` must stay fast. A reading older than
        the timer's period is shown as stale, not as healthy.
        """
        name = "Disk ladder"
        try:
            from axiom.extensions.builtins.hygiene import disk_ladder, disk_probes

            last = disk_ladder.last_status(disk_probes.state_path())
        except Exception as e:  # noqa: BLE001 - a status row never breaks status
            return ServiceHealth(name=name, status=HealthStatus.UNKNOWN, message=str(e)[:60])
        if last is None:
            return ServiceHealth(
                name=name,
                status=HealthStatus.UNKNOWN,
                message=f"not measured yet ({_brand_cli()} hygiene stat disk)",
            )
        rung = last["rung"]
        status = {
            "ok": HealthStatus.HEALTHY,
            "warn": HealthStatus.DEGRADED,
            "page": HealthStatus.UNHEALTHY,
            "critical": HealthStatus.UNHEALTHY,
        }.get(rung, HealthStatus.UNKNOWN)
        message = last["summary"] or rung
        if last["stale"]:
            message = f"stale since {last['checked_at']}: {message}"
            if status == HealthStatus.HEALTHY:
                status = HealthStatus.UNKNOWN
        return ServiceHealth(
            name=name,
            status=status,
            message=message,
            details={"rung": rung, "checked_at": last["checked_at"], "stale": last["stale"]},
        )

    def check_mo(self) -> ServiceHealth:
        """Check KEEL scratch space health."""
        start = time.time()
        try:
            from axiom.extensions.builtins.hygiene import manager

            mgr = manager()
            info = mgr.status()
            latency = (time.time() - start) * 1000

            if not info.get("writable"):
                return ServiceHealth(
                    name="KEEL (Scratch)",
                    status=HealthStatus.UNHEALTHY,
                    message="Scratch dir not writable",
                    latency_ms=latency,
                    details={"base_dir": info.get("base_dir", "unknown")},
                )

            disk_pct = info.get("disk_used_pct", 0)
            active = info.get("active_entries", 0)
            free = info.get("disk_free_bytes", 0)

            if disk_pct >= 95:
                status = HealthStatus.UNHEALTHY
                message = f"Disk critical ({disk_pct}% used)"
            elif disk_pct >= 80:
                status = HealthStatus.DEGRADED
                message = f"Disk pressure ({disk_pct}% used)"
            else:
                status = HealthStatus.HEALTHY
                message = f"{active} entries, {self._format_bytes(free)} free"

            return ServiceHealth(
                name="KEEL (Scratch)",
                status=status,
                message=message,
                latency_ms=latency,
                details={
                    "base_dir": info.get("base_dir"),
                    "active_entries": active,
                    "disk_used_pct": disk_pct,
                },
            )

        except ImportError:
            return ServiceHealth(
                name="KEEL (Scratch)",
                status=HealthStatus.UNKNOWN,
                message="KEEL module not installed",
            )
        except Exception as e:
            return ServiceHealth(
                name="KEEL (Scratch)",
                status=HealthStatus.UNKNOWN,
                message=str(e)[:50],
            )

    @staticmethod
    def _format_bytes(n: int) -> str:
        for unit in ("B", "KB", "MB", "GB"):
            if abs(n) < 1024:
                return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
            n = int(n / 1024)
        return f"{n:.1f} TB"

    def _mask_url(self, url: str) -> str:
        """Mask password in URL."""
        import re

        return re.sub(r":[^:@]+@", ":****@", url)


def format_health_table(health: SystemHealth, use_color: bool = True) -> str:
    """Format health status as a table."""
    reset = "\033[0m" if use_color else ""
    bold = "\033[1m" if use_color else ""

    lines = []
    from axiom.infra.branding import get_branding

    product = get_branding().product_name
    lines.append(section_header(f"{bold}{product} System Health{reset}", width=50))

    for svc in health.services:
        color = svc.color_code if use_color else ""
        # The single place a latency is rendered. Messages must not carry
        # their own: four of them did, and every one printed "(29ms) (29ms)".
        latency_str = f" ({svc.latency_ms:.0f}ms)" if svc.latency_ms else ""
        lines.append(f"  {color}{svc.icon}{reset} {svc.name}: {svc.message}{latency_str}")

        # Show important details
        if svc.details:
            if svc.status == HealthStatus.UNHEALTHY and "fix" in svc.details:
                lines.append(f"      Fix: {svc.details['fix']}")
            elif svc.status == HealthStatus.HEALTHY:
                if "version" in svc.details:
                    lines.append(f"      Version: {svc.details['version']}")
                if "pgvector" in svc.details and svc.details["pgvector"] != "not installed":
                    lines.append(f"      pgvector: {svc.details['pgvector']}")

    # Connections section
    try:
        from axiom.infra.connections import format_status_section

        conn_output = format_status_section()
        if conn_output and "No connections" not in conn_output:
            lines.append(separator("-", width=50))
            lines.append(f"{bold}Connections{reset}")
            lines.append(conn_output)
    except Exception:
        pass

    lines.append(separator("-", width=50))

    # Overall status
    # Same vocabulary as the service lines above. These two disagreed — ✓ in
    # the lines, ✅ in the verdict, on one screen.
    overall_icon = {
        HealthStatus.HEALTHY: Glyph.OK,
        HealthStatus.DEGRADED: Glyph.WARN,
        HealthStatus.UNHEALTHY: Glyph.FAIL,
        HealthStatus.UNKNOWN: Glyph.UNKNOWN,
    }.get(health.overall, Glyph.UNKNOWN)

    lines.append(f"Overall: {overall_icon} {health.overall.value.upper()}")
    lines.append("")  # blank line before shell prompt

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser."""
    parser = argparse.ArgumentParser(
        prog=f"{_brand_cli()} status",
        description="System health dashboard",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Examples:
  {_brand_cli()} status              # Check all services
  {_brand_cli()} status --db         # Check database only
  {_brand_cli()} status --json       # Output as JSON
  {_brand_cli()} status --watch      # Continuous monitoring
  {_brand_cli()} status --describe            # What I am: my own live configuration
  {_brand_cli()} status --describe routes     # ... one section of it
""",
    )

    parser.add_argument(
        "--describe",
        nargs="?",
        const="",
        metavar="SECTION",
        help=(
            "describe this node's own live configuration "
            "(node, routes, chat_tools, skills, gate, rag, db)"
        ),
    )

    parser.add_argument(
        "--db",
        "--database",
        action="store_true",
        help="Check database only",
    )
    parser.add_argument(
        "--api",
        action="store_true",
        help="Check API server only",
    )
    parser.add_argument(
        "--services",
        action="store_true",
        help="Check all background services",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output as JSON",
    )
    parser.add_argument(
        "--watch",
        "-w",
        action="store_true",
        help="Continuously monitor (refresh every 5s)",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=5,
        help="Watch interval in seconds (default: 5)",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="Disable colored output",
    )
    parser.add_argument(
        "--system",
        action="store_true",
        help="On a node with a role: the full platform health dashboard instead of the role's own status",
    )

    return parser


def main(argv: list[str] | None = None) -> int:
    """Main entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    # Self-knowledge: the same skill the chat tool and MCP call, dispatched
    # through the capability chokepoint so it carries the authority
    # decision, the audit record and the telemetry every verb owes.
    if getattr(args, "describe", None) is not None:
        import logging

        from axiom.infra.paths import get_user_state_dir
        from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
        from axiom.infra.skills import SkillContext, SkillRegistry

        from .skills import describe as describe_skill

        registry = SkillRegistry()
        registry.register("status.describe", describe_skill.run)
        ctx = SkillContext(
            registry=registry,
            state_dir=get_user_state_dir(),
            logger=logging.getLogger("axi.status"),
        )
        result = invoke_capability(
            registry,
            "status.describe",
            {"section": args.describe or None},
            ctx,
            surface=CLI_SURFACE,
        )
        if not result.ok:
            print("; ".join(result.errors), file=sys.stderr)
            return 1
        print(json.dumps(result.value, indent=2, default=str))
        return 0

    # A node with a role answers "is it working?" in that role's terms
    # (ADR-164); `--system` still shows the platform dashboard.
    if not args.system and not (args.db or args.api or args.services):
        try:
            from axiom.infra import node_functions as _nf

            _cfg = _nf.load()
        except Exception:  # noqa: BLE001
            _cfg = None
        if _cfg is not None and _cfg.confined:
            from . import role_status

            sections = role_status.collect(_cfg)
            if args.json:
                print(
                    json.dumps(
                        {
                            "role": _cfg.role,
                            "functions": list(_cfg.functions),
                            "state": role_status.worst(sections),
                            "sections": sections,
                        },
                        indent=2,
                        default=str,
                    )
                )
            else:
                role_status.emit(_cfg, sections)
            return 1 if role_status.worst(sections) == "fail" else 0

    checker = HealthChecker()
    use_color = not args.no_color and sys.stdout.isatty()

    def run_check() -> SystemHealth:
        if args.db:
            health = SystemHealth()
            health.services.append(checker.check_database())
            health.compute_overall()
        elif args.api:
            health = SystemHealth()
            health.services.append(checker.check_api_server())
            health.compute_overall()
        else:
            health = checker.check_all()
        return health

    if args.watch:
        try:
            while True:
                # Clear screen
                print("\033[2J\033[H", end="")

                health = run_check()

                if args.json:
                    print(json.dumps(health.to_dict(), indent=2))
                else:
                    print(format_health_table(health, use_color))
                    print(f"\nRefreshing every {args.interval}s... (Ctrl+C to stop)")

                time.sleep(args.interval)

        except KeyboardInterrupt:
            print("\nStopped.")
            return 0
    else:
        health = run_check()

        if args.json:
            print(json.dumps(health.to_dict(), indent=2))
        else:
            print(format_health_table(health, use_color))

        # Exit code based on health
        if health.overall == HealthStatus.UNHEALTHY:
            return 1
        return 0


if __name__ == "__main__":
    sys.exit(main())
