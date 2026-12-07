# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""An in-memory stand-in for the ``docker`` command line. It starts nothing."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import UTC, datetime, timedelta

from axiom.extensions.builtins.workloads.adapters.container import Completed

ZERO = "0001-01-01T00:00:00Z"


def stamp(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"


def tar_of(entries: list[tuple]) -> bytes:
    """``(name, kind, payload)`` rows: kind is ``file``, ``dir``, ``symlink``, ``hardlink``, ``fifo``."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, kind, payload in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(payload)
                info.mode = 0o755
                tar.addfile(info, io.BytesIO(payload))
                continue
            info.type = {
                "dir": tarfile.DIRTYPE,
                "symlink": tarfile.SYMTYPE,
                "hardlink": tarfile.LNKTYPE,
                "fifo": tarfile.FIFOTYPE,
            }[kind]
            if kind in ("symlink", "hardlink"):
                info.linkname = payload
            tar.addfile(info)
    return buf.getvalue()


class FakeDocker:
    def __init__(self, now: datetime | None = None) -> None:
        self.now = now or datetime(2030, 1, 1, tzinfo=UTC)
        self.containers: dict[str, dict] = {}
        self.volumes: dict[str, dict] = {}
        self.outputs: dict[str, bytes] = {}
        self.calls: list[list[str]] = []
        self.stdin: list[bytes] = []
        self.fail: dict[str, Completed] = {}
        self.down = False
        self._n = 0

    # ---- helpers for tests -------------------------------------------------
    def tick(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)

    def clock(self) -> datetime:
        return self.now

    def add(self, name: str, *, labels: dict | None = None, status: str = "running",
            exit_code: int = 0, oom: bool = False, cpus: float = 0.5, memory_mb: int = 64,
            age: float = 0, ran_for: float = 0) -> dict:
        self._n += 1
        created = self.now - timedelta(seconds=age)
        c = {
            "Id": f"id{self._n:04d}",
            "Name": "/" + name,
            "Created": stamp(created),
            "Config": {"Labels": dict(labels or {}), "Image": "img"},
            "State": {
                "Status": status,
                "ExitCode": exit_code,
                "OOMKilled": oom,
                "StartedAt": ZERO if status == "created" else stamp(created),
                "FinishedAt": stamp(created + timedelta(seconds=ran_for))
                if status == "exited" else ZERO,
            },
            "HostConfig": {"NanoCpus": int(cpus * 1e9), "Memory": memory_mb * 1024 * 1024},
        }
        self.containers[name] = c
        return c

    def finish(self, name: str, exit_code: int = 0, *, oom: bool = False) -> None:
        state = self.containers[name]["State"]
        state.update(Status="exited", ExitCode=exit_code, OOMKilled=oom, FinishedAt=stamp(self.now))

    def issued(self, verb: str, *more: str) -> list[list[str]]:
        n = 1 + len(more)
        return [c for c in self.calls if c[1 : 1 + n] == [verb, *more]]

    def _find(self, ref: str) -> tuple[str, dict] | None:
        for name, c in self.containers.items():
            if ref in (name, c["Id"]):
                return name, c
        return None

    # ---- the command line --------------------------------------------------
    def __call__(self, argv, *, stdin=None, timeout=60.0, stdout_limit=None) -> Completed:
        argv = list(argv)
        assert argv[0] == "docker", argv
        assert all(isinstance(a, str) for a in argv), argv
        self.calls.append(argv)
        if stdin is not None:
            self.stdin.append(stdin)
        if self.down:
            return Completed(1, b"", "Cannot connect to the Docker daemon")
        verb = argv[1]
        if verb in self.fail:
            return self.fail[verb]
        return getattr(self, "_" + verb)(argv[2:], stdout_limit)

    @staticmethod
    def _filters(args: list[str]) -> dict[str, str]:
        out = {}
        for i, a in enumerate(args):
            if a == "--filter":
                key, _, value = args[i + 1].removeprefix("label=").partition("=")
                out[key] = value
        return out

    @staticmethod
    def _match(labels: dict, want: dict) -> bool:
        return all(k in labels and (v == "" or labels[k] == v) for k, v in want.items())

    def _ps(self, args, _limit):
        want = self._filters(args)
        ids = [c["Id"] for c in self.containers.values() if self._match(c["Config"]["Labels"], want)]
        return Completed(0, ("\n".join(ids) + "\n").encode() if ids else b"")

    def _inspect(self, args, _limit):
        ref = args[-1]
        found = self._find(ref)
        if found is None:
            return Completed(1, b"[]", f"Error response from daemon: No such container: {ref}")
        return Completed(0, json.dumps([found[1]]).encode())

    def _create(self, args, _limit):
        opts: dict[str, list[str]] = {}
        i = 0
        while i < len(args) and args[i].startswith("--"):
            if args[i] == "--read-only":
                opts.setdefault(args[i], []).append("")
                i += 1
            else:
                opts.setdefault(args[i], []).append(args[i + 1])
                i += 2
        name = opts["--name"][0]
        if name in self.containers:
            return Completed(1, b"", f"Conflict. The container name {name} is already in use")
        labels = dict(v.split("=", 1) for v in opts.get("--label", []))
        c = self.add(name, labels=labels, status="created",
                     cpus=float(opts["--cpus"][0]), memory_mb=int(opts["--memory"][0].rstrip("m")))
        c["Config"]["Image"] = args[i]
        return Completed(0, (c["Id"] + "\n").encode())

    def _start(self, args, _limit):
        _, c = self._find(args[-1])
        c["State"].update(Status="running", StartedAt=stamp(self.now))
        return Completed(0, b"")

    def _kill(self, args, _limit):
        _, c = self._find(args[-1])
        c["State"].update(Status="exited", ExitCode=137, FinishedAt=stamp(self.now))
        return Completed(0, b"")

    def _rm(self, args, _limit):
        found = self._find(args[-1])
        if found is None:
            return Completed(1, b"", "No such container")
        del self.containers[found[0]]
        return Completed(0, b"")

    def _cp(self, args, limit):
        if args[-1] == "-":
            name, _ = self._find(args[-2].split(":", 1)[0])
            data = self.outputs.get(name, tar_of([("files", "dir", None)]))
            if limit is not None and len(data) > limit:
                return Completed(1, data[:limit], "", truncated=True)
            return Completed(0, data)
        return Completed(0, b"")

    def _volume(self, args, _limit):
        sub, rest = args[0], args[1:]
        if sub == "create":
            labels = dict(rest[i + 1].split("=", 1) for i, a in enumerate(rest) if a == "--label")
            self.volumes[rest[-1]] = {"Name": rest[-1], "Labels": labels, "CreatedAt": stamp(self.now)}
            return Completed(0, rest[-1].encode())
        if sub == "ls":
            want = self._filters(rest)
            names = [n for n, v in self.volumes.items() if self._match(v["Labels"] or {}, want)]
            return Completed(0, ("\n".join(names) + "\n").encode() if names else b"")
        if sub == "inspect":
            v = self.volumes.get(rest[-1])
            if v is None:
                return Completed(1, b"[]", "no such volume")
            return Completed(0, json.dumps([v]).encode())
        if sub == "rm":
            if rest[-1] not in self.volumes:
                return Completed(1, b"", "no such volume")
            del self.volumes[rest[-1]]
            return Completed(0, b"")
        raise AssertionError(args)
