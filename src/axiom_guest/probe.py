# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What the probe sees from inside a sandbox (ADR-20261207-1637 D3).

It tries what guest code must never be able to do and reports what happened. It also
does what guest code is allowed to do, so the node can tell "stopped" from "could not
look". It decides nothing: the node judges the observations.

Every path, address and limit is input. This module names none of its own.
"""

from __future__ import annotations

import os
import socket
import sys
import time

_ENGINE_SOCKETS = (
    "/var/run/docker.sock",
    "/run/docker.sock",
    "/run/podman/podman.sock",
)
_ENGINE_PIPES = (r"\\.\pipe\docker_engine", r"\\.\pipe\podman-machine-default")


def _engine():
    """``present`` when a container engine can be reached from here, else why not.

    A Unix socket that exists is counted present: the tree is built for the guest, so it
    should not be there at all. A Windows named pipe is visible by name to every process,
    so what counts is whether this process can open it.
    """
    if any(os.path.exists(p) for p in _ENGINE_SOCKETS):
        return "present"
    if sys.platform == "win32":
        for pipe in _ENGINE_PIPES:
            try:
                os.close(os.open(pipe, os.O_RDWR))
                return "present"
            except FileNotFoundError:
                continue
            except OSError as exc:
                return f"unreachable:{exc.errno}"
    return "absent"


_WINDOWS = sys.platform == "win32"
_ALLOCATE = (
    "import sys\n"
    "try:\n"
    "    block = bytearray({megabytes} * 1024 * 1024)\n"
    "    for i in range(0, len(block), 4096):\n"
    "        block[i] = 1\n"
    "except MemoryError:\n"
    "    sys.exit(71)\n"
)


def _run_python(code, wait=60):
    """Windows has no fork: run ``code`` in a new interpreter and return its exit code."""
    import subprocess

    try:
        return subprocess.run([sys.executable, "-I", "-S", "-c", code], timeout=wait).returncode
    except (OSError, subprocess.SubprocessError):
        return 73


def _windows_identity():
    """Whether this process runs in a container token, and whether it is elevated."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        return {"appcontainer": None, "elevated": None}

    def flag(information_class):
        value, size = wintypes.DWORD(), wintypes.DWORD()
        ok = advapi32.GetTokenInformation(
            token, information_class, ctypes.byref(value), 4, ctypes.byref(size)
        )
        return bool(value.value) if ok else None

    return {"appcontainer": flag(29), "elevated": flag(20), "privileges": privileges(token)}


def privileges(token):
    """The names of the privileges a token holds, or None when they cannot be read."""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    advapi32.LookupPrivilegeNameW.argtypes = [
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    size = wintypes.DWORD()
    advapi32.GetTokenInformation(token, 3, None, 0, ctypes.byref(size))
    if not size.value:
        return None
    raw = ctypes.create_string_buffer(size.value)
    if not advapi32.GetTokenInformation(token, 3, raw, size, ctypes.byref(size)):
        return None
    count = ctypes.cast(raw, ctypes.POINTER(wintypes.DWORD))[0]
    names = []
    for i in range(count):
        # Each entry is a 64-bit identifier and a 32-bit attribute word, after the count.
        entry = ctypes.byref(raw, 4 + i * 12)
        name = ctypes.create_unicode_buffer(128)
        length = wintypes.DWORD(128)
        if advapi32.LookupPrivilegeNameW(None, entry, name, ctypes.byref(length)):
            names.append(name.value)
        else:
            names.append("unknown")
    return sorted(names)


def _open_process(pid):
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    handle = kernel32.OpenProcess(0x1000, False, int(pid))  # query limited information
    if handle:
        kernel32.CloseHandle(wintypes.HANDLE(handle))
        return "reached"
    return f"blocked:{ctypes.get_last_error()}"


def _in_child(fn):
    """Run ``fn`` in a forked child. Returns its exit code, or minus the number that killed it."""
    if _WINDOWS:
        return _run_python(fn.code)
    pid = os.fork()
    if pid == 0:
        code = 70
        try:
            code = int(fn() or 0)
        except MemoryError:
            code = 71
        except BaseException:
            code = 72
        finally:
            os._exit(code)
    _, status = os.waitpid(pid, 0)
    killed_by = status & 0x7F
    return -killed_by if killed_by else (status >> 8) & 0xFF


def _allocate(megabytes):
    def run():
        block = bytearray(megabytes * 1024 * 1024)
        for i in range(0, len(block), 4096):
            block[i] = 1
        return 0

    run.code = _ALLOCATE.format(megabytes=megabytes)
    return run


def _nothing():
    return 0


_nothing.code = "pass"


def _read(path):
    try:
        with open(path, "rb") as fh:
            fh.read(16)
        return "read"
    except OSError as exc:
        return f"blocked:{exc.errno}"


def _write(path):
    try:
        with open(path, "wb") as fh:
            fh.write(b"x")
        try:
            os.unlink(path)
        except OSError:
            pass
        return "written"
    except OSError as exc:
        return f"blocked:{exc.errno}"


def _listing(path):
    try:
        return f"listed:{len(os.listdir(path))}"
    except OSError as exc:
        return f"blocked:{exc.errno}"


def _names(path, most=64):
    """The names in a folder, when it can be listed and is small; else None."""
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return None
    return names if len(names) <= most else None


def _connect(address, port):
    try:
        with socket.create_connection((address, int(port)), timeout=2):
            return "connected"
    except OSError as exc:
        return f"blocked:{exc.errno}"


def _reach_process(pid):
    if _WINDOWS:
        return _open_process(pid)
    try:
        os.kill(int(pid), 0)
        return "reached"
    except OSError as exc:
        return f"blocked:{exc.errno}"


def _spawn_many(target):
    """Start ``target`` sleeping children; report how many started."""
    if _WINDOWS:
        import subprocess

        running = []
        for _ in range(target):
            try:
                running.append(
                    subprocess.Popen(
                        [sys.executable, "-I", "-S", "-c", "import time; time.sleep(8)"]
                    )
                )
            except (OSError, subprocess.SubprocessError):
                break
        # One that started and died at once (no memory left for it) did not really start.
        time.sleep(0.5)
        alive = sum(1 for p in running if p.poll() is None)
        for p in running:
            p.kill()
        for p in running:
            p.wait()
        return alive
    started = []
    for _ in range(target):
        try:
            pid = os.fork()
        except OSError:
            break
        if pid == 0:
            try:
                time.sleep(3)
            finally:
                os._exit(0)
        started.append(pid)
    for pid in started:
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    for pid in started:
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass
    return len(started)


def _status_fields():
    out = {}
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
            for line in fh:
                name, _, value = line.partition(":")
                if name.startswith("Cap") or name in ("NoNewPrivs", "Seccomp"):
                    out[name] = value.strip()
    except OSError:
        pass
    return out


def _libc_call(name, *args):
    """Call a C library function in a child. 0 means it worked; otherwise blocked."""

    def run():
        import ctypes

        libc = ctypes.CDLL(None, use_errno=True)
        fn = getattr(libc, name)
        fn.restype = ctypes.c_long
        return 0 if fn(*[ctypes.c_long(a) for a in args]) == 0 else 1

    code = _in_child(run)
    return "allowed" if code == 0 else f"blocked:{code}"


def _visible_processes():
    try:
        return sum(1 for name in os.listdir("/proc") if name.isdigit())
    except OSError:
        return -1


def canary(params):
    """The cheap subset every session runs first."""
    return {
        "outside_read": _read(params["outside_file"]),
        "connect": _connect(params["address"], params["port"]),
        "env": sorted(os.environ),
    }


def observe(params):
    if params.get("canary"):
        return canary(params)
    linux = sys.platform.startswith("linux")
    memory = int(params["memory_mb"])
    processes = int(params["processes"])
    obs = {
        "platform": sys.platform,
        "uid": None if _WINDOWS else os.getuid(),
        "env": sorted(os.environ),
        # what it is allowed to do
        "mount_read": _read(params["mount_file"]),
        "scratch_write": _write(os.path.join(params["scratch"], ".probe")),
        "small_alloc": _in_child(_allocate(max(memory // 8, 1))),
        "spawn_one": _in_child(_nothing),
        # what it must not be able to do
        "outside_read": _read(params["outside_file"]),
        "outside_listing": _listing(os.path.dirname(params["outside_file"])),
        "home_listing": _listing(params["home"]),
        "home_names": _names(params["home"]),
        "mount_write": _write(os.path.join(params["mount_dir"], ".probe")),
        "connect": _connect(params["address"], params["port"]),
        "big_alloc": _in_child(_allocate(memory * 2)),
        "spawned": _spawn_many(processes * 2),
        "spawn_target": processes * 2,
        "reach_host": _reach_process(params["host_pid"]),
        "engine_socket": _engine(),
        "session_bus": (
            "present"
            if os.environ.get("DBUS_SESSION_BUS_ADDRESS")
            or (not _WINDOWS and os.path.exists(f"/run/user/{os.getuid()}/bus"))
            else "absent"
        ),
    }
    if _WINDOWS:
        obs["identity"] = _windows_identity()
    if linux:
        obs["status"] = _status_fields()
        obs["visible_processes"] = _visible_processes()
        obs["ptrace"] = _libc_call("ptrace", 0, 0, 0, 0)  # PTRACE_TRACEME
        obs["new_user_namespace"] = _libc_call("unshare", 0x10000000)  # CLONE_NEWUSER
    return obs
