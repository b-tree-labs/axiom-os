# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The container backend: one hardened, wiped container per run (ADR-297 D5, slice A2).

It drives the ``docker`` command line through one injectable runner, so every
argument can be asserted without an engine. It holds no credential, opens no
connection of its own and listens for nothing.

What a run gets: no privilege, no capability, a read-only root, a memory-backed
work directory of a stated size, a non-root user, a process limit, cpu and
memory limits, no network unless egress is declared, no engine socket, and no
path from the machine except one declared read-only cache. What it leaves: the
regular files under one declared output directory, within stated sizes.

Ownership is by label. Everything this backend creates carries
``axiom.workloads=1``, ``axiom.workloads.backend=container`` and the run's id;
nothing without those labels is ever stopped, removed or counted, whatever its
name. The labels are read back from the engine before every such step.

Limits a reader must know (also in ``docs/spec.md``):

- A container shares the machine's kernel. This is for an organization's own
  private code, not for controlled or model-written work.
- Egress is none, or one named network. Addresses are not filtered.
- Wall clock is enforced when something looks: ``poll``, ``describe`` or
  ``sweep``. Nothing here runs on a timer.
- The output volume has no size limit while the run writes to it; the limits
  apply to what is copied out. A run can fill the engine's store until its wall
  clock ends it.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from axiom.agents.runs.handle import RunHandle
from axiom.extensions.builtins.workloads.backend import (
    BackendHandle,
    BackendState,
    NotFinished,
    UnknownHandle,
)
from axiom.extensions.builtins.workloads.cap import CapRoom, ResourceGroup, room
from axiom.extensions.builtins.workloads.fit import Egress, Refusal, Resources

BACKEND_NAME = "container"
OWNER_LABEL = "axiom.workloads"
OWNER_VALUE = "1"
BACKEND_LABEL = "axiom.workloads.backend"
RUN_LABEL = "axiom.workloads.run"
WALL_LABEL = "axiom.workloads.wall_clock_seconds"
DISK_LABEL = "axiom.workloads.disk_mb"
OUTPUTS_LABEL = "axiom.workloads.outputs"
NAME_PREFIX = "axiom-workloads-"

WORK_DIR = "/work"
OUTPUT_MOUNT = "/out"
OUTPUT_LEAF = "files"
OUTPUT_DIR = f"{OUTPUT_MOUNT}/{OUTPUT_LEAF}"

_RUN_ID = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,95}$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CREDENTIAL = re.compile(r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|API_?KEY|PRIVATE_?KEY", re.I)
_NUMERIC_USER = re.compile(r"^(\d+):(\d+)$")
_HOLDING = frozenset({"created", "running", "paused", "restarting"})
_NOT_AN_EGRESS_NETWORK = frozenset({"", "none", "host", "bridge", "default"})


@dataclass(frozen=True)
class Completed:
    """What one command returned."""

    returncode: int
    stdout: bytes = b""
    stderr: str = ""
    truncated: bool = False
    """Standard output passed the limit and the command was stopped."""


class Runner(Protocol):
    def __call__(
        self,
        argv: Sequence[str],
        *,
        stdin: bytes | None = None,
        timeout: float = 60.0,
        stdout_limit: int | None = None,
    ) -> Completed: ...


def docker_runner(
    argv: Sequence[str],
    *,
    stdin: bytes | None = None,
    timeout: float = 60.0,
    stdout_limit: int | None = None,
) -> Completed:
    """Run one command: arguments as a list, never through a shell, always with a deadline."""
    args = [str(a) for a in argv]
    try:
        if stdout_limit is None:
            done = subprocess.run(  # noqa: S603 - a list, no shell
                args, input=stdin, capture_output=True, timeout=timeout, check=False
            )
            return Completed(done.returncode, done.stdout, done.stderr.decode("utf-8", "replace"))
        proc = subprocess.Popen(  # noqa: S603 - a list, no shell
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
        )
    except FileNotFoundError:
        return Completed(127, b"", f"{args[0]} is not installed")
    except subprocess.TimeoutExpired:
        return Completed(124, b"", f"no answer within {timeout:g} seconds")
    timer = threading.Timer(timeout, proc.kill)
    timer.start()
    chunks: list[bytes] = []
    size = 0
    truncated = False
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            size += len(chunk)
            if size > stdout_limit:
                truncated = True
                proc.kill()
                break
            chunks.append(chunk)
        proc.wait()
    finally:
        timer.cancel()
    return Completed(proc.returncode, b"".join(chunks), "", truncated)


@dataclass(frozen=True)
class CacheMount:
    """The one path from the machine a run may see: a dependency cache, read-only.

    Only the mount contract exists in this slice. Nothing fills the cache and
    nothing addresses it by content yet.
    """

    host_path: str
    container_path: str = "/cache"
    read_only: bool = True


@dataclass(frozen=True)
class OutputLimits:
    """How much may leave with the results."""

    max_file_bytes: int = 8 * 1024 * 1024
    max_total_bytes: int = 32 * 1024 * 1024
    max_files: int = 256


@dataclass(frozen=True)
class ContainerSpec:
    """What one run is started from. Every limit is stated; none is defaulted to "unlimited"."""

    image: str
    """A declared image that is already on the node. It is never pulled."""
    command: tuple[str, ...]
    resources: Resources
    egress: tuple[Egress, ...] = ()
    cache: CacheMount | None = None
    env: Mapping[str, str] = field(default_factory=dict)
    pids_limit: int = 128
    user: str = "65534:65534"
    outputs: OutputLimits = field(default_factory=OutputLimits)
    work_exec: bool = False
    """Whether files in the work directory may be executed. Off unless the kind needs it."""


class ContainerRefused(RuntimeError):
    """The backend will not start this, and says why and what to change."""

    def __init__(self, *refusals: Refusal) -> None:
        super().__init__("; ".join(f"{r.why} ({r.fix})" for r in refusals))
        self.refusals = tuple(refusals)


@dataclass(frozen=True)
class ContainerStatus:
    state: BackendState
    exit_code: int | None = None
    reason: str = ""
    """Why it failed: ``exit_code_<n>``, ``memory_limit_exceeded``, ``wall_clock_exceeded``."""
    container_id: str = ""


@dataclass(frozen=True)
class Swept:
    kind: str
    """``container`` or ``volume``."""
    name: str
    run_id: str
    reason: str


@dataclass(frozen=True)
class SweepReport:
    removed: tuple[Swept, ...] = ()
    killed: tuple[Swept, ...] = ()
    error: str = ""


class _EngineUnavailable(RuntimeError):
    pass


def container_name(run_id: str) -> str:
    return NAME_PREFIX + run_id


def volume_name(run_id: str) -> str:
    return container_name(run_id) + "-out"


def owner_labels(run_id: str) -> dict[str, str]:
    return {OWNER_LABEL: OWNER_VALUE, BACKEND_LABEL: BACKEND_NAME, RUN_LABEL: run_id}


def _refusal(code: str, why: str, fix: str) -> Refusal:
    return Refusal(code=code, why=why, fix=fix)


def check_spec(spec: ContainerSpec, *, egress_network: str = "") -> tuple[Refusal, ...]:
    """Every reason this spec may not be started. Pure; nothing is asked of the engine."""
    out: list[Refusal] = []
    if not spec.image or spec.image.startswith("-") or any(c.isspace() for c in spec.image):
        out.append(_refusal("image_not_declared", "the run names no usable image",
                            "declare an image that is already on the node"))
    user = _NUMERIC_USER.match(spec.user)
    if spec.user in ("root", "root:root") or (user and int(user.group(1)) == 0):
        out.append(_refusal("runs_as_root", "the run asks to be root inside its container",
                            "name a numeric user other than 0"))
    elif not user:
        out.append(_refusal("user_not_numeric", f"the user {spec.user!r} is not uid:gid",
                            "name the user as two numbers, for example 65534:65534"))
    if spec.pids_limit <= 0:
        out.append(_refusal("pids_limit_missing", "the run states no process limit",
                            "state a process limit above zero"))
    res = spec.resources
    for name in ("cpu_cores", "memory_mb", "disk_mb", "wall_clock_seconds"):
        if getattr(res, name) <= 0:
            out.append(_refusal(f"limit_missing.{name}",
                                f"the run states no {name}; zero means none, not unlimited",
                                f"state {name} above zero"))
    if res.gpu_count > 0:
        out.append(_refusal("gpu_not_available", "the container backend has no gpu to give",
                            "ask for no gpu, or place the run on a target that has one"))
    if spec.egress and (
        egress_network in _NOT_AN_EGRESS_NETWORK or egress_network.startswith("container:")
    ):
        out.append(_refusal(
            "egress_network_not_declared",
            "the run declares egress and this backend has no named egress-only network",
            "declare an egress-only network on the backend, or remove the egress from the run"))
    cache = spec.cache
    if cache is not None:
        if not cache.read_only:
            out.append(_refusal("cache_must_be_read_only", "the run asks for a writable cache",
                                "mount the cache read-only; only a trusted workload fills it"))
        host = cache.host_path
        inside = cache.container_path
        bad_host = (
            not host.startswith("/") or os.path.normpath(host) == "/" or "docker.sock" in host
            or ".." in host.split("/") or "," in host
        )
        bad_inside = (
            not inside.startswith("/") or "," in inside or os.path.normpath(inside) == "/"
            or any(inside == p or inside.startswith(p + "/") for p in (WORK_DIR, OUTPUT_MOUNT))
        )
        if bad_host or bad_inside:
            out.append(_refusal("cache_path_not_allowed",
                                "the cache path is not a plain absolute directory of its own",
                                "name an absolute cache directory that is not the root, the "
                                "engine socket, the work directory or the output directory"))
    for name in spec.env:
        if not _ENV_NAME.match(name):
            out.append(_refusal("environment_name_invalid",
                                f"{name!r} is not an environment variable name",
                                "use letters, digits and underscores"))
        elif _CREDENTIAL.search(name):
            out.append(_refusal("credential_in_environment",
                                f"the environment variable {name} looks like a credential",
                                "a run gets its credentials from the secret steward at run "
                                "time, never from its spec"))
    return tuple(out)


def create_argv(
    run_id: str, spec: ContainerSpec, *, group: ResourceGroup, egress_network: str = ""
) -> list[str]:
    """The exact ``docker create`` arguments for one run. Pure."""
    res = spec.resources
    uid, _, gid = spec.user.partition(":")
    name = container_name(run_id)
    out = spec.outputs
    labels = {
        **owner_labels(run_id),
        WALL_LABEL: str(res.wall_clock_seconds),
        DISK_LABEL: str(res.disk_mb),
        OUTPUTS_LABEL: f"{out.max_file_bytes}:{out.max_total_bytes}:{out.max_files}",
    }
    argv = ["docker", "create", "--name", name]
    for key, value in labels.items():
        argv += ["--label", f"{key}={value}"]
    argv += [
        "--pull", "never",
        "--restart", "no",
        "--user", spec.user,
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "--tmpfs",
        f"{WORK_DIR}:rw,{'exec' if spec.work_exec else 'noexec'},nosuid,nodev,"
        f"size={res.disk_mb}m,uid={uid},gid={gid},mode=0700",
        # The engine mounts a writable message-queue directory even with no ipc; cover it.
        "--tmpfs", "/dev/mqueue:ro,noexec,nosuid,nodev,size=4k",
        "--mount", f"type=volume,src={volume_name(run_id)},dst={OUTPUT_MOUNT}",
    ]
    if spec.cache is not None:
        argv += ["--mount", f"type=bind,src={spec.cache.host_path},"
                            f"dst={spec.cache.container_path},readonly"]
    argv += [
        "--workdir", WORK_DIR,
        "--network", egress_network if spec.egress else "none",
        "--ipc", "none",
        "--pids-limit", str(spec.pids_limit),
        "--cpus", f"{res.cpu_cores:g}",
        "--cpu-shares", "2",
        "--memory", f"{res.memory_mb}m",
        "--memory-swap", f"{res.memory_mb}m",
        "--oom-score-adj", "500",
        "--log-opt", "max-size=1m",
        "--log-opt", "max-file=2",
    ]
    if group.cgroup_parent:
        argv += ["--cgroup-parent", group.cgroup_parent]
    fixed = {"HOME": WORK_DIR, "AXIOM_WORK_DIR": WORK_DIR, "AXIOM_OUTPUT_DIR": OUTPUT_DIR}
    for key, value in {**dict(spec.env), **fixed}.items():
        argv += ["--env", f"{key}={value}"]
    return [*argv, spec.image, *spec.command]


_NO_VALUE = frozenset({"--read-only", "--privileged"})
_FORBIDDEN = frozenset({
    "--privileged", "--cap-add", "--device", "--volume", "-v", "--pid", "--userns", "--uts",
    "--volumes-from", "--cgroupns", "--device-cgroup-rule", "--publish", "-p", "--publish-all",
})
_REQUIRED = ("--read-only", "--cap-drop", "--security-opt", "--pids-limit", "--memory",
             "--memory-swap", "--cpus", "--network", "--user", "--tmpfs")


def loosened(argv: Sequence[str]) -> list[str]:
    """Every way a ``docker create`` argument list is looser than this backend allows.

    The last check before anything is created, and the negative control for the
    argument tests: an empty list means hardened. Only options are read; the
    image and the run's own command are not.
    """
    options: list[tuple[str, str]] = []
    i = 2
    while i < len(argv) and argv[i].startswith("-"):
        if argv[i] in _NO_VALUE:
            options.append((argv[i], ""))
            i += 1
        else:
            options.append((argv[i], argv[i + 1] if i + 1 < len(argv) else ""))
            i += 2
    problems: list[str] = []
    seen = {name for name, _ in options}
    for name, value in options:
        shown = f"{name} {value}".strip()
        if name in _FORBIDDEN:
            problems.append(name)
        elif name in ("--mount", "--tmpfs") and "docker.sock" in value:
            problems.append(shown)
        elif name == "--network" and (value in ("host", "bridge", "default")
                                      or value.startswith("container:")):
            problems.append(shown)
        elif name == "--ipc" and value != "none":
            problems.append(shown)
        elif name == "--mount" and value.startswith("type=bind") and not value.endswith(",readonly"):
            problems.append(shown)
        elif name == "--mount" and not value.startswith(("type=bind", "type=volume")):
            problems.append(shown)
        elif name == "--user" and value.split(":")[0] in ("0", "root", ""):
            problems.append(shown)
        elif name == "--security-opt" and value != "no-new-privileges":
            problems.append(shown)
        elif name == "--cap-drop" and value != "ALL":
            problems.append(shown)
        elif name == "--pull" and value != "never":
            problems.append(shown)
    problems += [f"{name} is missing" for name in _REQUIRED if name not in seen]
    return problems


def _when(text: str | None) -> datetime | None:
    """An engine timestamp, or None for its zero value."""
    if not text or text.startswith("0001-"):
        return None
    match = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)?$", text)
    if not match:
        return None
    fraction = (match.group(2) or "")[:7]
    zone = match.group(3) or "Z"
    try:
        return datetime.fromisoformat(
            match.group(1) + fraction + ("+00:00" if zone == "Z" else zone)
        )
    except ValueError:
        return None


def _labels(record: Mapping[str, Any]) -> Mapping[str, str]:
    return (record.get("Config") or {}).get("Labels") or {}


def _is_ours(labels: Mapping[str, str] | None, run_id: str | None = None) -> bool:
    labels = labels or {}
    if labels.get(OWNER_LABEL) != OWNER_VALUE or labels.get(BACKEND_LABEL) != BACKEND_NAME:
        return False
    run = labels.get(RUN_LABEL, "")
    return bool(run) and (run_id is None or run == run_id)


def _limits_of(record: Mapping[str, Any]) -> OutputLimits:
    """The output limits the run was started with, read back from its own labels."""
    try:
        one, total, count = (int(v) for v in _labels(record).get(OUTPUTS_LABEL, "").split(":"))
    except ValueError:
        return OutputLimits()
    return OutputLimits(max_file_bytes=one, max_total_bytes=total, max_files=count)


def read_outputs(data: bytes, dest: str, limits: OutputLimits) -> dict[str, Any]:
    """Take the regular files of one output directory out of an archive, within the limits.

    Nothing is extracted by the archive library. Each regular file is written by
    hand, without its mode, to a new file that must not already exist. A link, a
    device or a path that leaves the directory is refused and named.
    """
    files: dict[str, dict[str, Any]] = {}
    refused: list[dict[str, str]] = []
    total = 0
    truncated = False
    os.makedirs(dest, mode=0o700, exist_ok=True)
    try:
        with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as archive:
            for member in archive:
                name = member.name
                while name.startswith("./"):
                    name = name[2:]
                parts = [p for p in name.split("/") if p not in ("", ".")]
                if name.startswith("/") or ".." in parts or not parts or parts[0] != OUTPUT_LEAF:
                    refused.append({"name": name, "reason": "outside the output directory"})
                    continue
                rel = "/".join(parts[1:])
                if member.isdir():
                    continue
                if not member.isreg() or not rel:
                    refused.append({"name": rel or name, "reason": "not a regular file"})
                    continue
                if len(files) >= limits.max_files:
                    refused.append({"name": rel, "reason": f"more than {limits.max_files} files"})
                    continue
                if member.size > limits.max_file_bytes:
                    refused.append(
                        {"name": rel, "reason": f"larger than {limits.max_file_bytes} bytes"})
                    continue
                if total + member.size > limits.max_total_bytes:
                    refused.append(
                        {"name": rel,
                         "reason": f"the total would pass {limits.max_total_bytes} bytes"})
                    continue
                source = archive.extractfile(member)
                if source is None:
                    refused.append({"name": rel, "reason": "not a regular file"})
                    continue
                path = os.path.join(dest, *parts[1:])
                os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
                try:
                    fd = os.open(path, flags, 0o644)
                except OSError:
                    refused.append({"name": rel, "reason": "already collected"})
                    continue
                digest = hashlib.sha256()
                with os.fdopen(fd, "wb") as out:
                    while True:
                        chunk = source.read(65536)
                        if not chunk:
                            break
                        digest.update(chunk)
                        out.write(chunk)
                os.chmod(path, 0o644)
                total += member.size
                files[rel] = {"path": path, "bytes": member.size, "sha256": digest.hexdigest()}
    except (tarfile.TarError, EOFError, OSError):
        truncated = True
    return {"directory": dest, "files": files, "refused": refused, "truncated": truncated}


def engine_info(runner: Runner = docker_runner) -> dict[str, Any]:
    """The engine's ``info`` record, for choosing the resource group and the default cap."""
    done = runner(["docker", "info", "--format", "{{json .}}"], timeout=30.0)
    if done.returncode != 0:
        raise RuntimeError("the container engine did not answer; it is not started from here")
    return json.loads(done.stdout.decode("utf-8", "replace"))


class ContainerBackend:
    """An isolation backend that runs each run alone in one container."""

    name = BACKEND_NAME

    def __init__(
        self,
        *,
        group: ResourceGroup,
        collect_root: str,
        spec_for: Callable[[RunHandle], ContainerSpec | None] | None = None,
        runner: Runner = docker_runner,
        egress_network: str = "",
        clock: Callable[[], datetime] | None = None,
        max_age_seconds: int = 24 * 3600,
    ) -> None:
        self.group = group
        self._collect_root = collect_root
        self._spec_for = spec_for
        self._run = runner
        self._egress_network = egress_network
        self._clock = clock or (lambda: datetime.now(UTC))
        self._max_age = max_age_seconds
        self._lock = threading.Lock()
        self._cancelled: set[str] = set()
        self._collected: dict[str, Mapping[str, Any]] = {}
        self._wall_killed: set[str] = set()

    # ---- the four calls ------------------------------------------------------

    def submit(self, run: RunHandle) -> BackendHandle:
        spec = self._spec_for(run) if self._spec_for is not None else None
        if spec is None:
            raise ContainerRefused(_refusal(
                "spec_not_declared",
                f"nothing declares the image, command and limits for the run {run.id}",
                "give the backend a spec for the run before it is submitted"))
        return self.start(run.id, spec)

    def poll(self, handle: BackendHandle) -> BackendState:
        return self.describe(handle).state

    def cancel(self, handle: BackendHandle) -> None:
        self._check_handle(handle)
        if handle.run_id in self._cancelled or handle.run_id in self._collected:
            return
        record = self._owned(handle)
        if record is None:
            return
        status = self._status(record)
        if status.state is BackendState.FINISHED:
            return
        self._remove_container(record)
        self._remove_volume(handle.run_id)
        if not status.state.terminal:
            self._cancelled.add(handle.run_id)

    def collect(self, handle: BackendHandle) -> Mapping[str, Any]:
        self._check_handle(handle)
        if handle.run_id in self._collected:
            return self._collected[handle.run_id]
        record = self._owned(handle)
        if record is None:
            raise UnknownHandle(f"{handle.job_id} has no container to collect from")
        if self._status(record).state is not BackendState.FINISHED:
            raise NotFinished(f"{handle.job_id} has not finished; poll it until it has")
        limits = _limits_of(record)
        done = self._run(
            ["docker", "cp", f"{record['Id']}:{OUTPUT_DIR}", "-"],
            timeout=120.0,
            stdout_limit=self.stream_limit(limits),
        )
        out = read_outputs(done.stdout, os.path.join(self._collect_root, handle.run_id), limits)
        out["truncated"] = bool(out["truncated"] or done.truncated)
        removed = self._remove_container(record)
        out["wiped"] = bool(self._remove_volume(handle.run_id) and removed)
        self._collected[handle.run_id] = out
        return out

    # ---- beside the four calls -------------------------------------------------

    def start(self, run_id: str, spec: ContainerSpec) -> BackendHandle:
        """Start one container for ``run_id``, or return the handle it already has."""
        if not _RUN_ID.match(run_id or ""):
            raise ContainerRefused(_refusal("run_id_invalid", "the run id is not a plain name",
                                            "use letters, digits, underscore, dot and dash"))
        refusals = check_spec(spec, egress_network=self._egress_network)
        if refusals:
            raise ContainerRefused(*refusals)
        argv = create_argv(run_id, spec, group=self.group, egress_network=self._egress_network)
        problems = loosened(argv)
        if problems:
            raise ContainerRefused(_refusal("arguments_loosened",
                                            "the container arguments are looser than allowed: "
                                            + ", ".join(problems),
                                            "this is a defect in the backend; do not run it"))
        handle = BackendHandle(BACKEND_NAME, container_name(run_id), run_id)
        with self._lock:
            listed = self._ids(run_id)
            if listed is None:
                raise ContainerRefused(_refusal(
                    "engine_unavailable", "the container engine did not answer",
                    "start the container engine; this backend never starts it"))
            if listed:
                return handle
            fit = room(self.group.cap, self._holding(), spec.resources)
            if not fit.ok:
                raise ContainerRefused(*fit.refusals)
            return self._create(run_id, spec, argv, handle)

    def describe(self, handle: BackendHandle) -> ContainerStatus:
        """The state with its exit code and the reason a run failed."""
        self._check_handle(handle)
        if handle.run_id in self._cancelled:
            return ContainerStatus(BackendState.CANCELLED)
        if handle.run_id in self._collected:
            return ContainerStatus(BackendState.FINISHED, 0)
        try:
            record = self._owned(handle)
        except _EngineUnavailable:
            return ContainerStatus(BackendState.LOST, reason="engine_unavailable")
        if record is None:
            return ContainerStatus(BackendState.LOST, reason="no_container")
        status = self._status(record)
        if status.state is BackendState.RUNNING and self._overdue(record):
            self._run(["docker", "kill", record["Id"]], timeout=30.0)
            self._wall_killed.add(handle.run_id)
            return ContainerStatus(BackendState.FAILED, 137, "wall_clock_exceeded", record["Id"])
        return status

    def usage(self) -> CapRoom:
        """What hosted work holds of the cap and what is free, in ``Resources``."""
        return room(self.group.cap, self._holding())

    def sweep(
        self, *, known_runs: Collection[str] | None = None, max_age_seconds: int | None = None
    ) -> SweepReport:
        """Remove labelled leftovers and end overdue runs. Reports everything it did.

        A labelled container is removed when it is older than the age limit, or
        when ``known_runs`` is given and its run is not in it. A labelled volume
        goes with its run. A running container past its wall clock is killed and
        left for its record. Nothing without this backend's labels is touched.
        """
        limit = self._max_age if max_age_seconds is None else max_age_seconds
        now = self._clock()
        removed: list[Swept] = []
        killed: list[Swept] = []
        gone: dict[str, str] = {}
        remaining: set[str] = set()
        ids = self._ids(None)
        if ids is None:
            return SweepReport(error="the container engine did not answer; nothing was swept")
        for ref in ids:
            try:
                record = self._inspect(ref)
            except _EngineUnavailable:
                continue
            if record is None or not _is_ours(_labels(record)):
                continue
            run_id = _labels(record)[RUN_LABEL]
            name = str(record.get("Name", "")).lstrip("/")
            created = _when(record.get("Created"))
            reason = ""
            if created is not None and (now - created).total_seconds() > limit:
                reason = f"older than {limit} seconds"
            elif known_runs is not None and run_id not in known_runs:
                reason = "its run is no longer known"
            if reason:
                if self._remove_container(record):
                    removed.append(Swept("container", name, run_id, reason))
                    gone[run_id] = reason
                else:
                    remaining.add(run_id)
                continue
            remaining.add(run_id)
            if self._status(record).state is BackendState.RUNNING and self._overdue(record):
                self._run(["docker", "kill", record["Id"]], timeout=30.0)
                killed.append(Swept("container", name, run_id, "wall_clock_exceeded"))
        for name, record in self._volumes():
            labels = record.get("Labels") or {}
            run_id = labels[RUN_LABEL]
            if run_id in remaining:
                continue
            created = _when(record.get("CreatedAt"))
            reason = gone.get(run_id, "")
            if not reason and known_runs is not None and run_id not in known_runs:
                reason = "its run is no longer known"
            if not reason and created is not None and (now - created).total_seconds() > limit:
                reason = f"older than {limit} seconds"
            if reason and self._remove_volume(run_id, name=name):
                removed.append(Swept("volume", name, run_id, reason))
        return SweepReport(tuple(removed), tuple(killed))

    @staticmethod
    def stream_limit(limits: OutputLimits) -> int:
        """The most bytes of archive a collection reads before it stops the copy."""
        return limits.max_total_bytes + limits.max_files * 1024 + 64 * 1024

    # ---- internals -----------------------------------------------------------

    def _check_handle(self, handle: BackendHandle) -> None:
        if handle.backend != BACKEND_NAME or handle.job_id != container_name(handle.run_id):
            raise UnknownHandle(f"{handle.job_id} was not issued by the {BACKEND_NAME} backend")

    def _inspect(self, ref: str) -> dict[str, Any] | None:
        done = self._run(["docker", "inspect", "--type", "container", ref], timeout=30.0)
        if done.returncode != 0:
            if "no such" in done.stderr.lower():
                return None
            raise _EngineUnavailable(done.stderr)
        try:
            records = json.loads(done.stdout.decode("utf-8", "replace"))
        except ValueError as exc:
            raise _EngineUnavailable(str(exc)) from exc
        return records[0] if records else None

    def _owned(self, handle: BackendHandle) -> dict[str, Any] | None:
        """The run's container, read back with its labels. A container without them is not ours."""
        record = self._inspect(handle.job_id)
        if record is None:
            return None
        if not _is_ours(_labels(record), handle.run_id):
            raise UnknownHandle(
                f"{handle.job_id} does not carry this backend's labels for the run "
                f"{handle.run_id}; it is left alone"
            )
        return record

    def _status(self, record: Mapping[str, Any]) -> ContainerStatus:
        state = record.get("State") or {}
        status = state.get("Status", "")
        cid = record.get("Id", "")
        if status == "created":
            return ContainerStatus(BackendState.QUEUED, container_id=cid)
        if status in ("running", "paused", "restarting"):
            return ContainerStatus(BackendState.RUNNING, container_id=cid)
        if status == "exited":
            code = int(state.get("ExitCode") or 0)
            if code == 0:
                return ContainerStatus(BackendState.FINISHED, 0, container_id=cid)
            if state.get("OOMKilled"):
                reason = "memory_limit_exceeded"
            elif self._ran_past_wall_clock(record):
                reason = "wall_clock_exceeded"
            else:
                reason = f"exit_code_{code}"
            return ContainerStatus(BackendState.FAILED, code, reason, cid)
        return ContainerStatus(BackendState.FAILED, None, f"container_{status or 'unknown'}", cid)

    @staticmethod
    def _wall_clock(record: Mapping[str, Any]) -> int:
        try:
            return int(_labels(record).get(WALL_LABEL, "0"))
        except ValueError:
            return 0

    def _overdue(self, record: Mapping[str, Any]) -> bool:
        wall = self._wall_clock(record)
        started = _when((record.get("State") or {}).get("StartedAt"))
        return bool(wall and started and (self._clock() - started).total_seconds() >= wall)

    def _ran_past_wall_clock(self, record: Mapping[str, Any]) -> bool:
        if _labels(record).get(RUN_LABEL) in self._wall_killed:
            return True
        state = record.get("State") or {}
        started, finished = _when(state.get("StartedAt")), _when(state.get("FinishedAt"))
        wall = self._wall_clock(record)
        return bool(wall and started and finished
                    and (finished - started).total_seconds() >= wall)

    def _ids(self, run_id: str | None) -> list[str] | None:
        argv = ["docker", "ps", "-a", "--filter", f"label={OWNER_LABEL}={OWNER_VALUE}",
                "--filter", f"label={BACKEND_LABEL}={BACKEND_NAME}"]
        if run_id is not None:
            argv += ["--filter", f"label={RUN_LABEL}={run_id}"]
        done = self._run([*argv, "--format", "{{.ID}}"], timeout=30.0)
        if done.returncode != 0:
            return None
        return done.stdout.decode("utf-8", "replace").split()

    def _holding(self) -> list[Resources]:
        """The limits of every labelled container that still holds resources."""
        held: list[Resources] = []
        for ref in self._ids(None) or []:
            try:
                record = self._inspect(ref)
            except _EngineUnavailable:
                continue
            if record is None or not _is_ours(_labels(record)):
                continue
            if (record.get("State") or {}).get("Status") not in _HOLDING:
                continue
            host = record.get("HostConfig") or {}
            try:
                disk = int(_labels(record).get(DISK_LABEL, "0"))
            except ValueError:
                disk = 0
            held.append(Resources(
                cpu_cores=round(int(host.get("NanoCpus") or 0) / 1e9, 6),
                memory_mb=int(host.get("Memory") or 0) // (1024 * 1024),
                disk_mb=disk,
            ))
        return held

    def _create(
        self, run_id: str, spec: ContainerSpec, argv: list[str], handle: BackendHandle
    ) -> BackendHandle:
        volume = volume_name(run_id)
        labels: list[str] = []
        for key, value in owner_labels(run_id).items():
            labels += ["--label", f"{key}={value}"]
        made = self._run(["docker", "volume", "create", *labels, volume], timeout=30.0)
        if made.returncode != 0:
            raise ContainerRefused(self._did_not_start("its output volume could not be made"))
        created = self._run(argv, timeout=60.0)
        cid = created.stdout.decode("utf-8", "replace").strip()
        if created.returncode != 0 or not cid:
            self._remove_volume(run_id)
            raise ContainerRefused(self._did_not_start(created.stderr.strip()[:200]))
        uid, _, gid = spec.user.partition(":")
        steps = (
            (["docker", "cp", "-a", "-", f"{cid}:{OUTPUT_MOUNT}"], _output_dir(int(uid), int(gid))),
            (["docker", "start", cid], None),
        )
        for step, stdin in steps:
            done = self._run(step, stdin=stdin, timeout=60.0)
            if done.returncode != 0:
                record = self._inspect_quietly(cid)
                if record is not None and _is_ours(_labels(record), run_id):
                    self._remove_container(record)
                self._remove_volume(run_id)
                raise ContainerRefused(self._did_not_start(done.stderr.strip()[:200]))
        return handle

    @staticmethod
    def _did_not_start(detail: str) -> Refusal:
        return _refusal("container_did_not_start",
                        f"the container did not start: {detail or 'no reason given'}",
                        "check that the image is on the node and the engine is healthy; "
                        "what was created for the run has been removed")

    def _inspect_quietly(self, ref: str) -> dict[str, Any] | None:
        try:
            return self._inspect(ref)
        except _EngineUnavailable:
            return None

    def _remove_container(self, record: Mapping[str, Any]) -> bool:
        """Remove one container by id. Only ever called with a record whose labels were read."""
        if not _is_ours(_labels(record)):
            return False
        return self._run(["docker", "rm", "--force", record["Id"]], timeout=60.0).returncode == 0

    def _volumes(self) -> list[tuple[str, dict[str, Any]]]:
        done = self._run(["docker", "volume", "ls", "--filter",
                          f"label={OWNER_LABEL}={OWNER_VALUE}", "--format", "{{.Name}}"],
                         timeout=30.0)
        if done.returncode != 0:
            return []
        out = []
        for name in done.stdout.decode("utf-8", "replace").split():
            record = self._volume(name)
            if record is not None and _is_ours(record.get("Labels")):
                out.append((name, record))
        return out

    def _volume(self, name: str) -> dict[str, Any] | None:
        done = self._run(["docker", "volume", "inspect", name], timeout=30.0)
        if done.returncode != 0:
            return None
        try:
            records = json.loads(done.stdout.decode("utf-8", "replace"))
        except ValueError:
            return None
        return records[0] if records else None

    def _remove_volume(self, run_id: str, *, name: str | None = None) -> bool:
        """Remove the run's output volume, after reading its labels back. True when it is gone."""
        name = name or volume_name(run_id)
        record = self._volume(name)
        if record is None:
            return True
        if not _is_ours(record.get("Labels"), run_id):
            return False
        return self._run(["docker", "volume", "rm", name], timeout=60.0).returncode == 0


def _output_dir(uid: int, gid: int) -> bytes:
    """An archive holding one empty directory owned by the run's user."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        entry = tarfile.TarInfo(OUTPUT_LEAF)
        entry.type = tarfile.DIRTYPE
        entry.uid, entry.gid, entry.mode = uid, gid, 0o700
        archive.addfile(entry)
    return buf.getvalue()


__all__ = [
    "BACKEND_LABEL",
    "OUTPUT_DIR",
    "OWNER_LABEL",
    "RUN_LABEL",
    "WORK_DIR",
    "CacheMount",
    "Completed",
    "ContainerBackend",
    "ContainerRefused",
    "ContainerSpec",
    "ContainerStatus",
    "OutputLimits",
    "Runner",
    "SweepReport",
    "Swept",
    "check_spec",
    "container_name",
    "create_argv",
    "docker_runner",
    "engine_info",
    "loosened",
    "owner_labels",
    "read_outputs",
    "volume_name",
]
