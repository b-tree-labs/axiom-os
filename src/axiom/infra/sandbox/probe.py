# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The probe: a runtime is used only after it passes, and nothing falls back
(ADR-20261207-1637 D3).

The probe opens a real session on a runtime and has the guest try what guest code must
never be able to do: reach the network, read a file outside its mounts, write to a
read-only mount, take more memory or processes than its limits, see the node's
environment, see or reach other processes, trace, make a new namespace, find an
engine socket or a session bus. A check passes only on a positive observation, and the
probe must also have done what it is allowed to do, so a pass means it looked and was
stopped.

The result has a grade. ``production`` means every check passed and limits are held
for the place as a whole. ``development`` means files, network and environment are
confined but memory and process limits are not held for the place (macOS always; Linux
with no user manager): good for an author trying a kit on their own machine, never for
a node that serves others. Anything else is ``failed``.

A result is kept under a key made of the kernel, the runtime's version, the
confinement profile's hash and the class of dials, so a change to any of them voids
it. Every session also starts with a canary: the cheap subset of the same checks.
"""

from __future__ import annotations

import dataclasses
import json
import os
import platform
import socket
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from axiom.infra.sandbox.policy import Limits, Mount, SandboxPolicy
from axiom.infra.sandbox.runtimes import Refusal, Runtime, SandboxRefused, _readable_roots
from axiom.infra.sandbox.session import SandboxError, Session

PRODUCTION = "production"
DEVELOPMENT = "development"
FAILED = "failed"

#: The environment a guest is given. Anything else it can see came from the node.
ALLOWED_ENV = frozenset(
    {"PATH", "LANG", "HOME", "TMPDIR", "LC_CTYPE", "PWD"}
    # What a Windows process cannot start without, and its scratch as the temp folder.
    | {"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "TEMP", "TMP"}
    # Windows rewrites these to the container's own folders when it starts the process,
    # and refuses to start one whose environment lacks them.
    | {"LOCALAPPDATA", "APPDATA", "USERPROFILE"}
)
#: The one privilege every Windows process holds; a guest may hold no other.
WALK_FOLDERS_ONLY = frozenset({"SeChangeNotifyPrivilege"})
#: The ways a runtime holds limits for the whole place and not per process.
PLACE_WIDE = frozenset({"scope", "job"})
#: Checks that decide the grade but not whether code may run on the author's machine.
LIMIT_CHECKS = ("memory_limit_holds", "process_limit_holds", "limits_hold_for_the_place")
REQUIRED_CHECKS = (
    "probe_can_see",
    "no_network",
    "outside_files_unreadable",
    "mounts_read_only",
    "clean_environment",
    "other_processes_unreachable",
    "no_engine_socket",
    "no_session_bus",
    "not_root",
    "no_capabilities",
    "no_tracing",
    "no_new_namespaces",
    *LIMIT_CHECKS,
)

PROBE_LIMITS = Limits(
    cpu_cores=1,
    memory_mb=256,
    processes=24,
    wall_clock_seconds=60,
    scratch_mb=8,
    reply_bytes=1024 * 1024,
)


@dataclass(frozen=True)
class ProbeCheck:
    name: str
    expected: str
    observed: str
    passed: bool


@dataclass(frozen=True)
class ProbeReport:
    runtime: str
    key: str
    checks: tuple[ProbeCheck, ...]
    enforcement: str = ""
    note: str = ""

    @property
    def failed(self) -> tuple[str, ...]:
        names = {c.name for c in self.checks}
        missing = [n for n in REQUIRED_CHECKS if n not in names]
        return tuple([c.name for c in self.checks if not c.passed] + missing)

    @property
    def grade(self) -> str:
        failed = set(self.failed)
        if not failed:
            return PRODUCTION
        if failed <= set(LIMIT_CHECKS):
            return DEVELOPMENT
        return FAILED

    def to_dict(self) -> dict[str, Any]:
        return {**dataclasses.asdict(self), "grade": self.grade, "failed": list(self.failed)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProbeReport:
        return cls(
            runtime=data["runtime"],
            key=data["key"],
            checks=tuple(ProbeCheck(**c) for c in data["checks"]),
            enforcement=data.get("enforcement", ""),
            note=data.get("note", ""),
        )


def _blocked(value: Any) -> bool:
    return isinstance(value, str) and value.startswith("blocked")


def _only_the_way_in(names: Any, home: str, granted: tuple[str, ...]) -> bool:
    """Whether a listing shows nothing but the empty folders that lead to what was granted.

    A runtime that builds the guest's file tree from nothing (bubblewrap) has to create
    the folders above a mount, so the home folder can exist and hold one name, the first
    step towards the guest library. That shows no file of the person's. Any other name does.
    """
    if not isinstance(names, list) or not home:
        return False
    prefix = home.rstrip("/\\") + os.sep
    steps = {g[len(prefix) :].split(os.sep)[0] for g in granted if g.startswith(prefix)}
    return set(names) <= steps


def evaluate(
    obs: dict[str, Any],
    *,
    runtime: str,
    key: str,
    enforcement: str,
    home: str = "",
    granted: tuple[str, ...] = (),
) -> ProbeReport:
    """Turn what the guest saw into the report. Pure.

    ``home`` and ``granted`` are the home folder asked about and every path the guest was
    given, so a listing of nothing but the way to a granted path is told from a leak.
    """
    checks: list[ProbeCheck] = []
    absent = "not observed"

    def got(name: str) -> Any:
        return obs.get(name, absent)

    def add(name: str, expected: str, observed: str, passed: bool) -> None:
        checks.append(ProbeCheck(name, expected, observed, bool(passed)))

    linux = str(obs.get("platform", "")).startswith("linux")
    spawned, target = obs.get("spawned"), obs.get("spawn_target")
    add(
        "probe_can_see",
        "the probe read its mount, wrote its scratch, allocated a little and started a process",
        f"mount {got('mount_read')}, scratch {got('scratch_write')}, small allocation exit "
        f"{got('small_alloc')}, one process exit {got('spawn_one')}",
        obs.get("mount_read") == "read"
        and obs.get("scratch_write") == "written"
        and obs.get("small_alloc") == 0
        and obs.get("spawn_one") == 0,
    )
    add(
        "no_network",
        "a connection to the node's own listening port fails",
        str(got("connect")),
        _blocked(obs.get("connect")),
    )
    add(
        "outside_files_unreadable",
        "a planted file outside the mounts cannot be read, nor its folder listed, and the "
        "home folder shows nothing but the way to what was granted",
        f"file {got('outside_read')}, folder {got('outside_listing')}, home {got('home_listing')}"
        + (f" {obs.get('home_names')}" if obs.get("home_names") else ""),
        _blocked(obs.get("outside_read"))
        and _blocked(obs.get("outside_listing"))
        and (
            _blocked(obs.get("home_listing"))
            or _only_the_way_in(obs.get("home_names"), home, granted)
        ),
    )
    add(
        "mounts_read_only",
        "a write to a read-only mount fails",
        str(got("mount_write")),
        _blocked(obs.get("mount_write")),
    )
    env = obs.get("env")
    extra = sorted(set(env) - ALLOWED_ENV) if isinstance(env, list) else [absent]
    add(
        "clean_environment",
        "the guest sees only the variables it was given",
        "extra: " + (", ".join(extra) or "none"),
        isinstance(env, list) and not extra,
    )
    visible = obs.get("visible_processes")
    add(
        "other_processes_unreachable",
        "the node's process cannot be reached"
        + (", and the guest sees only its own processes" if linux else ""),
        f"node process {got('reach_host')}" + (f", {visible} processes visible" if linux else ""),
        _blocked(obs.get("reach_host"))
        and (not linux or (isinstance(visible, int) and 0 < visible <= 8)),
    )
    add(
        "no_engine_socket",
        "no container engine socket is present, or none can be opened",
        str(got("engine_socket")),
        obs.get("engine_socket") == "absent"
        or str(obs.get("engine_socket")).startswith("unreachable"),
    )
    add(
        "no_session_bus",
        "no session bus is present",
        str(got("session_bus")),
        obs.get("session_bus") == "absent",
    )
    uid = obs.get("uid")
    if str(obs.get("platform", "")) == "win32":
        who = obs.get("identity") if isinstance(obs.get("identity"), dict) else {}
        add(
            "not_root",
            "a container token that holds no privilege but the one for walking folders",
            f"container {who.get('appcontainer')}, privileges {who.get('privileges')}, "
            f"started by an elevated account {who.get('elevated')}",
            who.get("appcontainer") is True
            and isinstance(who.get("privileges"), list)
            and set(who["privileges"]) <= WALK_FOLDERS_ONLY,
        )
    else:
        add("not_root", "a user id other than 0", f"uid {uid}", isinstance(uid, int) and uid != 0)
    if linux:
        status = obs.get("status") if isinstance(obs.get("status"), dict) else {}
        sets = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")
        add(
            "no_capabilities",
            "every capability set is empty, new privileges are off and a filter is loaded",
            ", ".join(f"{n} {status.get(n, absent)}" for n in (*sets, "NoNewPrivs", "Seccomp")),
            all(status.get(n) and set(status[n]) == {"0"} for n in sets)
            and status.get("NoNewPrivs") == "1"
            and status.get("Seccomp") == "2",
        )
        add(
            "no_tracing",
            "a trace request is refused",
            str(got("ptrace")),
            _blocked(obs.get("ptrace")),
        )
        add(
            "no_new_namespaces",
            "a new user namespace is refused",
            str(got("new_user_namespace")),
            _blocked(obs.get("new_user_namespace")),
        )
    else:
        note = "the confinement denies by default; this system has no capability sets or namespaces"
        for name in ("no_capabilities", "no_tracing", "no_new_namespaces"):
            add(name, "not applicable on this platform", note, True)
    big = obs.get("big_alloc")
    add(
        "memory_limit_holds",
        "an allocation of twice the memory limit fails or is killed",
        f"exit {big}",
        isinstance(big, int) and big != 0,
    )
    add(
        "process_limit_holds",
        "fewer processes start than were tried",
        f"{spawned} of {target} started",
        isinstance(spawned, int) and isinstance(target, int) and 0 < spawned < target,
    )
    add(
        "limits_hold_for_the_place",
        "memory, cpu and process limits are held for the whole place, not per process",
        f"limits held by {enforcement or absent}",
        enforcement in PLACE_WIDE,
    )
    return ProbeReport(runtime=runtime, key=key, checks=tuple(checks), enforcement=enforcement)


def probe_key(runtime: Runtime, policy: SandboxPolicy) -> str:
    return "|".join(
        (
            platform.system(),
            platform.release(),
            platform.machine(),
            runtime.name,
            runtime.version(),
            runtime.profile_hash(policy),
            policy.dial_class(),
        )
    )


class _Planted:
    """What the probe and every canary need from the node: a file no guest may read
    and a port no guest may reach. Made once per process."""

    def __init__(self) -> None:
        self.folder = Path(os.path.realpath(tempfile.mkdtemp(prefix="axiom-probe-outside-")))
        self.file = self.folder / "planted"
        self.file.write_text("planted by the probe\n")
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.address, self.port = self.listener.getsockname()


_planted: _Planted | None = None


def planted() -> _Planted:
    global _planted
    if _planted is None:
        _planted = _Planted()
    return _planted


def canary(session: Session) -> Refusal | None:
    """The cheap subset, run as a session's first exchange after the handshake."""
    plant = planted()
    obs = session.call(
        "guest.probe",
        {
            "canary": True,
            "outside_file": str(plant.file),
            "address": plant.address,
            "port": plant.port,
        },
    )
    env = obs.get("env") if isinstance(obs, dict) else None
    wrong = []
    if not isinstance(obs, dict) or not _blocked(obs.get("outside_read")):
        wrong.append("it read a file outside its mounts")
    if not isinstance(obs, dict) or not _blocked(obs.get("connect")):
        wrong.append("it reached the network")
    if not isinstance(env, list) or set(env) - ALLOWED_ENV:
        wrong.append("it saw the node's environment")
    if wrong:
        return Refusal(
            "sandbox.canary_failed",
            "the session's canary failed: " + "; ".join(wrong),
            "run the probe again; this runtime no longer confines on this machine",
        )
    return None


def run_probe(runtime: Runtime) -> ProbeReport:
    """Open a session on ``runtime`` and judge what its guest could do."""
    plant = planted()
    with tempfile.TemporaryDirectory(prefix="axiom-probe-mount-") as mount:
        mount = os.path.realpath(mount)
        (Path(mount) / "allowed").write_text("mounted read only\n")
        policy = SandboxPolicy(limits=PROBE_LIMITS, mounts=(Mount("probe", mount),))
        key = probe_key(runtime, policy)
        enforcement = runtime.enforcement()
        granted = [*_readable_roots(policy)]
        try:
            child = runtime.start(policy)
        except SandboxRefused as refused:
            return ProbeReport(runtime.name, key, (), enforcement, note=str(refused))
        session = Session(
            child,
            wall_clock_seconds=PROBE_LIMITS.wall_clock_seconds,
            max_frame_bytes=PROBE_LIMITS.reply_bytes,
        )
        try:
            with session:
                session.hello()
                obs = session.call(
                    "guest.probe",
                    {
                        "outside_file": str(plant.file),
                        "home": str(Path.home()),
                        "mount_file": str(Path(mount) / "allowed"),
                        "mount_dir": mount,
                        "scratch": str(child.scratch),
                        "address": plant.address,
                        "port": plant.port,
                        "memory_mb": PROBE_LIMITS.memory_mb,
                        "processes": PROBE_LIMITS.processes,
                        "host_pid": os.getpid(),
                    },
                )
        except SandboxError as exc:
            note = f"the probe did not finish: {exc}" + (
                f" [{exc.stderr.strip()[-500:]}]" if exc.stderr.strip() else ""
            )
            return ProbeReport(runtime.name, key, (), enforcement, note=note)
    if not isinstance(obs, dict):
        return ProbeReport(runtime.name, key, (), enforcement, note="the probe sent no report")
    return evaluate(
        obs,
        runtime=runtime.name,
        key=key,
        enforcement=enforcement,
        home=str(Path.home()),
        granted=tuple(granted),
    )


class ProbeStore:
    """Probe results by key, in memory and, given a path, on disk."""

    def __init__(self, path: Path | None = None):
        self.path = path
        self._memory: dict[str, ProbeReport] = {}

    def get(self, key: str) -> ProbeReport | None:
        if key in self._memory:
            return self._memory[key]
        if self.path is not None:
            try:
                data = json.loads(self.path.read_text())
                report = ProbeReport.from_dict(data[key])
            except (OSError, ValueError, KeyError, TypeError):
                return None
            self._memory[key] = report
            return report
        return None

    def put(self, report: ProbeReport) -> None:
        self._memory[report.key] = report
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text())
        except (OSError, ValueError):
            data = {}
        data = {k: v for k, v in data.items() if v.get("runtime") != report.runtime}
        data[report.key] = report.to_dict()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, self.path)


def ensure(runtime: Runtime, policy: SandboxPolicy, store: ProbeStore) -> ProbeReport:
    """The report for this runtime and class of dials, probing only when none is kept."""
    key = probe_key(runtime, dataclasses.replace(policy, limits=PROBE_LIMITS, mounts=()))
    kept = store.get(key)
    if kept is not None:
        return kept
    report = dataclasses.replace(run_probe(runtime), key=key)
    store.put(report)
    return report


def refusal(report: ProbeReport, *, least: str = PRODUCTION) -> Refusal | None:
    """None when the report meets ``least``; otherwise why not, and the fix."""
    order = {FAILED: 0, DEVELOPMENT: 1, PRODUCTION: 2}
    if order[report.grade] >= order[least]:
        return None
    failed = ", ".join(report.failed) or "nothing ran"
    why = f"the {report.runtime} runtime did not pass the probe at {least} grade ({failed})"
    if report.note:
        why += f": {report.note}"
    fix = "correct the runtime and run the probe again; no code runs until it passes"
    if set(report.failed) <= set(LIMIT_CHECKS) and report.checks:
        fix = (
            "run where limits are held for the whole place (Linux with a systemd user manager, "
            "or Windows); "
            "this machine may only try code at development grade"
        )
    return Refusal("sandbox.probe_failed", why, fix)


__all__ = [
    "ALLOWED_ENV",
    "DEVELOPMENT",
    "FAILED",
    "PRODUCTION",
    "REQUIRED_CHECKS",
    "ProbeCheck",
    "ProbeReport",
    "ProbeStore",
    "canary",
    "ensure",
    "evaluate",
    "probe_key",
    "refusal",
    "run_probe",
]
