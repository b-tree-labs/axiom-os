# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Axiom's macOS launch agents: find the duplicates, list what is not ours, say it once.

macOS raises a "Background Items Added" notice whenever a launch agent's file is
written or loaded, one per agent, named after the program it runs. An install had
collected seven Axiom launch agents, two of them the same service under an old and
a new package name. This module is the repair's judgement, kept separate from the
code that unloads and deletes, so it can be tested on a folder of fixture files.

The rules are conservative:

- **A duplicate** is an agent under an old package prefix (``com.axiom.<name>``,
  for example) whose current-name twin ``com.<package>.<name>`` exists and runs the
  same program with the same arguments. Only duplicates are removed.
- **Ours** is an agent the platform wrote: one under the current package prefix,
  one the scheduler wrote (``com.axiom.schedule.``), or one whose program is in this
  install's environment.
- **Not ours** is any other agent under an Axiom prefix, for example one that runs a
  hand-written script. It is listed and never touched.
"""

from __future__ import annotations

import plistlib
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

#: Package names Axiom has shipped under. A label under one of these with a
#: current-name twin is a leftover of a rename.
LEGACY_PACKAGES: tuple[str, ...] = ("axiom", "axiom-os", "axi-platform")
#: Labels the platform's scheduler writes (axiom.cli.scheduling.launchd).
SCHEDULER_PREFIX = "com.axiom.schedule."


@dataclass(frozen=True)
class LaunchAgent:
    label: str
    path: Path
    program: tuple[str, ...]
    package: str
    name: str


@dataclass
class Survey:
    ours: list[LaunchAgent] = field(default_factory=list)
    not_ours: list[LaunchAgent] = field(default_factory=list)
    duplicates: list[LaunchAgent] = field(default_factory=list)


@dataclass
class RepairReport:
    removed: list[str] = field(default_factory=list)
    not_ours: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def default_dir() -> Path:
    return Path.home() / "Library" / "LaunchAgents"


def current_package() -> str:
    from axiom.infra.branding import get_branding

    return get_branding().package_name


def _default_package() -> str:
    return current_package()


def _packages(current: str) -> list[str]:
    # Longest first, so "axiom-os-lm" is matched before "axiom-os" and "axiom".
    return sorted({current, *LEGACY_PACKAGES}, key=len, reverse=True)


def _read(path: Path, packages: list[str]) -> LaunchAgent | None:
    label = path.stem
    package = next((p for p in packages if label.startswith(f"com.{p}.")), None)
    if package is None:
        return None
    try:
        with path.open("rb") as fh:
            data = plistlib.load(fh)
    except Exception:  # noqa: BLE001 - an unreadable file is not ours to judge
        return None
    args = data.get("ProgramArguments") or ([data["Program"]] if data.get("Program") else [])
    return LaunchAgent(label=label, path=path, program=tuple(str(a) for a in args),
                       package=package, name=label[len(f"com.{package}."):])


def _written_by_axiom(agent: LaunchAgent, current: str, venv_bin: str) -> bool:
    if agent.package == current or agent.label.startswith(SCHEDULER_PREFIX):
        return True
    return any(venv_bin and venv_bin in arg for arg in agent.program) or any(
        "Background-Service" in arg for arg in agent.program
    )


def survey(directory: Path, *, current_package: str, venv_bin: str | None = None) -> Survey:
    """Classify every launch agent under an Axiom package prefix in ``directory``."""
    venv_bin = venv_bin if venv_bin is not None else str(Path(sys.prefix) / "bin")
    packages = _packages(current_package)
    found = [a for a in (_read(p, packages) for p in sorted(directory.glob("com.*.plist"))) if a]
    current = {a.name: a for a in found if a.package == current_package}
    result = Survey()
    for agent in found:
        twin = current.get(agent.name)
        if agent.package != current_package and twin is not None and twin.program == agent.program:
            result.duplicates.append(agent)
        elif _written_by_axiom(agent, current_package, venv_bin):
            result.ours.append(agent)
        else:
            result.not_ours.append(agent)
    return result


def _launchctl_unload(path: Path) -> None:
    import subprocess

    subprocess.run(["launchctl", "unload", str(path)], capture_output=True, timeout=10, check=False)


def repair(
    directory: Path | None = None,
    *,
    current_package: str | None = None,
    venv_bin: str | None = None,
    unload: Callable[[Path], None] | None = None,
) -> RepairReport:
    """Unload and delete each duplicate; list what is not ours. Touches nothing else."""
    directory = directory or default_dir()
    report = RepairReport()
    if not directory.exists():
        return report
    found = survey(directory, current_package=current_package or _default_package(),
                   venv_bin=venv_bin)
    for dup in found.duplicates:
        try:
            (unload or _launchctl_unload)(dup.path)
            dup.path.unlink(missing_ok=True)
            report.removed.append(dup.name)
        except Exception as exc:  # noqa: BLE001 - one stuck agent must not stop the rest
            report.errors.append(f"{dup.label}: {exc}")
    report.not_ours = [a.label for a in found.not_ours]
    return report


def summary(report: RepairReport) -> str | None:
    """One plain sentence or two, only when the repair changed something."""
    if not report.removed:
        return None
    n = len(report.removed)
    noun = "duplicate" if n == 1 else "duplicates"
    copies = "an older copy" if n == 1 else "older copies"
    text = (f"Axiom tidied its background services: removed {n} {noun} "
            f"({', '.join(report.removed)}, {copies}).")
    if report.not_ours:
        m = len(report.not_ours)
        items, verb = ("background item was", "was") if m == 1 else ("background items were", "were")
        text += (f" {m} {items} not created by Axiom and {verb} left as they are: "
                 f"{', '.join(report.not_ours)}.")
    return text


__all__ = [
    "LEGACY_PACKAGES", "LaunchAgent", "RepairReport", "Survey", "current_package",
    "default_dir", "repair", "summary", "survey",
]
