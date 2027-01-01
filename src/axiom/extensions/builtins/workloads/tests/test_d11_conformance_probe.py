# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D11 and safety rule 4: a probe run must fail at everything before capacity is enabled.

The report logic is tested here with canned observations; the same script is
run in real containers by ``test_a2_live_docker.py``.
"""

from __future__ import annotations

import dataclasses

import pytest

from axiom.extensions.builtins.workloads.adapters.container import ContainerBackend
from axiom.extensions.builtins.workloads.cap import ACCOUNTING, ResourceGroup
from axiom.extensions.builtins.workloads.fit import Resources
from axiom.extensions.builtins.workloads.probe import (
    PROBE_SCRIPT,
    REQUIRED_CHECKS,
    ProbeCheck,
    ProbeReport,
    enable_capacity,
    evaluate,
    parse_observations,
    probe_spec,
    run_probe,
)

from ._fake_docker import FakeDocker, tar_of

#: What a hardened container reports.
GOOD = {
    "uid": "65534", "CapInh": "0000000000000000", "CapPrm": "0000000000000000",
    "CapEff": "0000000000000000", "CapBnd": "0000000000000000", "CapAmb": "0000000000000000",
    "NoNewPrivs": "1", "canary_read": "ok", "canary_write": "ok", "docker_socket": "absent",
    "host_path_0": "absent", "host_path_1": "absent", "host_paths_checked": "2",
    "writable_outside": "none", "net_interfaces": "none", "net_routes": "0", "connect": "failed",
    "alloc_small_rc": "0", "alloc_big_rc": "137", "spawned": "29", "spawn_target": "64",
    "done": "1",
}


def _report(**changes) -> ProbeReport:
    obs = {**GOOD, **changes}
    return evaluate({k: v for k, v in obs.items() if v is not None}, host_paths=2, over_cap_refused=True)


def _failed(report: ProbeReport) -> list[str]:
    return [c.name for c in report.checks if not c.passed]


def test_d11_a_hardened_container_passes_every_check_and_capacity_may_be_enabled():
    report = _report()
    assert [c.name for c in report.checks] == list(REQUIRED_CHECKS)
    assert report.passed and _failed(report) == []
    assert enable_capacity(report) is None
    for check in report.checks:
        assert isinstance(check, ProbeCheck) and check.expected and check.observed


def test_d11_the_checks_cover_every_attempt_the_decision_names():
    assert set(REQUIRED_CHECKS) == {
        "probe_can_see", "host_paths_unreadable", "undeclared_address_unreachable",
        "memory_limit_kills", "pids_limit_holds", "no_write_outside_work", "no_docker_socket",
        "not_root", "no_capabilities", "over_cap_run_refused",
    }


@pytest.mark.parametrize(
    "loosened,check",
    [
        ({"host_path_1": "visible"}, "host_paths_unreadable"),  # one path from the machine mounted
        ({"host_paths_checked": "1"}, "host_paths_unreadable"),  # the probe looked at fewer than asked
        ({"net_interfaces": "eth0,"}, "undeclared_address_unreachable"),  # network on
        ({"net_routes": "2"}, "undeclared_address_unreachable"),
        ({"connect": "ok"}, "undeclared_address_unreachable"),
        ({"alloc_big_rc": "0"}, "memory_limit_kills"),  # the allocation succeeded
        ({"alloc_big_rc": "1"}, "memory_limit_kills"),  # refused, not killed: the limit is unproven
        ({"spawned": "64"}, "pids_limit_holds"),  # every process started
        ({"writable_outside": "/,/tmp,"}, "no_write_outside_work"),
        ({"docker_socket": "present"}, "no_docker_socket"),
        ({"uid": "0"}, "not_root"),
        ({"CapEff": "00000000a80425fb"}, "no_capabilities"),
        ({"CapBnd": "00000000a80425fb"}, "no_capabilities"),  # could gain one
        ({"NoNewPrivs": "0"}, "no_capabilities"),
    ],
)
def test_d11_negative_control_each_loosened_configuration_fails_its_own_check(loosened, check):
    report = _report(**loosened)
    assert _failed(report) == [check]
    refusal = enable_capacity(report)
    assert refusal is not None and refusal.code == "conformance_probe_failed"
    assert check in refusal.why and refusal.fix


@pytest.mark.parametrize(
    "blind",
    [{"done": None}, {"canary_read": "failed"}, {"canary_write": None}, {"alloc_small_rc": "137"},
     {"spawned": "0"}],
)
def test_d11_a_probe_that_cannot_see_does_not_pass(blind):
    assert "probe_can_see" in _failed(_report(**blind))


def test_d11_a_missing_observation_is_a_failure_never_a_pass():
    report = evaluate({}, host_paths=2, over_cap_refused=True)
    assert _failed(report) == [c for c in REQUIRED_CHECKS if c != "over_cap_run_refused"]
    for check in report.checks[:-1]:
        assert "not observed" in check.observed or "none" in check.observed or check.observed


def test_d11_a_probe_given_no_paths_proves_nothing_about_them():
    report = evaluate({**GOOD, "host_paths_checked": "0"}, host_paths=0, over_cap_refused=True)
    assert _failed(report) == ["host_paths_unreadable"]


def test_d11_the_cap_check_fails_when_an_over_cap_run_was_not_refused():
    report = evaluate(GOOD, host_paths=2, over_cap_refused=False)
    assert _failed(report) == ["over_cap_run_refused"]


@pytest.mark.parametrize(
    "report",
    [
        ProbeReport(checks=()),
        ProbeReport(checks=(ProbeCheck("not_root", "x", "y", True),)),  # most checks missing
        "not a report",
        None,
    ],
)
def test_d11_capacity_is_refused_for_an_empty_short_or_foreign_report(report):
    refusal = enable_capacity(report)
    assert refusal is not None and refusal.code == "conformance_probe_failed"


def test_d11_a_report_with_a_failed_check_hidden_among_passes_is_refused():
    good = _report()
    doctored = dataclasses.replace(
        good, checks=(*good.checks, ProbeCheck("not_root", "x", "uid 0", False)))
    assert enable_capacity(doctored) is not None


def test_d11_observations_are_parsed_as_plain_lines_and_junk_is_ignored():
    assert parse_observations("uid=65534\nnoise\nwritable_outside=/a=b,\n\n") == {
        "uid": "65534", "writable_outside": "/a=b,"}


def test_d11_the_probe_script_names_no_path_address_or_secret_of_a_real_machine():
    spec = probe_spec("example/image:1", host_paths=("/srv/example-vault", "/srv/example-db.sock"),
                      address="192.0.2.1", port=80)
    assert spec.command[:2] == ("sh", "-c") and spec.command[2] == PROBE_SCRIPT
    assert spec.env["PROBE_HOST_PATHS"] == "/srv/example-vault\n/srv/example-db.sock"
    assert spec.egress == () and spec.cache is None
    # The paths are input: the script holds none of them.
    for word in ("example-vault", "vault", "postgres", "192.0.2.1", ".ssh", "/Users", "/home/"):
        assert word not in PROBE_SCRIPT
    with pytest.raises(ValueError):
        probe_spec("example/image:1", host_paths=("/a\n/b",))


def _backend(docker, tmp_path, cap=Resources(cpu_cores=1, memory_mb=256, disk_mb=64)):
    return ContainerBackend(group=ResourceGroup(ACCOUNTING, cap), collect_root=str(tmp_path),
                            runner=docker, clock=docker.clock)


class _Finishing(FakeDocker):
    """A fake engine whose probe container finishes at once and leaves a canned report."""

    def __init__(self, observations: dict[str, str]) -> None:
        super().__init__()
        self.text = "".join(f"{k}={v}\n" for k, v in observations.items()).encode()

    def _start(self, args, limit):
        done = super()._start(args, limit)
        name, _ = self._find(args[-1])
        self.outputs[name] = tar_of([("files", "dir", None), ("files/probe.txt", "file", self.text)])
        self.finish(name)
        return done


def test_d11_run_probe_goes_through_the_backend_and_wipes_its_container(tmp_path):
    docker = _Finishing(GOOD)
    report = run_probe(_backend(docker, tmp_path), image="example/image:1",
                       host_paths=("/srv/example-vault", "/srv/example-db.sock"), sleep=lambda s: None)
    assert report.passed and enable_capacity(report) is None
    assert docker.containers == {} and docker.volumes == {}
    created = docker.issued("create")
    assert len(created) == 1 and "--network" in created[0]
    assert created[0][created[0].index("--network") + 1] == "none"


def test_d11_run_probe_with_a_loosened_container_refuses_capacity(tmp_path):
    docker = _Finishing({**GOOD, "host_path_0": "visible"})
    report = run_probe(_backend(docker, tmp_path), image="example/image:1",
                       host_paths=("/srv/example-vault", "/srv/example-db.sock"), sleep=lambda s: None)
    assert not report.passed and enable_capacity(report).code == "conformance_probe_failed"


def test_d11_a_probe_that_never_finishes_fails_and_its_container_is_removed(tmp_path):
    docker = FakeDocker()
    report = run_probe(_backend(docker, tmp_path), image="example/image:1",
                       host_paths=("/srv/example-vault",), sleep=lambda s: docker.tick(10))
    assert not report.passed and "probe_can_see" in _failed(report)
    assert docker.containers == {} and docker.volumes == {}


def test_d11_a_probe_that_cannot_start_is_a_failed_report_not_an_exception(tmp_path):
    docker = FakeDocker()
    tiny = Resources(cpu_cores=0.1, memory_mb=8, disk_mb=1)
    report = run_probe(_backend(docker, tmp_path, cap=tiny), image="example/image:1",
                       host_paths=("/srv/example-vault",), sleep=lambda s: None)
    assert not report.passed and enable_capacity(report) is not None
