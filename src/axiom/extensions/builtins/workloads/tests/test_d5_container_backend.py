# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D5 and safety rules 1 to 3: one hardened container per run, owned by its labels.

Every test drives a fake command runner. Nothing here needs a container engine.
"""

from __future__ import annotations

import dataclasses
import io
import json
import tarfile
from datetime import UTC, datetime

import pytest

from axiom.agents.runs import RunHandle, RunState
from axiom.extensions.builtins.workloads.adapters.container import (
    CacheMount,
    ContainerBackend,
    ContainerRefused,
    ContainerSpec,
    create_argv,
    loosened,
)
from axiom.extensions.builtins.workloads.backend import (
    Backend,
    BackendHandle,
    BackendState,
    UnknownHandle,
)
from axiom.extensions.builtins.workloads.cap import ACCOUNTING, KERNEL, ResourceGroup
from axiom.extensions.builtins.workloads.fit import Egress, Resources

from ._fake_docker import FakeDocker

CAP = Resources(cpu_cores=1, memory_mb=256, disk_mb=64)
RES = Resources(cpu_cores=0.5, memory_mb=128, disk_mb=16, wall_clock_seconds=60)
SPEC = ContainerSpec(image="example/image:1", command=("sh", "-c", "true"), resources=RES)
GROUP = ResourceGroup(ACCOUNTING, CAP)
OWNED = {"axiom.workloads": "1", "axiom.workloads.backend": "container"}


def _backend(docker: FakeDocker, tmp_path, **kw) -> ContainerBackend:
    kw.setdefault("group", GROUP)
    return ContainerBackend(collect_root=str(tmp_path), runner=docker, clock=docker.clock, **kw)


def _run(run_id: str = "run_a") -> RunHandle:
    now = datetime(2030, 1, 1, tzinfo=UTC)
    return RunHandle(id=run_id, capability="build.job", principal="@builder:example-org",
                     state=RunState.SUBMITTED, created_at=now, updated_at=now)


def test_d5_the_container_backend_is_a_backend_with_the_four_calls(tmp_path):
    assert isinstance(_backend(FakeDocker(), tmp_path), Backend)


def test_rule1_the_exact_arguments_every_hardening_flag_is_present():
    argv = create_argv("run_a", SPEC, group=GROUP)
    assert argv == [
        "docker", "create",
        "--name", "axiom-workloads-run_a",
        "--label", "axiom.workloads=1",
        "--label", "axiom.workloads.backend=container",
        "--label", "axiom.workloads.run=run_a",
        "--label", "axiom.workloads.wall_clock_seconds=60",
        "--label", "axiom.workloads.disk_mb=16",
        "--label", "axiom.workloads.outputs=8388608:33554432:256",
        "--pull", "never",
        "--restart", "no",
        "--user", "65534:65534",
        "--cap-drop", "ALL",
        "--security-opt", "no-new-privileges",
        "--read-only",
        "--tmpfs", "/work:rw,noexec,nosuid,nodev,size=16m,uid=65534,gid=65534,mode=0700",
        "--tmpfs", "/dev/mqueue:ro,noexec,nosuid,nodev,size=4k",
        "--mount", "type=volume,src=axiom-workloads-run_a-out,dst=/out",
        "--workdir", "/work",
        "--network", "none",
        "--ipc", "none",
        "--pids-limit", "128",
        "--cpus", "0.5",
        "--cpu-shares", "2",
        "--memory", "128m",
        "--memory-swap", "128m",
        "--oom-score-adj", "500",
        "--log-opt", "max-size=1m",
        "--log-opt", "max-file=2",
        "--env", "HOME=/work",
        "--env", "AXIOM_WORK_DIR=/work",
        "--env", "AXIOM_OUTPUT_DIR=/out/files",
        "example/image:1", "sh", "-c", "true",
    ]
    assert loosened(argv) == []


def test_rule1_no_socket_no_privilege_no_host_network_and_no_host_path_in_the_arguments():
    joined = " ".join(create_argv("run_a", SPEC, group=GROUP))
    for forbidden in ("docker.sock", "--privileged", "--cap-add", "--device", "host", "type=bind",
                      "--volume", " -v ", "--pid "):
        assert forbidden not in joined


@pytest.mark.parametrize(
    "extra,found",
    [
        (["--privileged"], "--privileged"),
        (["--cap-add", "SYS_ADMIN"], "--cap-add"),
        (["--network", "host"], "--network host"),
        (["--volume", "/var/run/docker.sock:/var/run/docker.sock"], "--volume"),
        (["--mount", "type=bind,src=/srv,dst=/srv"], "--mount type=bind,src=/srv,dst=/srv"),
        (["--user", "0:0"], "--user 0:0"),
        (["--pid", "host"], "--pid"),
        (["--security-opt", "seccomp=unconfined"], "--security-opt seccomp=unconfined"),
    ],
)
def test_rule1_negative_control_a_loosened_argument_list_is_seen(extra, found):
    argv = create_argv("run_a", SPEC, group=GROUP)
    at = argv.index("example/image:1")
    assert found in loosened(argv[:at] + extra + argv[at:])


@pytest.mark.parametrize("missing", ["--read-only", "--cap-drop", "--pids-limit", "--memory", "--cpus"])
def test_rule1_negative_control_a_dropped_hardening_flag_is_seen(missing):
    argv = create_argv("run_a", SPEC, group=GROUP)
    at = argv.index(missing)
    cut = argv[:at] + argv[at + (1 if missing == "--read-only" else 2):]
    assert any(missing in problem for problem in loosened(cut))


def test_rule1_the_command_is_not_mistaken_for_options():
    spec = dataclasses.replace(SPEC, command=("tool", "--privileged", "-v"))
    assert loosened(create_argv("run_a", spec, group=GROUP)) == []


def test_d6_a_kernel_group_puts_every_run_under_the_one_parent():
    group = ResourceGroup(KERNEL, CAP, cgroup_parent="axiom-workloads.slice")
    argv = create_argv("run_a", SPEC, group=group)
    assert argv[argv.index("--cgroup-parent") + 1] == "axiom-workloads.slice"


def test_egress_is_off_by_default_and_on_only_for_declared_egress_on_the_named_network():
    declared = dataclasses.replace(SPEC, egress=(Egress("packages.example", "dependencies"),))
    argv = create_argv("run_a", declared, group=GROUP, egress_network="egress-only")
    assert argv[argv.index("--network") + 1] == "egress-only"
    # Not declared: the network stays off even when the backend has an egress network.
    argv = create_argv("run_a", SPEC, group=GROUP, egress_network="egress-only")
    assert argv[argv.index("--network") + 1] == "none"


@pytest.mark.parametrize("network", ["", "host", "bridge", "container:other", "none"])
def test_egress_declared_without_a_named_egress_network_is_refused(network, tmp_path):
    declared = dataclasses.replace(SPEC, egress=(Egress("packages.example", "dependencies"),))
    with pytest.raises(ContainerRefused) as raised:
        _backend(FakeDocker(), tmp_path, egress_network=network).start("run_a", declared)
    assert raised.value.refusals[0].code == "egress_network_not_declared"


def test_decision_3_the_cache_is_one_read_only_mount():
    spec = dataclasses.replace(SPEC, cache=CacheMount(host_path="/srv/cache", container_path="/cache"))
    argv = create_argv("run_a", spec, group=GROUP)
    assert argv[argv.index("--workdir") - 2 : argv.index("--workdir")] == [
        "--mount", "type=bind,src=/srv/cache,dst=/cache,readonly",
    ]
    assert loosened(argv) == []


@pytest.mark.parametrize(
    "change,code",
    [
        ({"cache": CacheMount("/srv/cache", read_only=False)}, "cache_must_be_read_only"),
        ({"cache": CacheMount("/var/run/docker.sock")}, "cache_path_not_allowed"),
        ({"cache": CacheMount("/")}, "cache_path_not_allowed"),
        ({"cache": CacheMount("relative/cache")}, "cache_path_not_allowed"),
        ({"cache": CacheMount("/srv/cache", container_path="/work")}, "cache_path_not_allowed"),
        ({"user": "0:0"}, "runs_as_root"),
        ({"user": "root"}, "runs_as_root"),
        ({"image": ""}, "image_not_declared"),
        ({"image": "--privileged"}, "image_not_declared"),
        ({"pids_limit": 0}, "pids_limit_missing"),
        ({"resources": dataclasses.replace(RES, memory_mb=0)}, "limit_missing.memory_mb"),
        ({"resources": dataclasses.replace(RES, cpu_cores=0)}, "limit_missing.cpu_cores"),
        ({"resources": dataclasses.replace(RES, disk_mb=0)}, "limit_missing.disk_mb"),
        ({"resources": dataclasses.replace(RES, wall_clock_seconds=0)}, "limit_missing.wall_clock_seconds"),
        ({"resources": dataclasses.replace(RES, gpu_count=1)}, "gpu_not_available"),
        ({"env": {"FORGE_TOKEN": "x"}}, "credential_in_environment"),
        ({"env": {"bad name": "x"}}, "environment_name_invalid"),
    ],
)
def test_rules_1_and_3_a_spec_that_would_loosen_the_container_is_refused_before_anything_runs(
    change, code, tmp_path
):
    docker = FakeDocker()
    with pytest.raises(ContainerRefused) as raised:
        _backend(docker, tmp_path).start("run_a", dataclasses.replace(SPEC, **change))
    assert code in [r.code for r in raised.value.refusals]
    assert docker.calls == []


@pytest.mark.parametrize("run_id", ["", "a b", "../x", "run;rm", "-run"])
def test_a_run_id_that_is_not_a_plain_name_is_refused(run_id, tmp_path):
    with pytest.raises(ContainerRefused):
        _backend(FakeDocker(), tmp_path).start(run_id, SPEC)


def test_d5_submit_starts_one_container_and_everything_it_creates_carries_the_labels(tmp_path):
    docker = FakeDocker()
    backend = _backend(docker, tmp_path, spec_for=lambda run: SPEC)
    handle = backend.submit(_run())
    assert handle == BackendHandle(backend="container", job_id="axiom-workloads-run_a", run_id="run_a")
    labels = {**OWNED, "axiom.workloads.run": "run_a"}
    assert labels.items() <= docker.containers["axiom-workloads-run_a"]["Config"]["Labels"].items()
    assert docker.volumes["axiom-workloads-run_a-out"]["Labels"] == labels
    assert [c[1] for c in docker.calls if c[1] in ("create", "start")] == ["create", "start"]
    # The output directory is handed to the run's own user, as an archive on standard input.
    members = tarfile.open(fileobj=io.BytesIO(docker.stdin[0])).getmembers()
    assert [(m.name, m.isdir(), m.uid, m.mode) for m in members] == [("files", True, 65534, 0o700)]
    assert backend.poll(handle) is BackendState.RUNNING


def test_d5_submit_never_starts_a_run_twice_even_from_a_new_process(tmp_path):
    docker = FakeDocker()
    first = _backend(docker, tmp_path, spec_for=lambda run: SPEC).submit(_run())
    again = _backend(docker, tmp_path, spec_for=lambda run: SPEC).submit(_run())
    assert again == first and len(docker.issued("create")) == 1


def test_d5_submit_without_a_declared_spec_is_refused(tmp_path):
    with pytest.raises(ContainerRefused) as raised:
        _backend(FakeDocker(), tmp_path).submit(_run())
    assert raised.value.refusals[0].code == "spec_not_declared"


def test_d5_a_failed_start_removes_what_it_created_and_nothing_else(tmp_path):
    from axiom.extensions.builtins.workloads.adapters.container import Completed

    docker = FakeDocker()
    docker.add("someone-elses", labels={"app": "other"})
    docker.fail["start"] = Completed(1, b"", "cannot start")
    with pytest.raises(ContainerRefused) as raised:
        _backend(docker, tmp_path).start("run_a", SPEC)
    assert raised.value.refusals[0].code == "container_did_not_start"
    assert list(docker.containers) == ["someone-elses"] and docker.volumes == {}


@pytest.mark.parametrize(
    "status,exit_code,oom,ran_for,state,reason",
    [
        ("created", 0, False, 0, BackendState.QUEUED, ""),
        ("running", 0, False, 0, BackendState.RUNNING, ""),
        ("paused", 0, False, 0, BackendState.RUNNING, ""),
        ("exited", 0, False, 1, BackendState.FINISHED, ""),
        ("exited", 0, True, 1, BackendState.FINISHED, ""),  # a child was killed; the run ended well
        ("exited", 3, False, 1, BackendState.FAILED, "exit_code_3"),
        ("exited", 137, True, 1, BackendState.FAILED, "memory_limit_exceeded"),
        ("exited", 137, False, 61, BackendState.FAILED, "wall_clock_exceeded"),
        ("dead", 0, False, 0, BackendState.FAILED, "container_dead"),
    ],
)
def test_d5_poll_maps_the_containers_state(status, exit_code, oom, ran_for, state, reason, tmp_path):
    docker = FakeDocker()
    docker.add("axiom-workloads-run_a", status=status, exit_code=exit_code, oom=oom, ran_for=ran_for,
               labels={**OWNED, "axiom.workloads.run": "run_a",
                       "axiom.workloads.wall_clock_seconds": "60"})
    backend = _backend(docker, tmp_path)
    handle = BackendHandle("container", "axiom-workloads-run_a", "run_a")
    got = backend.describe(handle)
    assert (got.state, got.reason) == (state, reason)
    assert backend.poll(handle) is state
    if status == "exited":
        assert got.exit_code == exit_code


def test_d5_poll_reattaches_from_a_recorded_handle_after_the_submitting_process_has_gone(tmp_path):
    docker = FakeDocker()
    handle = _backend(docker, tmp_path).start("run_a", SPEC)
    recorded = json.dumps(dataclasses.asdict(handle))
    del handle
    fresh = _backend(docker, tmp_path)  # a new process: no memory of the submit
    again = BackendHandle(**json.loads(recorded))
    assert fresh.poll(again) is BackendState.RUNNING
    docker.finish("axiom-workloads-run_a")
    assert fresh.poll(again) is BackendState.FINISHED


def test_d5_a_job_the_engine_cannot_show_is_lost_not_failed(tmp_path):
    docker = FakeDocker()
    backend = _backend(docker, tmp_path)
    handle = backend.start("run_a", SPEC)
    docker.down = True
    assert backend.poll(handle) is BackendState.LOST
    docker.down = False
    assert backend.poll(handle) is BackendState.RUNNING
    assert backend.poll(BackendHandle("container", "axiom-workloads-run_gone", "run_gone")) is BackendState.LOST


def test_d5_a_handle_from_another_backend_or_with_a_forged_name_is_unknown(tmp_path):
    backend = _backend(FakeDocker(), tmp_path)
    for handle in (BackendHandle("fake", "axiom-workloads-run_a", "run_a"),
                   BackendHandle("container", "some-other-name", "run_a")):
        with pytest.raises(UnknownHandle):
            backend.poll(handle)


def test_hard_rule_a_foreign_container_with_a_similar_name_is_left_alone(tmp_path):
    docker = FakeDocker()
    # Same name the backend would use, but it does not carry the labels: it is not ours.
    docker.add("axiom-workloads-run_a", labels={"app": "someone-elses"}, age=10**6)
    # Carries the owner label but another run's id.
    docker.add("axiom-workloads-run_b", labels={**OWNED, "axiom.workloads.run": "run_other"})
    backend = _backend(docker, tmp_path)
    for run_id in ("run_a", "run_b"):
        handle = BackendHandle("container", f"axiom-workloads-{run_id}", run_id)
        for call in (backend.poll, backend.cancel, backend.collect):
            with pytest.raises(UnknownHandle, match="left alone"):
                call(handle)
    backend.sweep(known_runs=(), max_age_seconds=1)
    assert "axiom-workloads-run_a" in docker.containers
    assert not docker.issued("kill") and not docker.issued("stop")
    assert [c[-1] for c in docker.issued("rm")] == ["id0002"]  # only the labelled one was swept


def test_d5_cancel_stops_and_removes_that_runs_container_and_volume_only(tmp_path):
    docker = FakeDocker()
    backend = _backend(docker, tmp_path)
    keep = backend.start("run_keep", dataclasses.replace(SPEC, resources=dataclasses.replace(RES, cpu_cores=0.25)))
    handle = backend.start("run_a", SPEC)
    backend.cancel(handle)
    assert list(docker.containers) == ["axiom-workloads-run_keep"]
    assert list(docker.volumes) == ["axiom-workloads-run_keep-out"]
    assert backend.poll(handle) is BackendState.CANCELLED
    assert backend.poll(keep) is BackendState.RUNNING
    backend.cancel(handle)  # again: nothing to do, and no error


def test_d5_cancel_has_no_effect_on_a_finished_run(tmp_path):
    docker = FakeDocker()
    backend = _backend(docker, tmp_path)
    handle = backend.start("run_a", SPEC)
    docker.finish("axiom-workloads-run_a")
    backend.cancel(handle)
    assert "axiom-workloads-run_a" in docker.containers
    assert backend.poll(handle) is BackendState.FINISHED


def test_lifetime_a_run_past_its_wall_clock_is_killed_and_reported_failed_with_that_reason(tmp_path):
    docker = FakeDocker()
    backend = _backend(docker, tmp_path)
    handle = backend.start("run_a", SPEC)
    docker.tick(59)
    assert backend.poll(handle) is BackendState.RUNNING and not docker.issued("kill")
    docker.tick(2)
    got = backend.describe(handle)
    assert (got.state, got.reason) == (BackendState.FAILED, "wall_clock_exceeded")
    assert [c[-1] for c in docker.issued("kill")] == ["id0001"]
    # A new process reads the same reason from the container itself.
    assert _backend(docker, tmp_path).describe(handle).reason == "wall_clock_exceeded"


def test_d6_accounting_cap_a_run_that_would_take_the_sum_over_the_cap_is_not_started(tmp_path):
    docker = FakeDocker()
    backend = _backend(docker, tmp_path)
    backend.start("run_a", SPEC)
    backend.start("run_b", SPEC)
    with pytest.raises(ContainerRefused) as raised:
        backend.start("run_c", SPEC)
    assert {r.code for r in raised.value.refusals} == {"cap_full.cpu_cores", "cap_full.memory_mb"}
    assert len(docker.issued("create")) == 2 and "axiom-workloads-run_c-out" not in docker.volumes
    usage = backend.usage()
    assert usage.used == Resources(cpu_cores=1, memory_mb=256, disk_mb=32)
    assert usage.free == Resources(cpu_cores=0, memory_mb=0, disk_mb=32)
    # A finished run holds nothing; a foreign container is never counted.
    docker.finish("axiom-workloads-run_a")
    docker.add("big-neighbour", labels={"app": "other"}, cpus=8, memory_mb=4096)
    backend.start("run_c", SPEC)


def test_d6_the_cap_counts_runs_started_by_another_process(tmp_path):
    docker = FakeDocker()
    _backend(docker, tmp_path).start("run_a", SPEC)
    _backend(docker, tmp_path).start("run_b", SPEC)
    with pytest.raises(ContainerRefused):
        _backend(docker, tmp_path).start("run_c", SPEC)


def test_lifetime_sweep_removes_old_or_unknown_labelled_containers_and_reports_them(tmp_path):
    docker = FakeDocker()
    labels = lambda run: {**OWNED, "axiom.workloads.run": run,  # noqa: E731
                          "axiom.workloads.wall_clock_seconds": "60"}
    docker.add("axiom-workloads-old", labels=labels("old"), status="exited", age=7200, ran_for=1)
    docker.add("axiom-workloads-unknown", labels=labels("unknown"), age=5)
    docker.add("axiom-workloads-known", labels=labels("known"), age=5)
    docker.add("axiom-workloads-overdue", labels=labels("overdue"), age=120)
    docker.add("neighbour", labels={"app": "other"}, age=10**6)
    docker.volumes["axiom-workloads-unknown-out"] = {
        "Name": "axiom-workloads-unknown-out", "Labels": labels("unknown"), "CreatedAt": "2029-12-31T23:59:55Z"}
    docker.volumes["axiom-workloads-known-out"] = {
        "Name": "axiom-workloads-known-out", "Labels": labels("known"), "CreatedAt": "2029-12-31T23:59:55Z"}
    docker.volumes["neighbours-data"] = {"Name": "neighbours-data", "Labels": None,
                                         "CreatedAt": "2020-01-01T00:00:00Z"}
    report = _backend(docker, tmp_path).sweep(known_runs={"known", "old", "overdue"}, max_age_seconds=3600)
    assert sorted((s.kind, s.run_id, s.reason) for s in report.removed) == [
        ("container", "old", "older than 3600 seconds"),
        ("container", "unknown", "its run is no longer known"),
        ("volume", "unknown", "its run is no longer known"),
    ]
    assert [(s.run_id, s.reason) for s in report.killed] == [("overdue", "wall_clock_exceeded")]
    assert sorted(docker.containers) == ["axiom-workloads-known", "axiom-workloads-overdue", "neighbour"]
    assert sorted(docker.volumes) == ["axiom-workloads-known-out", "neighbours-data"]


def test_lifetime_sweep_does_nothing_when_the_engine_cannot_be_reached(tmp_path):
    docker = FakeDocker()
    docker.down = True
    report = _backend(docker, tmp_path).sweep(known_runs=())
    assert report.removed == () and report.error
