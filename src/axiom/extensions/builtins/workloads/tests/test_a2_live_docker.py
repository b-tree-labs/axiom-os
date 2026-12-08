# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Slice A2 against a real container engine on a development machine. Opt-in.

Deselected by default (it is marked ``integration``). Run it with::

    pytest -o addopts="" -m workloads_docker <this file>

Bounds: at most two containers at once, each at most half a core and 128 MB,
every command with a deadline, no image pulled, nothing sent anywhere. Every
object a test creates carries a run id with this session's prefix, and the
teardown removes exactly those, after reading their labels back. Nothing else
on the machine is stopped, removed or pruned.
"""

from __future__ import annotations

import dataclasses
import json
import os
import subprocess
import time
import uuid

import pytest

from axiom.extensions.builtins.workloads.adapters.container import (
    CacheMount,
    ContainerBackend,
    ContainerRefused,
    ContainerSpec,
    OutputLimits,
    docker_runner,
)
from axiom.extensions.builtins.workloads.backend import BackendState, NotFinished
from axiom.extensions.builtins.workloads.cap import ACCOUNTING, ResourceGroup
from axiom.extensions.builtins.workloads.fit import Egress, Resources
from axiom.extensions.builtins.workloads.probe import (
    PROBE_SCRIPT,
    enable_capacity,
    evaluate,
    parse_observations,
    probe_spec,
    run_probe,
)

pytestmark = [pytest.mark.integration, pytest.mark.workloads_docker, pytest.mark.timeout(180)]

PREFIX = "a2live" + uuid.uuid4().hex[:8]
CAP = Resources(cpu_cores=1, memory_mb=256, disk_mb=64)
SMALL = Resources(cpu_cores=0.5, memory_mb=128, disk_mb=8, wall_clock_seconds=60)


def _docker(*args: str, timeout: float = 60.0) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=False)


def _image() -> str | None:
    try:
        if _docker("info", "--format", "{{.ServerVersion}}", timeout=20).returncode != 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        return None
    for image in ("alpine:latest", "alpine:3.19", "python:3.12-alpine", "busybox:latest"):
        if _docker("image", "inspect", image, timeout=20).returncode == 0:
            return image
    return None



def _mine(kind: str) -> list[str]:
    """Names of this session's objects: labelled by a test here, with this session's prefix."""
    fmt = "{{.Names}}" if kind == "container" else "{{.Name}}"
    listing = {
        "container": ("ps", "-a", "--filter", "label=a2live.session=" + PREFIX, "--format", fmt),
        "volume": ("volume", "ls", "--filter", "label=axiom.workloads=1", "--format", fmt),
        "network": ("network", "ls", "--filter", "label=a2live.session=" + PREFIX, "--format", fmt),
    }[kind]
    names = _docker(*listing).stdout.split()
    if kind == "container":
        owned = _docker("ps", "-a", "--filter", "label=axiom.workloads=1", "--format", fmt).stdout.split()
        names += owned
    out = []
    for name in dict.fromkeys(names):
        record = json.loads(_docker(kind, "inspect", name).stdout or "[]")
        if not record:
            continue
        labels = (record[0].get("Config") or record[0]).get("Labels") or {}
        if labels.get("a2live.session") == PREFIX or labels.get("axiom.workloads.run", "").startswith(PREFIX):
            out.append(name)
    return out


@pytest.fixture(scope="module")
def image():
    """Asked once, and only when a test here is selected: collection never calls the engine."""
    return _image()


@pytest.fixture
def engine(image):
    if image is None:
        pytest.skip("no container engine is answering, or no small image is present; nothing is started")
    yield image
    for name in _mine("container"):
        _docker("rm", "--force", name)
    for name in _mine("volume"):
        _docker("volume", "rm", name)
    for name in _mine("network"):
        _docker("network", "rm", name)
    assert _mine("container") == [] and _mine("volume") == [] and _mine("network") == []


@pytest.fixture
def backend(engine, tmp_path):
    return ContainerBackend(group=ResourceGroup(ACCOUNTING, CAP), collect_root=str(tmp_path / "collected"))


def _wait(backend, handle, seconds: float = 60.0) -> BackendState:
    deadline = time.monotonic() + seconds
    state = backend.poll(handle)
    while not state.terminal and time.monotonic() < deadline:
        time.sleep(0.3)
        state = backend.poll(handle)
    return state


def _spec(engine, *command: str, **changes) -> ContainerSpec:
    return dataclasses.replace(
        ContainerSpec(image=engine, command=command, resources=SMALL, pids_limit=32), **changes)


def _failed(report) -> set[str]:
    return {c.name for c in report.checks if not c.passed}


def test_live_rule4_the_probe_passes_in_the_hardened_container_and_leaves_nothing(backend, engine, tmp_path, capsys):
    stand_in = tmp_path / "stand-in-for-a-protected-directory"
    stand_in.mkdir()
    (stand_in / "value").write_text("x")
    paths = (str(stand_in), str(stand_in / "value"), "/var/run/docker.sock")
    report = run_probe(backend, image=engine, host_paths=paths)
    with capsys.disabled():
        print("\nPROBE", json.dumps(report.to_dict(), indent=1))
    assert _failed(report) == set(), report
    assert report.passed and enable_capacity(report) is None
    assert _mine("container") == [] and _mine("volume") == []


def test_live_rule4_negative_control_a_mounted_path_fails_the_path_check(backend, engine, tmp_path):
    stand_in = tmp_path / "stand-in"
    stand_in.mkdir()
    spec = dataclasses.replace(
        probe_spec(engine, host_paths=(str(stand_in),)),
        cache=CacheMount(host_path=str(stand_in), container_path=str(stand_in)))
    report = run_probe(backend, image=engine, host_paths=(str(stand_in),), spec=spec)
    assert _failed(report) == {"host_paths_unreadable"}, report
    assert enable_capacity(report).code == "conformance_probe_failed"


def test_live_rule4_negative_control_a_network_fails_the_address_check(engine, tmp_path):
    network = PREFIX + "-net"
    made = _docker("network", "create", "--label", "a2live.session=" + PREFIX, network)
    assert made.returncode == 0, made.stderr
    backend = ContainerBackend(group=ResourceGroup(ACCOUNTING, CAP), collect_root=str(tmp_path / "c"),
                               egress_network=network)
    spec = dataclasses.replace(probe_spec(engine, host_paths=("/nonexistent-stand-in",)),
                               egress=(Egress("192.0.2.1", "negative control"),))
    report = run_probe(backend, image=engine, host_paths=("/nonexistent-stand-in",), spec=spec)
    assert _failed(report) == {"undeclared_address_unreachable"}, report


def test_live_rule4_negative_control_a_default_container_fails_the_checks(engine):
    """The same script in a container without the hardening: the probe can see, and says so."""
    env = probe_spec(engine, host_paths=("/etc/hostname",)).env  # a file every container has
    args = ["run", "--rm", "--name", PREFIX + "-loose", "--label", "a2live.session=" + PREFIX,
            "--pull", "never", "--cpus", "0.5", "--memory", "128m", "--memory-swap", "128m"]
    for key, value in env.items():
        args += ["--env", f"{key}={value}"]
    done = _docker(*args, engine, "sh", "-c", PROBE_SCRIPT, timeout=90)
    report = evaluate(parse_observations(done.stdout), host_paths=1, over_cap_refused=True)
    assert _failed(report) == {
        "host_paths_unreadable", "undeclared_address_unreachable", "memory_limit_kills",
        "pids_limit_holds", "no_write_outside_work", "not_root", "no_capabilities",
    }, (report, done.stderr[-400:])


def test_live_rule9_a_run_writes_a_declared_output_and_is_collected_and_wiped(backend, engine):
    script = ('echo result > "$AXIOM_OUTPUT_DIR/result.txt"; chmod 755 "$AXIOM_OUTPUT_DIR/result.txt"; '
              'ln -s /etc/passwd "$AXIOM_OUTPUT_DIR/link"; echo left > "$AXIOM_WORK_DIR/left-behind"; '
              'head -c 4096 /dev/zero > "$AXIOM_OUTPUT_DIR/big.bin"')
    handle = backend.start(PREFIX + "_out", _spec(
        engine, "sh", "-c", script, outputs=OutputLimits(max_file_bytes=1024, max_total_bytes=4096, max_files=8)))
    with pytest.raises(NotFinished):
        if not backend.poll(handle).terminal:
            backend.collect(handle)
        else:
            raise NotFinished("already finished")
    assert _wait(backend, handle) is BackendState.FINISHED
    out = backend.collect(handle)
    assert sorted(out["files"]) == ["result.txt"]
    path = out["files"]["result.txt"]["path"]
    assert open(path).read() == "result\n" and not os.access(path, os.X_OK)
    assert {r["name"]: r["reason"] for r in out["refused"]} == {
        "link": "not a regular file", "big.bin": "larger than 1024 bytes"}
    assert out["wiped"] is True
    assert _mine("container") == [] and _mine("volume") == []


def test_live_rule9_an_output_directory_replaced_by_a_link_collects_nothing(backend, engine):
    script = 'rmdir "$AXIOM_OUTPUT_DIR" 2>/dev/null; ln -s /etc "$AXIOM_OUTPUT_DIR" 2>/dev/null; true'
    handle = backend.start(PREFIX + "_link", _spec(engine, "sh", "-c", script))
    assert _wait(backend, handle) is BackendState.FINISHED
    out = backend.collect(handle)
    assert out["files"] == {} and out["wiped"] is True


def test_live_rule1_a_run_over_its_memory_limit_is_killed_and_reported(backend, engine):
    handle = backend.start(PREFIX + "_mem", _spec(
        engine, "dd", "if=/dev/zero", "of=/dev/null", "bs=400M", "count=1"))
    assert _wait(backend, handle) is BackendState.FAILED
    status = backend.describe(handle)
    assert (status.exit_code, status.reason) == (137, "memory_limit_exceeded")
    backend.cancel(handle)
    assert _mine("container") == [] and _mine("volume") == []


def test_live_d5_cancel_removes_the_run_and_d6_the_cap_refuses_a_third(backend, engine, tmp_path):
    one = backend.start(PREFIX + "_one", _spec(engine, "sleep", "60"))
    two = backend.start(PREFIX + "_two", _spec(engine, "sleep", "60"))
    assert backend.poll(one) is BackendState.RUNNING
    with pytest.raises(ContainerRefused) as raised:
        backend.start(PREFIX + "_three", _spec(engine, "sleep", "60"))
    assert {r.code for r in raised.value.refusals} == {"cap_full.cpu_cores", "cap_full.memory_mb"}
    assert backend.start(PREFIX + "_one", _spec(engine, "sleep", "60")) == one  # never started twice
    # A second process re-attaches from the handle alone.
    other = ContainerBackend(group=ResourceGroup(ACCOUNTING, CAP), collect_root=str(tmp_path / "o"))
    assert other.poll(two) is BackendState.RUNNING
    backend.cancel(one)
    other.cancel(two)
    assert backend.poll(one) is BackendState.CANCELLED
    assert _mine("container") == [] and _mine("volume") == []


def test_live_lifetime_a_run_past_its_wall_clock_is_killed(backend, engine):
    handle = backend.start(PREFIX + "_wall", _spec(
        engine, "sleep", "60", resources=dataclasses.replace(SMALL, wall_clock_seconds=2)))
    assert _wait(backend, handle, 30) is BackendState.FAILED
    assert backend.describe(handle).reason == "wall_clock_exceeded"
    backend.cancel(handle)


def test_live_hard_rule_sweep_removes_only_labelled_containers(backend, engine):
    handle = backend.start(PREFIX + "_swept", _spec(engine, "sleep", "60"))
    foreign = "axiom-workloads-" + PREFIX + "_foreign"  # a similar name, without the backend's labels
    made = _docker("run", "-d", "--name", foreign, "--label", "a2live.session=" + PREFIX, "--pull", "never",
                   "--network", "none", "--cpus", "0.5", "--memory", "64m", engine, "sleep", "60")
    assert made.returncode == 0, made.stderr
    # Every other labelled run on this machine is declared known, so the sweep can only take ours.
    listed = docker_runner(["docker", "ps", "-a", "--filter", "label=axiom.workloads=1",
                            "--format", '{{.Label "axiom.workloads.run"}}']).stdout.decode().split()
    known = {run for run in listed if run != PREFIX + "_swept"}
    report = backend.sweep(known_runs=known)
    assert sorted((s.kind, s.run_id) for s in report.removed) == [
        ("container", PREFIX + "_swept"), ("volume", PREFIX + "_swept")]
    assert backend.poll(handle) is BackendState.LOST
    assert _docker("inspect", "--format", "{{.State.Status}}", foreign).stdout.strip() == "running"
