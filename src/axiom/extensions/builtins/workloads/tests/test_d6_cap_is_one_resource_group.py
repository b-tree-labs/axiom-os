# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D6, D6a and safety rule 1: all hosted work sits under one cap, held per platform."""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.workloads.cap import (
    ACCOUNTING,
    KERNEL,
    CapacityGroupNotSetUp,
    default_cap,
    machine_totals,
    resolve_resource_group,
    room,
)
from axiom.extensions.builtins.workloads.fit import Resources

CAP = Resources(cpu_cores=1, memory_mb=256, disk_mb=256)
RUN = Resources(cpu_cores=0.5, memory_mb=128, disk_mb=16, wall_clock_seconds=60)
LINUX = {"CgroupDriver": "systemd", "CgroupVersion": "2", "OperatingSystem": "A Linux"}


def test_d6a_a_run_fits_while_the_sum_stays_under_the_cap_and_free_is_reported():
    got = room(CAP, [RUN], RUN)
    assert got.ok
    assert got.used == Resources(cpu_cores=0.5, memory_mb=128, disk_mb=16)
    assert got.free == Resources(cpu_cores=0.5, memory_mb=128, disk_mb=240)


def test_d6a_a_run_that_would_take_the_sum_over_the_cap_is_refused_with_every_limit_named():
    got = room(CAP, [RUN, RUN], RUN)
    assert not got.ok
    assert [r.code for r in got.refusals] == ["cap_full.cpu_cores", "cap_full.memory_mb"]
    assert "0 is free" in got.refusals[0].why and got.refusals[0].fix


def test_d6a_a_run_larger_than_the_whole_cap_is_refused_as_above_the_cap():
    got = room(CAP, [], Resources(cpu_cores=2, memory_mb=64))
    assert [r.code for r in got.refusals] == ["above_cap.cpu_cores"]


def test_d6a_wall_clock_is_one_workloads_limit_and_the_cap_does_not_sum_it():
    long = Resources(cpu_cores=0.1, memory_mb=1, wall_clock_seconds=10**9)
    got = room(CAP, [long, long], long)
    assert got.ok and got.used.wall_clock_seconds == 0


def test_d6a_a_quantity_the_cap_does_not_have_is_refused_not_ignored():
    got = room(CAP, [], Resources(cpu_cores=0.1, memory_mb=1, gpu_count=1))
    assert [r.code for r in got.refusals] == ["above_cap.gpu_count"]


def test_decision_6_the_default_cap_is_a_third_of_the_cores_and_a_fifth_of_the_memory():
    totals = machine_totals({"NCPU": 10, "MemTotal": 8000 * 1024 * 1024})
    assert totals == Resources(cpu_cores=10, memory_mb=8000)
    assert default_cap(totals) == Resources(cpu_cores=3.33, memory_mb=1600, disk_mb=1600)


def _files(cpu: str | None, memory: str | None):
    table = {
        "/sys/fs/cgroup/axiom-workloads.slice/cpu.max": cpu,
        "/sys/fs/cgroup/axiom-workloads.slice/memory.max": memory,
    }
    return lambda path: table.get(path)


def test_d6_on_linux_the_kernel_group_is_used_when_it_exists_with_the_caps_limits():
    group = resolve_resource_group(
        CAP, platform="linux", info=LINUX, read_text=_files("100000 100000", str(256 * 1024 * 1024))
    )
    assert group.mode == KERNEL and group.kernel_enforced
    assert group.cgroup_parent == "axiom-workloads.slice"


def test_d6_the_cgroupfs_driver_names_its_parent_as_a_path():
    read = {"/sys/fs/cgroup/axiom-workloads/cpu.max": "50000 100000",
            "/sys/fs/cgroup/axiom-workloads/memory.max": "1048576"}.get
    group = resolve_resource_group(
        CAP, platform="linux", info={**LINUX, "CgroupDriver": "cgroupfs"}, read_text=read
    )
    assert group.cgroup_parent == "/axiom-workloads"


@pytest.mark.parametrize(
    "cpu,memory",
    [
        (None, None),  # the group does not exist
        ("max 100000", str(256 * 1024 * 1024)),  # no cpu limit: a group that caps nothing
        ("100000 100000", "max"),
        ("400000 100000", str(256 * 1024 * 1024)),  # looser than the declared cap
    ],
)
def test_d6_on_linux_a_missing_or_looser_group_refuses_and_names_the_one_time_step(cpu, memory):
    with pytest.raises(CapacityGroupNotSetUp) as raised:
        resolve_resource_group(CAP, platform="linux", info=LINUX, read_text=_files(cpu, memory))
    refusal = raised.value.refusal
    assert refusal.code == "capacity_group_not_set_up"
    assert "the capacity group is not set up" in refusal.why
    assert "as root" in refusal.fix and "operator-capacity-group.md" in refusal.fix


@pytest.mark.parametrize(
    "platform,info",
    [
        ("darwin", {"CgroupDriver": "cgroupfs", "CgroupVersion": "2"}),
        ("linux", {**LINUX, "OperatingSystem": "Docker Desktop"}),
        ("linux", {**LINUX, "CgroupVersion": "1"}),
        ("linux", {**LINUX, "SecurityOptions": ["name=seccomp", "name=rootless"]}),
    ],
)
def test_d6_where_the_group_cannot_be_seen_the_cap_is_held_by_accounting_and_says_so(platform, info):
    def never(path):
        raise AssertionError("an accounting group reads no kernel file")

    group = resolve_resource_group(CAP, platform=platform, info=info, read_text=never)
    assert group.mode == ACCOUNTING and not group.kernel_enforced
    assert group.cgroup_parent == "" and group.why


def test_d6_a_cap_states_cpu_and_memory():
    with pytest.raises(ValueError):
        resolve_resource_group(Resources(), platform="darwin", info={})
