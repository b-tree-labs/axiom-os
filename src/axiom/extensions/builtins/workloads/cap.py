# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The cap on all hosted work, and the one resource group that holds it (ADR-297 D6, D6a).

Two things live here, and neither starts anything.

``room()`` is the pure rule: given the cap and what running work already holds,
does one more run fit, and what is free. It is stated in ``Resources``, the same
terms a workload's needs and a target's cap are stated in, so admission can read
the answer without translating it.

``resolve_resource_group()`` decides, per platform, how strongly the cap is held:

- ``kernel``: Linux, cgroup v2, a parent group that already exists with the
  cap's cpu and memory written on it. Every run is started inside that parent,
  so the kernel bounds the sum whatever this process believes. Creating the
  parent needs root once; this module never does that. When the parent is
  missing or looser than the cap it refuses, naming the one-time step.
- ``accounting``: everywhere the parent group cannot be seen from here (a
  desktop container engine that runs in a virtual machine, cgroup v1, a rootless
  engine). The cap bounds the sum of the limits of running, labelled containers,
  checked by the process that starts a run. That is a weaker guarantee: it is
  held by this code, not by the kernel, and two processes that start runs at the
  same moment can both pass the check.

Both modes apply the accounting rule; ``kernel`` adds the kernel's own limit.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, fields
from typing import Any

from axiom.extensions.builtins.workloads.fit import Refusal, Resources

#: What the cap sums. Wall clock limits one workload and is not shared (ADR-297 D6a).
CAPPED_FIELDS: tuple[str, ...] = tuple(
    f.name for f in fields(Resources) if f.name != "wall_clock_seconds"
)

_UNITS = {
    "cpu_cores": "cpu cores",
    "memory_mb": "MB of memory",
    "disk_mb": "MB of disk",
    "gpu_count": "gpus",
    "compute_hours": "compute hours",
}

_EPSILON = 1e-9

KERNEL = "kernel"
ACCOUNTING = "accounting"

GROUP_NAME = "axiom-workloads"
CGROUP_ROOT = "/sys/fs/cgroup"
OPERATOR_NOTE = "docs/operator-capacity-group.md"


@dataclass(frozen=True)
class CapRoom:
    """What hosted work holds of the cap, what is free, and why a run does not fit."""

    cap: Resources
    used: Resources
    free: Resources
    refusals: tuple[Refusal, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.refusals


def used_by(running: Iterable[Resources]) -> Resources:
    """The sum of what running work holds. Wall clock is not summed."""
    totals: dict[str, float] = dict.fromkeys(CAPPED_FIELDS, 0)
    for r in running:
        for name in CAPPED_FIELDS:
            totals[name] += getattr(r, name)
    return _resources(totals)


def _resources(values: Mapping[str, float]) -> Resources:
    return Resources(
        cpu_cores=round(float(values.get("cpu_cores", 0)), 6),
        memory_mb=int(values.get("memory_mb", 0)),
        disk_mb=int(values.get("disk_mb", 0)),
        gpu_count=int(values.get("gpu_count", 0)),
        compute_hours=round(float(values.get("compute_hours", 0)), 6),
    )


def room(cap: Resources, running: Iterable[Resources], want: Resources | None = None) -> CapRoom:
    """Whether ``want`` fits beside ``running`` under ``cap``, and what is free.

    Pure. Every capped quantity is checked, not only the first that is over.
    With no ``want`` it only reports what is used and free.
    """
    used = used_by(running)
    free = _resources(
        {n: max(getattr(cap, n) - getattr(used, n), 0) for n in CAPPED_FIELDS}
    )
    refusals: list[Refusal] = []
    if want is not None:
        for name in CAPPED_FIELDS:
            asked = getattr(want, name)
            if asked <= 0:
                continue
            limit = getattr(cap, name)
            held = getattr(used, name)
            left = getattr(free, name)
            unit = _UNITS[name]
            if asked > limit + _EPSILON:
                refusals.append(
                    Refusal(
                        code=f"above_cap.{name}",
                        why=f"the run asks for {asked:g} {unit} and the cap on all hosted "
                        f"work is {limit:g}",
                        fix=f"ask for {limit:g} {unit} or fewer, or raise the declared cap",
                    )
                )
            elif held + asked > limit + _EPSILON:
                refusals.append(
                    Refusal(
                        code=f"cap_full.{name}",
                        why=f"the run asks for {asked:g} {unit}; hosted work already holds "
                        f"{held:g} of the cap of {limit:g}, so {left:g} is free",
                        fix=f"wait for a run to finish, or ask for {left:g} {unit} or fewer",
                    )
                )
    return CapRoom(cap=cap, used=used, free=free, refusals=tuple(refusals))


def machine_totals(info: Mapping[str, Any]) -> Resources:
    """What the container engine has, from its own ``info`` record.

    The engine's totals are used, not the operating system's, because on a
    desktop engine containers run in a virtual machine smaller than the machine.
    """
    cores = float(info.get("NCPU") or 0)
    memory_mb = int(info.get("MemTotal") or 0) // (1024 * 1024)
    return Resources(cpu_cores=cores, memory_mb=memory_mb)


def default_cap(totals: Resources) -> Resources:
    """The owner's starting cap for a serving node: a third of the cores, a fifth of the memory.

    Used only when no cap is declared. Work directories are memory-backed, so
    the disk share is the memory share: runs can never hold more than that.
    """
    memory_mb = totals.memory_mb // 5
    return Resources(
        cpu_cores=int(totals.cpu_cores * 100 / 3) / 100,
        memory_mb=memory_mb,
        disk_mb=memory_mb,
    )


@dataclass(frozen=True)
class ResourceGroup:
    """How the cap is held on this machine."""

    mode: str
    """``kernel`` or ``accounting``."""
    cap: Resources
    cgroup_parent: str = ""
    """The parent every run is started in. Empty in ``accounting`` mode."""
    why: str = ""
    """Why this mode, in one sentence a person can read."""

    @property
    def kernel_enforced(self) -> bool:
        return self.mode == KERNEL


class CapacityGroupNotSetUp(RuntimeError):
    """The kernel group could exist here and does not, or is looser than the cap."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(f"{refusal.why}; {refusal.fix}")
        self.refusal = refusal


def group_parent(driver: str) -> str:
    """The value of the engine's cgroup-parent option for the capacity group."""
    return f"{GROUP_NAME}.slice" if driver == "systemd" else f"/{GROUP_NAME}"


def group_path(driver: str) -> str:
    """Where the capacity group's limits can be read without root."""
    leaf = f"{GROUP_NAME}.slice" if driver == "systemd" else GROUP_NAME
    return f"{CGROUP_ROOT}/{leaf}"


def setup_step(cap: Resources, driver: str) -> str:
    """The one-time step an operator runs as root. Returned as text; never run from here."""
    quota = int(round(cap.cpu_cores * 100))
    if driver == "systemd":
        return (
            f"as root, create /etc/systemd/system/{GROUP_NAME}.slice with "
            f"[Slice] CPUQuota={quota}% MemoryMax={cap.memory_mb}M MemorySwapMax=0 CPUWeight=1, "
            f"then run: systemctl daemon-reload && systemctl start {GROUP_NAME}.slice"
        )
    path = group_path(driver)
    return (
        f"as root, run: mkdir -p {path} && "
        f"echo '+cpu +memory +pids' > {CGROUP_ROOT}/cgroup.subtree_control && "
        f"echo '{quota * 1000} 100000' > {path}/cpu.max && "
        f"echo '{cap.memory_mb * 1024 * 1024}' > {path}/memory.max"
    )


def _read_text(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


def _cpu_cores(text: str | None) -> float | None:
    parts = (text or "").split()
    if len(parts) != 2 or parts[0] == "max":
        return None
    try:
        return int(parts[0]) / int(parts[1])
    except (ValueError, ZeroDivisionError):
        return None


def _memory_mb(text: str | None) -> float | None:
    value = (text or "").strip()
    if not value.isdigit():
        return None
    return int(value) / (1024 * 1024)


def resolve_resource_group(
    cap: Resources,
    *,
    platform: str,
    info: Mapping[str, Any],
    read_text: Callable[[str], str | None] = _read_text,
) -> ResourceGroup:
    """Decide how the cap is held here. Reads; never creates or changes a group.

    ``platform`` is ``sys.platform`` and ``info`` is the engine's ``info`` record;
    both are passed in so the decision can be tested for a machine this is not.
    """
    if cap.cpu_cores <= 0 or cap.memory_mb <= 0:
        raise ValueError("a cap states its cpu cores and its memory; zero means none")
    driver = str(info.get("CgroupDriver") or "")
    version = str(info.get("CgroupVersion") or "")
    system = str(info.get("OperatingSystem") or "")
    options = " ".join(str(o) for o in info.get("SecurityOptions") or ())
    if not platform.startswith("linux"):
        return ResourceGroup(
            ACCOUNTING,
            cap,
            why=f"on {platform} containers run in a virtual machine whose groups cannot be "
            "seen from here",
        )
    if "Desktop" in system:
        return ResourceGroup(
            ACCOUNTING, cap, why="a desktop engine runs containers in a virtual machine"
        )
    if version != "2":
        return ResourceGroup(
            ACCOUNTING, cap, why=f"the engine uses cgroup version {version or 'unknown'}, not 2"
        )
    if "rootless" in options:
        return ResourceGroup(
            ACCOUNTING, cap, why="a rootless engine keeps its groups under the user's own"
        )
    path = group_path(driver)
    cores = _cpu_cores(read_text(f"{path}/cpu.max"))
    memory = _memory_mb(read_text(f"{path}/memory.max"))
    problem = ""
    if cores is None or memory is None:
        problem = f"{path} is missing or has no cpu and memory limit"
    elif cores > cap.cpu_cores + 0.01 or memory > cap.memory_mb + 1:
        problem = (
            f"{path} allows {cores:g} cpu cores and {memory:g} MB, which is looser than the "
            f"cap of {cap.cpu_cores:g} cores and {cap.memory_mb} MB"
        )
    if problem:
        raise CapacityGroupNotSetUp(
            Refusal(
                code="capacity_group_not_set_up",
                why=f"the capacity group is not set up: {problem}",
                fix=f"{setup_step(cap, driver)} (see {OPERATOR_NOTE})",
            )
        )
    return ResourceGroup(
        KERNEL,
        cap,
        cgroup_parent=group_parent(driver),
        why=f"every run starts inside {path}, which carries the cap",
    )


__all__ = [
    "ACCOUNTING",
    "CAPPED_FIELDS",
    "GROUP_NAME",
    "KERNEL",
    "CapRoom",
    "CapacityGroupNotSetUp",
    "ResourceGroup",
    "default_cap",
    "group_parent",
    "group_path",
    "machine_totals",
    "resolve_resource_group",
    "room",
    "setup_step",
    "used_by",
]
