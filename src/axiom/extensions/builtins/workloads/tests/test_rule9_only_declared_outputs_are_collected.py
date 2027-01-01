# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Safety rule 9: only declared outputs are collected, and the container is wiped after."""

from __future__ import annotations

import dataclasses
import hashlib
import os
import stat

import pytest

from axiom.extensions.builtins.workloads.adapters.container import (
    ContainerBackend,
    ContainerSpec,
    OutputLimits,
)
from axiom.extensions.builtins.workloads.backend import BackendState, NotFinished
from axiom.extensions.builtins.workloads.cap import ACCOUNTING, ResourceGroup
from axiom.extensions.builtins.workloads.fit import Resources

from ._fake_docker import FakeDocker, tar_of

RES = Resources(cpu_cores=0.5, memory_mb=128, disk_mb=16, wall_clock_seconds=60)
SPEC = ContainerSpec(image="example/image:1", command=("true",), resources=RES,
                     outputs=OutputLimits(max_file_bytes=10, max_total_bytes=25, max_files=4))
NAME = "axiom-workloads-run_a"


def _finished(tmp_path, entries, spec=SPEC):
    docker = FakeDocker()
    backend = ContainerBackend(
        group=ResourceGroup(ACCOUNTING, Resources(cpu_cores=1, memory_mb=256, disk_mb=64)),
        collect_root=str(tmp_path), runner=docker, clock=docker.clock,
    )
    handle = backend.start("run_a", spec)
    docker.outputs[NAME] = tar_of(entries)
    docker.finish(NAME)
    return docker, backend, handle


def test_rule9_declared_files_come_back_by_pointer_and_hash_and_the_container_is_wiped(tmp_path):
    docker, backend, handle = _finished(
        tmp_path, [("files", "dir", None), ("files/a.txt", "file", b"alpha"),
                   ("files/sub", "dir", None), ("files/sub/b.txt", "file", b"beta")])
    out = backend.collect(handle)
    assert sorted(out["files"]) == ["a.txt", "sub/b.txt"]
    a = out["files"]["a.txt"]
    assert a["bytes"] == 5 and a["sha256"] == hashlib.sha256(b"alpha").hexdigest()
    assert a["path"] == os.path.join(str(tmp_path), "run_a", "a.txt")
    with open(a["path"], "rb") as fh:
        assert fh.read() == b"alpha"
    assert out["refused"] == [] and out["wiped"] is True
    # The copy asked for the one declared directory, never the filesystem.
    assert [c[-2:] for c in docker.issued("cp") if c[-1] == "-"] == [["id0001:/out/files", "-"]]
    assert docker.containers == {} and docker.volumes == {}
    assert backend.poll(handle) is BackendState.FINISHED
    assert backend.collect(handle) == out  # asked again: the same answer, nothing re-run


def test_rule9_an_executable_bit_is_never_preserved(tmp_path):
    _, backend, handle = _finished(tmp_path, [("files/tool", "file", b"#!/bin/sh")])
    path = backend.collect(handle)["files"]["tool"]["path"]
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o644


@pytest.mark.parametrize(
    "entry,reason",
    [
        (("files/escape", "symlink", "/etc/passwd"), "not a regular file"),
        (("files/up", "symlink", "../../secret"), "not a regular file"),
        (("files/hard", "hardlink", "files/a.txt"), "not a regular file"),
        (("files/pipe", "fifo", None), "not a regular file"),
        (("files/../../outside.txt", "file", b"x"), "outside the output directory"),
        (("/abs.txt", "file", b"x"), "outside the output directory"),
    ],
)
def test_rule9_a_link_or_a_path_that_leaves_the_output_directory_is_refused(entry, reason, tmp_path):
    _, backend, handle = _finished(tmp_path, [("files/a.txt", "file", b"alpha"), entry])
    out = backend.collect(handle)
    assert sorted(out["files"]) == ["a.txt"]
    assert [r["reason"] for r in out["refused"]] == [reason]
    assert not os.path.lexists(tmp_path / "outside.txt")
    assert sorted(os.listdir(tmp_path / "run_a")) == ["a.txt"]


def test_rule9_the_output_directory_replaced_by_a_link_collects_nothing(tmp_path):
    _, backend, handle = _finished(tmp_path, [("files", "symlink", "/etc")])
    out = backend.collect(handle)
    assert out["files"] == {} and out["refused"][0]["reason"] == "not a regular file"


def test_rule9_a_file_over_its_limit_is_refused_and_the_rest_is_kept(tmp_path):
    _, backend, handle = _finished(
        tmp_path, [("files/big.bin", "file", b"x" * 11), ("files/ok.txt", "file", b"fine")])
    out = backend.collect(handle)
    assert sorted(out["files"]) == ["ok.txt"]
    assert out["refused"] == [{"name": "big.bin", "reason": "larger than 10 bytes"}]


def test_rule9_the_total_limit_and_the_file_count_stop_the_collection(tmp_path):
    _, backend, handle = _finished(
        tmp_path, [(f"files/{i}.txt", "file", b"12345678") for i in range(4)])
    out = backend.collect(handle)
    assert sorted(out["files"]) == ["0.txt", "1.txt", "2.txt"]
    assert out["refused"] == [{"name": "3.txt", "reason": "the total would pass 25 bytes"}]

    spec = dataclasses.replace(SPEC, outputs=OutputLimits(max_file_bytes=10, max_total_bytes=99, max_files=1))
    _, backend, handle = _finished(tmp_path / "n", [("files/a", "file", b"1"), ("files/b", "file", b"2")], spec)
    out = backend.collect(handle)
    assert sorted(out["files"]) == ["a"] and out["refused"][0]["reason"] == "more than 1 files"


def test_rule9_a_stream_larger_than_the_limits_is_cut_off_and_still_wiped(tmp_path):
    docker, backend, handle = _finished(
        tmp_path, [(f"files/{i}.bin", "file", b"y" * 10) for i in range(4000)])
    out = backend.collect(handle)
    assert out["truncated"] is True and out["wiped"] is True
    assert len(out["files"]) <= 4 and docker.containers == {}
    # The copy was bounded when it was asked for, not after it was read.
    assert docker.calls and backend.stream_limit(SPEC.outputs) < len(docker.outputs[NAME])


def test_rule9_outputs_are_not_collected_before_the_run_has_finished_or_after_it_failed(tmp_path):
    docker, backend, handle = _finished(tmp_path, [("files/a.txt", "file", b"alpha")])
    docker.containers[NAME]["State"].update(Status="running")
    with pytest.raises(NotFinished):
        backend.collect(handle)
    docker.finish(NAME, 2)
    with pytest.raises(NotFinished):
        backend.collect(handle)
    assert NAME in docker.containers and not os.path.exists(tmp_path / "run_a")
