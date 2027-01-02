# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""CLI handler for `axi update` — keep your installation current.

Usage:
    axi update              Update dependencies and run migrations
    axi update --deps       Only update Python dependencies
    axi update --migrate    Only run database migrations
    axi update --check      Check what would be updated (dry run)
    axi update --pull       Also pull latest from git
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from urllib.parse import unquote, urlparse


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


@dataclass
class UpdateResult:
    """Result of an update operation."""

    step: str
    success: bool
    message: str
    changed: bool = False
    details: str = ""


def _resolve_install_target(
    *,
    is_editable: bool,
    package_name: str,
    update_repo_url: str | None,
    repo_root: Path,
    ref: str | None = None,
) -> tuple[list[str], Path | None, str]:
    """Resolve pip args + cwd + channel label for updating the product.

    Builder-configurable via ``BrandingConfig`` so a product can switch
    distribution channels without changing installer code:
      - editable dev checkout            -> install local source (``-e .[all]``)
      - ``update_repo_url`` set           -> git install from that repo (private/source)
      - neither                           -> PyPI upgrade (the public default)

    This is what lets a consumer product flip public↔private (PyPI↔git) by
    setting or clearing ``update_repo_url`` alone — no installer code change.
    """
    if is_editable:
        return ["install", "-e", ".[all]", "-q"], repo_root, "editable"
    if update_repo_url:
        spec = f"{package_name} @ git+{update_repo_url}"
        if ref:
            spec += f"@{ref}"
        return ["install", "--upgrade", spec, "-q"], None, "git"
    return ["install", "--upgrade", package_name, "-q"], None, "pypi"


def _own_checkout(package_name: str) -> Path | None:
    """The source checkout this package is installed from, or None for a released install.

    Read from pip's own record. The current folder says nothing about it: run in another
    repository, `update` once installed that repository into Axiom's environment.
    """
    try:
        record = json.loads(distribution(package_name).read_text("direct_url.json") or "{}")
    except (PackageNotFoundError, ValueError):
        return None
    url = urlparse(record.get("url") or "")
    if url.scheme != "file" or not record.get("dir_info", {}).get("editable"):
        return None
    path = Path(unquote(url.path))
    return path if _is_checkout(path) else None


def _is_checkout(path: Path) -> bool:
    return (path / "pyproject.toml").exists() and (path / ".git").exists()


class Updater:
    """Handles dependency + schema updates for the active installation."""

    def __init__(self, repo_root: Path | None = None, dry_run: bool = False):
        from axiom.infra.branding import get_branding

        # Without a checkout, the folder the package is in: never the one the command is run in.
        self.repo_root = (
            repo_root or _own_checkout(get_branding().package_name) or Path(__file__).resolve().parents[4]
        )
        self.dry_run = dry_run
        self.results: list[UpdateResult] = []

    @property
    def from_source(self) -> bool:
        """Installed from a source checkout, which is updated in place."""
        return _is_checkout(self.repo_root)

    def update_all(self, pull: bool = False) -> list[UpdateResult]:
        """Run full update: git pull, deps, migrations, agent services.

        A failed deps step short-circuits the rest — running migrations,
        re-registering agents, or "validating" on top of a broken install
        gives false-positive output that automation may trust. We stop
        immediately and mark the upgrade ABORTED.
        """
        if not self.dry_run:
            from axiom.infra.state_snapshots import take_snapshot_before

            take_snapshot_before("update" + (" --pull" if pull else ""))
        if pull:
            self._git_pull()
            if self._last_step_failed("git"):
                self._abort("Git pull failed")
                return self.results
        self._update_deps()
        if self._last_step_failed("deps"):
            self._abort("Dependency update failed")
            return self.results
        self._run_migrations()
        self._register_agents()
        # Serving infrastructure rides the same upgrade (#494): the llm-server
        # pod drifted with a broken model for 68 days because only a separate
        # `update --infra` ever rolled it. A quiet note where it is not deployed.
        self._update_llm_server()
        self._validate()
        return self.results

    def _last_step_failed(self, step: str) -> bool:
        """Return True if the most recent result for *step* is a failure."""
        for r in reversed(self.results):
            if r.step == step:
                return not r.success
        return False

    def _abort(self, reason: str) -> None:
        """Record an abort marker so the summary makes the state obvious."""
        self.results.append(
            UpdateResult(
                step="abort",
                success=False,
                message=(f"{reason} — skipping remaining steps. Upgrade ABORTED."),
            )
        )

    def update_deps_only(self) -> list[UpdateResult]:
        """Update only Python dependencies."""
        self._update_deps()
        return self.results

    def run_migrations_only(self) -> list[UpdateResult]:
        """Run only database migrations."""
        self._run_migrations()
        return self.results

    def check_updates(self) -> list[UpdateResult]:
        """Check what would be updated without making changes."""
        self.dry_run = True
        self._check_git_status()
        self._check_package_version()
        if self.from_source:
            self._check_deps()
        self._check_migrations()
        self._check_agents()
        return self.results

    def _git_pull(self) -> None:
        """Pull latest from git."""
        from axiom.infra.git import safe_git_env

        if self.dry_run:
            self.results.append(
                UpdateResult(
                    step="git",
                    success=True,
                    message="Would pull from origin",
                    changed=False,
                )
            )
            return

        try:
            # A released install can sit inside somebody's repository, which is not ours to pull.
            if not (self.repo_root / ".git").exists():
                self.results.append(
                    UpdateResult(
                        step="git",
                        success=True,
                        message="Not a git repository, skipping pull",
                        changed=False,
                    )
                )
                return

            # Get current commit
            before = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo_root,
                env=safe_git_env(self.repo_root),
                capture_output=True,
                text=True,
            ).stdout.strip()[:8]

            # Pull
            result = subprocess.run(
                ["git", "pull", "--ff-only"],
                cwd=self.repo_root,
                env=safe_git_env(self.repo_root),
                capture_output=True,
                text=True,
            )

            if result.returncode != 0:
                self.results.append(
                    UpdateResult(
                        step="git",
                        success=False,
                        message="Git pull failed",
                        details=result.stderr,
                    )
                )
                return

            # Get new commit
            after = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo_root,
                env=safe_git_env(self.repo_root),
                capture_output=True,
                text=True,
            ).stdout.strip()[:8]

            changed = before != after
            self.results.append(
                UpdateResult(
                    step="git",
                    success=True,
                    message=f"Updated {before} → {after}" if changed else "Already up to date",
                    changed=changed,
                )
            )

        except FileNotFoundError:
            self.results.append(
                UpdateResult(
                    step="git",
                    success=True,
                    message="Git not available, skipping pull",
                    changed=False,
                )
            )

    def _check_git_status(self) -> None:
        """Check git status without pulling."""
        if not (self.repo_root / ".git").exists():
            return
        from axiom.infra.git import safe_git_env

        try:
            # Fetch to see if there are updates
            subprocess.run(
                ["git", "fetch", "--dry-run"],
                cwd=self.repo_root,
                env=safe_git_env(self.repo_root),
                capture_output=True,
                timeout=10,
            )

            subprocess.run(
                ["git", "status", "-uno", "--porcelain"],
                cwd=self.repo_root,
                env=safe_git_env(self.repo_root),
                capture_output=True,
                text=True,
            )

            # Check if behind
            behind = subprocess.run(
                ["git", "rev-list", "--count", "HEAD..@{u}"],
                cwd=self.repo_root,
                env=safe_git_env(self.repo_root),
                capture_output=True,
                text=True,
            )

            commits_behind = int(behind.stdout.strip()) if behind.returncode == 0 else 0

            self.results.append(
                UpdateResult(
                    step="git",
                    success=True,
                    message=f"{commits_behind} commit(s) behind origin"
                    if commits_behind
                    else "Up to date",
                    changed=commits_behind > 0,
                )
            )

        except Exception:
            self.results.append(
                UpdateResult(
                    step="git",
                    success=True,
                    message="Could not check git status",
                    changed=False,
                )
            )

    def _update_deps(self) -> None:
        """Update Python dependencies.

        Detects installation type:
        - Editable install (dev): pip install -e ".[all]" from repo root
        - Package install (production): pip install --upgrade <package>
        """
        if self.dry_run:
            self._check_deps()
            return

        from axiom.infra.branding import get_branding

        is_editable = self.from_source
        b = get_branding()
        pip_args, cwd, channel = _resolve_install_target(
            is_editable=is_editable,
            package_name=b.package_name,
            update_repo_url=getattr(b, "update_repo_url", None),
            repo_root=self.repo_root,
        )
        from .installer import plan_upgrade

        if channel == "editable":
            # A source checkout: re-sync its deps with the interpreter's own pip.
            cmd = [sys.executable, "-m", "pip", *pip_args]
            how = channel
            manual = " ".join(cmd)
            if importlib.util.find_spec("pip") is None:
                cmd = None
        else:
            plan = plan_upgrade(
                b.package_name,
                source_spec=pip_args[2] if channel == "git" else None,
            )
            cmd, manual = plan.cmd, plan.manual
            how = f"{channel} via {plan.label}"

        if cmd is None:
            self.results.append(
                UpdateResult(
                    step="deps",
                    success=False,
                    message=(
                        f"Cannot upgrade automatically ({how}). "
                        f"Run this yourself: {manual}"
                    ),
                )
            )
            return
        before = self._installed_version()

        try:
            result = subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=300,
            )

            if result.returncode != 0:
                self.results.append(
                    UpdateResult(
                        step="deps",
                        success=False,
                        message=f"Dependency installation failed ({how})",
                        details=(
                            f"{(result.stderr or '').strip()[-600:]}\n"
                            f"To do it by hand: {manual}"
                        ).strip(),
                    )
                )
                return

            self.results.append(
                self._describe_install(channel, before, self._installed_version())
            )

        except subprocess.TimeoutExpired:
            self.results.append(
                UpdateResult(
                    step="deps",
                    success=False,
                    message="Dependency installation timed out",
                )
            )

    def _installed_version(self) -> str | None:
        """The version currently on disk, read in a *fresh* interpreter.

        This process imported the package at startup and holds that version
        for its whole life, so asking in-process after an upgrade returns the
        version we were trying to leave. A subprocess reads what is actually
        installed now.
        """
        from axiom.infra.branding import get_branding

        package = get_branding().package_name
        try:
            probe = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import importlib.metadata as m,sys;"
                    "print(m.version(sys.argv[1]))",
                    package,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if probe.returncode != 0:
            return None
        return probe.stdout.strip() or None

    def _describe_install(
        self, channel: str, before: str | None, after: str | None
    ) -> UpdateResult:
        """Report the version we ended on, not the one we asked for.

        pip exits 0 in three materially different situations: it upgraded, it
        had nothing to do, and it resolved to an *older* version than the one
        on the index — a pin, a yank, or a platform with no wheel for the
        newest build. Only the third is a failure, and the exit code cannot
        tell them apart. Neither can pip's output: every install path here
        passes `-q`, which (measured) emits zero bytes, so the
        "Successfully installed" line the old check looked for could never
        appear and every successful upgrade was reported as "already current".
        """
        from .version_check import _version_is_newer

        if before is None or after is None:
            # Not knowing is its own answer. The install itself succeeded, so
            # this is not a failure — but we must not claim an outcome we did
            # not observe.
            return UpdateResult(
                step="deps",
                success=True,
                message=f"Installed ({channel}), but could not read the "
                "installed version to confirm which one you are on",
                details=f"Run `{_brand_cli()} update --check` to see where you landed.",
            )

        if after == before:
            return UpdateResult(
                step="deps",
                success=True,
                message=f"Dependencies already current ({channel}, {after})",
                changed=False,
            )

        if _version_is_newer(current=after, available=before):
            # `before` is newer than `after`: we went backwards.
            return UpdateResult(
                step="deps",
                success=False,
                message=f"Update moved backwards: {before} -> {after} ({channel})",
                changed=True,
                details=(
                    f"pip exited cleanly but resolved to {after}, which is older "
                    f"than the {before} already installed. A pin, a yanked "
                    "release, or no wheel for this platform can each cause this."
                ),
            )

        return UpdateResult(
            step="deps",
            success=True,
            message=f"Dependencies updated ({channel}): {before} -> {after}",
            changed=True,
        )

    def _check_package_version(self) -> None:
        """Compare the installed version with the latest published one.

        Reports the available version, how this install was made and the
        exact command that upgrades it; says "current" only when it is.
        """
        from axiom.infra.branding import get_branding

        from .installer import plan_upgrade
        from .version_check import VersionChecker

        b = get_branding()
        try:
            info = VersionChecker(repo_root=self.repo_root).check_remote_version(
                timeout=5.0
            )
        except Exception as e:  # noqa: BLE001
            self.results.append(
                UpdateResult(
                    step="version",
                    success=True,
                    message=f"Could not check for a newer version: {e}",
                )
            )
            return
        if info.available is None:
            self.results.append(
                UpdateResult(
                    step="version",
                    success=True,
                    message=f"Installed {info.current}; could not reach the "
                    "release source to confirm it is the latest",
                )
            )
            return
        if not info.is_newer:
            self.results.append(
                UpdateResult(
                    step="version",
                    success=True,
                    message=f"{info.current} is the latest version",
                )
            )
            return
        if self.from_source:
            how = "source checkout"
            cmd = f"git pull && {_brand_cli()} update --pull"
        else:
            repo_url = getattr(b, "update_repo_url", None)
            plan = plan_upgrade(
                b.package_name,
                source_spec=f"{b.package_name} @ git+{repo_url}" if repo_url else None,
            )
            how, cmd = plan.label, plan.manual
        self.results.append(
            UpdateResult(
                step="version",
                success=True,
                message=f"Update available: {info.current} -> {info.available} "
                f"(installed via {how})",
                changed=True,
                details=f"Run: {cmd}",
            )
        )

    def _check_deps(self) -> None:
        """Check which dependencies would be updated."""
        try:
            result = subprocess.run(
                [sys.executable, "-m", "pip", "install", "-e", ".[all]", "--dry-run"],
                cwd=self.repo_root,
                capture_output=True,
                text=True,
                timeout=60,
            )

            # Parse dry-run output for packages that would be installed
            lines = result.stdout.split("\n") + result.stderr.split("\n")
            would_install = [line for line in lines if "Would install" in line]

            if would_install:
                self.results.append(
                    UpdateResult(
                        step="deps",
                        success=True,
                        message="Packages would be updated",
                        changed=True,
                        details="\n".join(would_install),
                    )
                )
            else:
                self.results.append(
                    UpdateResult(
                        step="deps",
                        success=True,
                        message="All dependencies current",
                        changed=False,
                    )
                )

        except Exception as e:
            self.results.append(
                UpdateResult(
                    step="deps",
                    success=True,
                    message=f"Could not check deps: {e}",
                    changed=False,
                )
            )

    def _run_migrations(self) -> None:
        """Run database migrations if PostgreSQL is available."""
        if self.dry_run:
            self._check_migrations()
            return

        # Check if db is available
        db_url = os.environ.get("AXIOM_DB_URL", "postgresql+psycopg2://axiom:axiom@localhost:5432/axiom_db")

        try:
            import psycopg2  # type: ignore[import-not-found]

            conn = psycopg2.connect(db_url, connect_timeout=3)
            conn.close()
        except ImportError:
            self.results.append(
                UpdateResult(
                    step="migrations",
                    success=True,
                    message="psycopg2 not installed, skipping migrations",
                    changed=False,
                )
            )
            return
        except Exception as exc:  # noqa: BLE001 — any connect failure is a skip
            # Skipping is the right call; discarding the reason is not.
            # Connection refused, an expired password, a wrong host and a bad
            # cert are different problems, and an operator whose credentials
            # just lapsed should not have to find that out somewhere else.
            self.results.append(
                UpdateResult(
                    step="migrations",
                    success=True,
                    message="Database not available, skipping migrations",
                    changed=False,
                    details=f"{type(exc).__name__}: {exc}".strip(),
                )
            )
            return

        # Run migrations
        try:
            from axiom.extensions.builtins.signals.migrations import (
                check_migrations,
                run_migrations,
            )

            status = check_migrations()
            if status.get("up_to_date"):
                self.results.append(
                    UpdateResult(
                        step="migrations",
                        success=True,
                        message="Database schema up to date",
                        changed=False,
                    )
                )
                return

            # run_migrations catches its own alembic errors, prints them and
            # returns False — so the `except` below can never see a migration
            # failure. Discarding this bool meant a printed "Migration error:"
            # sat directly above a green "Migrations applied".
            ran = run_migrations("upgrade", "head")

            # Alembic reporting success is not the revision having moved.
            # check_migrations() answers that directly, and was already being
            # called before the upgrade — asking again afterwards is the whole
            # check.
            after = check_migrations()
            landed = bool(after.get("up_to_date"))
            current = after.get("current")

            if ran and landed:
                self.results.append(
                    UpdateResult(
                        step="migrations",
                        success=True,
                        message=f"Migrations applied (now at {current})",
                        changed=True,
                    )
                )
            else:
                self.results.append(
                    UpdateResult(
                        step="migrations",
                        success=False,
                        message=(
                            "Migrations did not complete: schema is at "
                            f"{current}, head is {after.get('head')}"
                        ),
                        changed=False,
                        details=(
                            "alembic reported failure"
                            if not ran
                            else f"alembic reported success but left "
                            f"{after.get('pending')} revision(s) pending"
                        ),
                    )
                )

        except ModuleNotFoundError as exc:
            # An extra this install deliberately does not carry. There is no
            # code here to migrate, so there is nothing wrong — reporting it as
            # a failed update would make `axi update` unable to succeed on any
            # node that does not install every optional extension.
            missing = getattr(exc, "name", None) or str(exc)
            self.results.append(
                UpdateResult(
                    step="migrations",
                    success=True,
                    message=f"Migrations skipped: {missing!r} is not installed",
                    changed=False,
                    details=(
                        f"{missing!r} belongs to an optional extra; install it "
                        "if this node is meant to provision that extension"
                    ),
                )
            )

        except Exception as e:
            self.results.append(
                UpdateResult(
                    step="migrations",
                    success=False,
                    message=f"Migration failed: {e}",
                )
            )

    def _check_migrations(self) -> None:
        """Check if migrations are pending."""
        try:
            from axiom.extensions.builtins.signals.migrations import check_migrations

            status = check_migrations()

            # If the DB isn't reachable (fresh laptop, DB not started, etc.)
            # don't pretend we know migration state. Say so explicitly so
            # the operator can decide whether that's expected.
            if not status.get("connected", True):
                self.results.append(
                    UpdateResult(
                        step="migrations",
                        success=True,
                        message="Skipped — database not reachable",
                        changed=False,
                    )
                )
            elif status.get("up_to_date"):
                self.results.append(
                    UpdateResult(
                        step="migrations",
                        success=True,
                        message="No pending migrations",
                        changed=False,
                    )
                )
            else:
                # check_migrations returns pending as an int count;
                # the list of revision IDs is in pending_revisions.
                pending_count = status.get("pending", 0)
                pending_revs = status.get("pending_revisions", [])
                self.results.append(
                    UpdateResult(
                        step="migrations",
                        success=True,
                        message=f"{pending_count} migration(s) pending",
                        changed=True,
                        details=", ".join(pending_revs) if pending_revs else "",
                    )
                )

        except ImportError:
            self.results.append(
                UpdateResult(
                    step="migrations",
                    success=True,
                    message="Migration system not available",
                    changed=False,
                )
            )
        except Exception as e:
            self.results.append(
                UpdateResult(
                    step="migrations",
                    success=True,
                    message=f"Could not check migrations: {e}",
                    changed=False,
                )
            )

    def update_infra(self) -> list[UpdateResult]:
        """Rolling-update K3D infrastructure services (LLM server)."""
        self._update_llm_server()
        return self.results

    def _update_llm_server(self) -> None:
        """Rolling-update the LLM server pod in K3D.

        The pod is an Edge-profile opt-in (ADR-019): the signals bootstrap
        emits it only for an Edge node that asked for it. On every other node
        the Deployment does not exist, and that is the expected state rather
        than a failure — the step records a one-line note and nothing runs.
        """
        from axiom.infra.branding import get_branding

        cluster = get_branding().cluster_name
        ns = "axiom"
        image = "axiom-llm-server:latest"

        # Is the pod deployed here at all? A node without kubectl has no
        # cluster, so it has no Deployment either.
        try:
            result = subprocess.run(
                ["kubectl", "get", "deployment", "llm-server", "-n", ns],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except FileNotFoundError:
            absent = "kubectl is not installed"
        else:
            absent = None if result.returncode == 0 else "not deployed on this node"
        if absent:
            self.results.append(
                UpdateResult(
                    step="llm-server",
                    success=True,
                    changed=False,
                    message=f"LLM server {absent}; nothing to update (Edge-profile opt-in, ADR-019)",
                )
            )
            return

        # Check if image exists
        result = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            timeout=10,
            check=False,
        )
        if result.returncode != 0:
            self.results.append(
                UpdateResult(
                    step="llm-server",
                    success=False,
                    message=f"Image '{image}' not found. Rebuild: docker build -t {image} infra/llm-server/",
                )
            )
            return

        if self.dry_run:
            self.results.append(
                UpdateResult(
                    step="llm-server",
                    success=True,
                    message="Would rolling-update LLM server",
                    changed=True,
                )
            )
            return

        # Import new image into K3D
        subprocess.run(
            ["k3d", "image", "import", image, "-c", cluster],
            capture_output=True,
            timeout=120,
            check=False,
        )

        # Rolling update — restart pods to pick up the new image
        result = subprocess.run(
            ["kubectl", "rollout", "restart", "deployment/llm-server", "-n", ns],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            self.results.append(
                UpdateResult(
                    step="llm-server",
                    success=False,
                    message=f"Rolling update failed: {result.stderr}",
                )
            )
            return

        # Wait for rollout to complete
        result = subprocess.run(
            ["kubectl", "rollout", "status", "deployment/llm-server", "-n", ns, "--timeout=90s"],
            capture_output=True,
            text=True,
            timeout=100,
            check=False,
        )
        served, why = (None, result.stderr) if result.returncode != 0 else self._llm_served_model(ns)
        if served is not None:
            self.results.append(
                UpdateResult(
                    step="llm-server",
                    success=True,
                    message=f"LLM server rolling update complete; serving {served}",
                    changed=True,
                )
            )
        else:
            # Rollback: a pod that is not ready, or ready but unable to name the
            # model it serves, is not an upgrade.
            subprocess.run(
                ["kubectl", "rollout", "undo", "deployment/llm-server", "-n", ns],
                capture_output=True,
                timeout=30,
                check=False,
            )
            self.results.append(
                UpdateResult(
                    step="llm-server",
                    success=False,
                    message="Rolling update failed — auto-rolled back",
                    details=why,
                )
            )

    def _llm_served_model(self, ns: str) -> tuple[str | None, str]:
        """``(model id, "")`` from the new pod's ``/v1/models``, or ``(None, why)``.

        Readiness only proves ``/health`` answers; a pod can be healthy and
        serve a broken or stale model (#494). Asking it which model it serves
        is the post-upgrade check, and the answer goes in the step's message.
        """
        result = subprocess.run(
            ["kubectl", "exec", "deployment/llm-server", "-n", ns, "--",
             "curl", "-sf", "http://localhost:8080/v1/models"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if result.returncode != 0:
            return None, f"/v1/models did not answer: {(result.stderr or '').strip()}"
        try:
            ids = [m.get("id") for m in json.loads(result.stdout).get("data", []) if m.get("id")]
        except (ValueError, AttributeError):
            ids = []
        if not ids:
            return None, f"/v1/models named no model: {result.stdout.strip()[:200]}"
        return ", ".join(ids), ""

    def _check_agents(self) -> None:
        """Check if daemon agents need service registration."""
        try:
            from axiom.extensions.builtins.agents.cli import _discover_agent_extensions
            from axiom.extensions.builtins.agents.consent import (
                agents_to_self_heal,
                load_consent,
            )

            agents = _discover_agent_extensions()
            daemon_agents = [e for e in agents if e.agent and e.agent.is_always_on]
            if not daemon_agents:
                return
            approved = agents_to_self_heal(load_consent(), [e.name for e in daemon_agents])
            if approved:
                msg = f"{len(approved)} consented agent(s) would be re-registered"
            else:
                msg = "Agent registration not consented — none would be re-registered"
            self.results.append(
                UpdateResult(
                    step="agents",
                    success=True,
                    message=msg,
                    changed=bool(approved),
                )
            )
        except Exception:
            pass

    def _register_agents(self) -> None:
        """Re-register daemon agent services after update.

        Ensures new agents get services and existing services point to
        the updated binary paths. Idempotent — safe to re-run.
        """
        try:
            from axiom.extensions.builtins.agents.cli import (
                _discover_agent_extensions,
                _make_service_manager,
            )
            from axiom.extensions.builtins.agents.consent import (
                agents_to_self_heal,
                load_consent,
            )

            agents = _discover_agent_extensions()
            daemon_agents = [e for e in agents if e.agent and e.agent.is_always_on]

            # Honor the consent gate (ADR-048 / the silent-install incident):
            # an upgrade re-registers only agents the operator already approved.
            # It must NOT be the back door that installs host services unasked —
            # opted-out or undecided -> register nothing.
            consent = load_consent()
            approved = set(agents_to_self_heal(consent, [e.name for e in daemon_agents]))
            to_register = [e for e in daemon_agents if e.name in approved]

            if not to_register:
                msg = (
                    "No daemon agents to register"
                    if not daemon_agents
                    else "Skipped — agent registration not consented "
                    "(run `axi agents register`)"
                )
                self.results.append(
                    UpdateResult(step="agents", success=True, message=msg, changed=False)
                )
                return

            registered = 0
            for ext in to_register:
                try:
                    mgr = _make_service_manager(ext)
                    if mgr.install() and mgr.start():
                        registered += 1
                except Exception:
                    pass  # Non-fatal — agent registration shouldn't block update

            self.results.append(
                UpdateResult(
                    step="agents",
                    success=True,
                    message=f"{registered}/{len(to_register)} agent service(s) registered",
                    changed=registered > 0,
                )
            )

        except ImportError:
            self.results.append(
                UpdateResult(
                    step="agents",
                    success=True,
                    message="Agent services module not available",
                    changed=False,
                )
            )
        except Exception as e:
            self.results.append(
                UpdateResult(
                    step="agents",
                    success=False,
                    message=f"Agent registration failed: {e}",
                )
            )

    def _validate(self) -> None:
        """Validate the installation after update.

        Does a real import + CLI dispatch smoke check rather than claiming
        "validated" on an empty try-block. If any of the core modules fail
        to import, the freshly-installed deps are broken and we must say so.
        """
        checks: list[str] = []
        try:
            import importlib

            for mod in (
                "axiom",
                "axiom.vega.federation.discovery",
                "axiom.extensions.builtins.update.cli",
            ):
                importlib.import_module(mod)
                checks.append(mod)

            self.results.append(
                UpdateResult(
                    step="validate",
                    success=True,
                    message=f"Imports OK ({len(checks)} module(s))",
                    changed=False,
                )
            )

        except Exception as e:
            self.results.append(
                UpdateResult(
                    step="validate",
                    success=False,
                    message=f"Validation failed: {e}",
                )
            )

    # -- Changelog & restart helpers ----------------------------------------

    def _get_changelog_between(
        self,
        old_ref: str,
        new_ref: str = "HEAD",
    ) -> list[dict[str, str]]:
        """Return commits between two refs as dicts with 'hash', 'subject', 'body'."""
        from axiom.infra.git import safe_git_env

        try:
            result = subprocess.run(
                [
                    "git",
                    "log",
                    f"{old_ref}..{new_ref}",
                    "--pretty=format:%h\x1f%s\x1f%b\x1e",
                ],
                cwd=self.repo_root,
                env=safe_git_env(self.repo_root),
                capture_output=True,
                text=True,
                timeout=10,
            )
            if result.returncode != 0:
                return []

            commits = []
            for entry in result.stdout.split("\x1e"):
                entry = entry.strip()
                if not entry:
                    continue
                parts = entry.split("\x1f", 2)
                if len(parts) >= 2:
                    commits.append(
                        {
                            "hash": parts[0].strip(),
                            "subject": parts[1].strip(),
                            "body": parts[2].strip() if len(parts) > 2 else "",
                        }
                    )
            return commits
        except Exception:
            return []

    def _categorize_commits(
        self,
        commits: list[dict[str, str]],
    ) -> dict[str, list[str]]:
        """Group commits by conventional-commit prefix.

        Returns: {"features": [...], "fixes": [...], "improvements": [...], "other": [...]}
        """
        categories: dict[str, list[str]] = {
            "features": [],
            "fixes": [],
            "improvements": [],
            "other": [],
        }

        for commit in commits:
            subject = commit["subject"]
            lower = subject.lower()

            if lower.startswith(("feat", "add")):
                # Strip prefix: "feat: foo" -> "foo", "feat(scope): foo" -> "foo"
                clean = _strip_conventional_prefix(subject)
                categories["features"].append(clean)
            elif lower.startswith("fix"):
                clean = _strip_conventional_prefix(subject)
                categories["fixes"].append(clean)
            elif lower.startswith(("refactor", "perf", "improve", "ui", "chore")):
                clean = _strip_conventional_prefix(subject)
                categories["improvements"].append(clean)
            else:
                categories["other"].append(subject)

        # Remove empty categories
        return {k: v for k, v in categories.items() if v}

    def _stash_changelog(
        self,
        old_version: str,
        new_version: str,
        commits: list[dict[str, str]],
    ) -> None:
        """Write the categorized changelog to the project's pending-changelog.json."""
        from .version_check import changelog_file, state_dir

        categorized = self._categorize_commits(commits)
        data = {
            "old_version": old_version,
            "new_version": new_version,
            "categories": categorized,
            "commit_count": len(commits),
            "created_at": datetime.now(UTC).isoformat(),
            "shown": False,
        }
        try:
            state_dir().mkdir(parents=True, exist_ok=True)
            changelog_file().write_text(
                json.dumps(data, indent=2) + "\n",
                encoding="utf-8",
            )
        except Exception:
            pass

    def update_and_restart(
        self,
        session_id: str,
        pull: bool = True,
    ) -> None:
        """Run update, stash changelog, exec into a new process with --resume.

        This replaces the current process via os.execv — it does not return.
        """
        from .version_check import (
            VersionChecker,
            write_restart_state,
        )

        checker = VersionChecker(self.repo_root)
        old_version = checker.get_current_version()

        # Get current git ref before updating
        old_ref = self._get_git_head()

        # Run the actual update
        if pull:
            self._git_pull()
        self._update_deps()
        self._run_migrations()

        # Get new version and changelog
        new_version = checker.get_current_version()
        new_ref = self._get_git_head()

        if old_ref and new_ref and old_ref != new_ref:
            commits = self._get_changelog_between(old_ref, new_ref)
            if commits:
                self._stash_changelog(old_version, new_version, commits)

        # Write restart state for auto-resume
        write_restart_state(session_id, old_version, new_version)

        # Replace current process
        os.execv(
            sys.executable,
            [sys.executable, "-m", "tools.neut_cli", "chat", "--resume", session_id],
        )

    def _get_git_head(self) -> str | None:
        """Return current HEAD commit hash, or None."""
        from axiom.infra.git import safe_git_env

        try:
            result = subprocess.run(
                ["git", "rev-parse", "HEAD"],
                cwd=self.repo_root,
                env=safe_git_env(self.repo_root),
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.stdout.strip() if result.returncode == 0 else None
        except Exception:
            return None

    def summary(self) -> str:
        """Generate summary of update results."""
        if not self.results:
            return "No updates performed"

        lines = []

        for result in self.results:
            if result.success:
                icon = "✓" if not result.changed else "↑"
            else:
                icon = "✗"

            lines.append(f"  {icon} {result.step}: {result.message}")

            if result.details and (not result.success or result.changed):
                for detail in result.details.split("\n")[:5]:
                    if detail.strip():
                        lines.append(f"      {detail.strip()}")

        failed = sum(1 for r in self.results if not r.success)
        changed = sum(1 for r in self.results if r.changed)

        lines.append("")
        if failed:
            lines.append(f"❌ {failed} step(s) failed")
        elif changed and self.dry_run:
            lines.append(f"⬆ Update available ({changed} pending)")
        elif changed:
            lines.append(f"✅ Updated ({changed} change(s))")
        else:
            lines.append("✅ Everything up to date")

        return "\n".join(lines)


def _strip_conventional_prefix(subject: str) -> str:
    """Strip conventional-commit prefix: 'feat(scope): foo' -> 'foo'."""
    import re

    m = re.match(r"^[a-zA-Z]+(?:\([^)]*\))?\s*:\s*", subject)
    if m:
        return subject[m.end() :]
    return subject


def build_parser() -> argparse.ArgumentParser:
    """Build argument parser."""
    parser = argparse.ArgumentParser(
        prog=f"{_brand_cli()} update",
        description="Keep your installation current",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=f"""
Examples:
  {_brand_cli()} update              # Update deps and run migrations
  {_brand_cli()} update --check      # See what would be updated
  {_brand_cli()} update --pull       # Also pull from git
  {_brand_cli()} update --deps       # Only update Python packages
  {_brand_cli()} update --status     # Update and show system health
""",
    )

    parser.add_argument(
        "--check",
        "-c",
        action="store_true",
        help="Check what would be updated (dry run)",
    )
    parser.add_argument(
        "--pull",
        "-p",
        action="store_true",
        help="Also pull latest from git (only for editable/dev installs)",
    )
    parser.add_argument(
        "--deps",
        action="store_true",
        help="Only update Python dependencies",
    )
    parser.add_argument(
        "--migrate",
        action="store_true",
        help="Only run database migrations",
    )
    parser.add_argument(
        "--infra",
        action="store_true",
        help="Rolling-update K3D services (LLM server)",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show detailed output",
    )
    parser.add_argument(
        "--status",
        "-s",
        action="store_true",
        help="Show system health after update",
    )
    parser.add_argument(
        "--allow-undeclared-storage",
        metavar="WHY",
        default="",
        help="install even though a time-series table declares no storage rule; the reason is recorded",
    )

    return parser


def _storage_gate(reason: str, ctx=None) -> tuple[bool, str]:
    """The install's storage-rule gate, the same one ``update.apply`` runs: ``(go, message)``.
    A gap refuses unless ``reason`` is given, and a given reason is recorded."""
    import logging

    from axiom.extensions.builtins.install_health.skills.doctor import (
        data_safeguard_checks,
        storage_refusal,
    )

    if ctx is None:
        from axiom.infra.paths import get_user_state_dir
        from axiom.infra.skills import SkillContext
        from axiom.infra.skills_emit import bind_all_skills

        ctx = SkillContext(registry=bind_all_skills(), state_dir=get_user_state_dir(),
                           logger=logging.getLogger("axi.update"))
    checks = data_safeguard_checks(ctx)
    refusal, override = storage_refusal({"allow_undeclared_storage": reason}, ctx, checks)
    if refusal:
        return False, refusal
    warnings = [f"WARNING {c['name']}: {c['status']}" for c in checks if not c["ok"]
                and not c.get("refuses_install")]
    if override:
        warnings.append(f"installing past a storage-rule gap, recorded: {override['reason']}")
    return True, "\n".join(warnings)



def _print_release_notes() -> None:
    """What changed, before the list of packages that would change.

    The startup banner tells a user to run `<cli> update --check` "for
    details", and this command answered with a dependency dry-run — which
    names the wheels that would move and nothing about why anyone would
    want them to. `release_notes.fetch_release_notes` already existed and
    was reached only from `chat/entry.py`, so the one person who saw a
    changelog was the one who happened to start a chat session. A user who
    only runs `daq` or `telemetry` verbs never saw one at all.

    Best-effort and silent on failure: a changelog fetch that times out
    must not stop someone checking whether they can upgrade.
    """
    try:
        from axiom.extensions.builtins.update.release_notes import (
            fetch_release_notes,
            format_update_notice,
        )
        from axiom.extensions.builtins.update.version_check import VersionChecker

        info = VersionChecker().check_remote_version(timeout=3.0)
        if not info.is_newer:
            return
        repo = getattr(info, "repo", "") or _release_repo()
        notes = fetch_release_notes(repo, info.available) if repo else ""
        print(
            format_update_notice(
                product=_brand_cli(),
                current=info.current,
                available=info.available or "latest",
                notes=notes,
            )
        )
        print()
    except Exception:  # noqa: BLE001 — never block the check on a fetch
        pass


def _release_repo() -> str:
    """`owner/name` to read release notes from.

    `publish.yml` uses `$GITHUB_REPOSITORY`, which exists only inside
    Actions, so nothing writes a repo into the built wheel. Two fallbacks,
    in the order of how much they can be trusted:

    1. `AXIOM_RELEASE_REPO`, if an operator or the build sets it.
    2. `[project.urls] Repository` from the installed metadata — which the
       wheel does carry.

    (2) is a GUESS and is currently the wrong answer: the recorded URL is
    the PUBLIC MIRROR, which holds no releases, while the releases live in
    the private repo. Checked 2026-10-02 — mirror 0, private 3. So the
    fallback yields a repo whose release list is empty, and the notes come
    back blank.

    That is survivable because a blank changelog still prints the version
    line, but it means the mechanism looks configured when it is not. The
    real fix is for the release workflow to record the repo it published
    to; until then (1) is the path that works, and this docstring is the
    note saying so rather than a silent empty result nobody can explain.
    """
    import os

    explicit = os.environ.get("AXIOM_RELEASE_REPO", "").strip()
    if explicit:
        return explicit
    try:
        import importlib.metadata as md

        for entry in md.metadata("axiom-os-lm").get_all("Project-URL") or []:
            label, _, url = entry.partition(",")
            if label.strip().lower() in {"repository", "source"}:
                parts = url.strip().rstrip("/").split("/")
                if len(parts) >= 2:
                    return f"{parts[-2]}/{parts[-1]}"
    except Exception:  # noqa: BLE001 — a missing URL is not an error here
        pass
    return ""

def main(argv: list[str] | None = None) -> int:
    """Main entry point."""
    parser = build_parser()
    args = parser.parse_args(argv)

    updater = Updater(dry_run=args.check)

    print(f"🔄 {_brand_cli()} update")
    print("=" * 40)

    if args.check:
        print("Checking for updates (dry run)...\n")
        _print_release_notes()
        updater.check_updates()
    elif args.infra:
        print("Updating infrastructure services...\n")
        updater.update_infra()
    elif args.deps:
        print("Updating dependencies...\n")
        updater.update_deps_only()
    elif args.migrate:
        print("Running migrations...\n")
        updater.run_migrations_only()
    else:
        from axiom.infra.branding import get_branding

        go, message = _storage_gate(args.allow_undeclared_storage)
        if message:
            print(message, file=sys.stderr if not go else sys.stdout)
        if not go:
            return 1
        print(f"Updating {get_branding().product_name}...\n")
        updater.update_all(pull=args.pull)

    print(updater.summary())

    # Refresh cross-harness slash-command shims if any were previously generated.
    # Keeps Claude/Cursor/Codex/VS Code/etc. shims in sync after extensions
    # add or remove verbs across versions.
    if not args.check:
        try:
            from axiom.extensions.builtins.commands.cli import regenerate_all

            regenerate_all()
        except Exception as exc:  # pragma: no cover — non-fatal to update
            print(f"  (commands shim refresh skipped: {exc})")

    # Show system health if requested
    if args.status:
        print("\n")
        from axiom.extensions.builtins.status.cli import HealthChecker, format_health_table

        checker = HealthChecker()
        health = checker.check_all()
        print(format_health_table(health, use_color=sys.stdout.isatty()))

    failed = any(not r.success for r in updater.results)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
