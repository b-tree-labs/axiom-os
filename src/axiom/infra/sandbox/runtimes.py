# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""How a sandbox policy is enforced on this machine (ADR-20261207-1637 D1, D2).

One interface, ``start(policy, command) -> Child``, and the process-tier runtimes that
need no root: Seatbelt on macOS, bubblewrap on Linux. The child gets a clean
environment, a private scratch directory, the policy's read-only mounts, the channel's
two file descriptors, and nothing else.

A runtime here only builds and starts the confinement. Whether it holds is the probe's
answer (``probe.py``), and a session is opened only on a runtime that passed.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

import axiom_guest  # noqa: E402 - the folder is what gets mounted
from axiom.infra.sandbox import seccomp
from axiom.infra.sandbox.policy import PolicyRefused, SandboxPolicy, Tier

GUEST_DIR = Path(axiom_guest.__file__).resolve().parent
PLACE_PREFIX = "axiom-sandbox-"
_STDERR_TAIL = 4000

#: Sets the limits a process can hold on itself, then becomes the command. It runs
#: inside the confinement, before any guest code. Limits it cannot set on a platform
#: are left to the runtime; the probe reports what actually holds.
_LAUNCH = r"""
import json, os, resource, sys
limits = json.loads(sys.argv[1])
for name, value in limits.items():
    number = getattr(resource, name, None)
    if number is not None:
        try:
            resource.setrlimit(number, (value, value))
        except (ValueError, OSError):
            pass
os.execvp(sys.argv[2], sys.argv[2:])
"""

#: Starts the guest loop from the mounted library, loaded by its folder so nothing
#: beside it becomes importable. ``-I -S`` gives the standard library and nothing
#: installed on the machine.
_BOOT = (
    "import sys, importlib.util as u; d = sys.argv[1]; "
    "s = u.spec_from_file_location('axiom_guest', d + '/__init__.py', "
    "submodule_search_locations=[d]); m = u.module_from_spec(s); "
    "sys.modules['axiom_guest'] = m; s.loader.exec_module(m); "
    "from axiom_guest.worker import main; raise SystemExit(main(sys.argv[2:]))"
)


@dataclass(frozen=True)
class Refusal:
    """One reason a sandbox is not started: a code, a reason and a fix."""

    code: str
    why: str
    fix: str

    def to_unmet(self) -> dict[str, str]:
        return {"id": self.code, "why": self.why, "fix": self.fix}


class SandboxRefused(Exception):
    """The sandbox was not started. ``refusals`` say why and what fixes it."""

    def __init__(self, refusals: Sequence[Refusal]):
        self.refusals = tuple(refusals)
        super().__init__("; ".join(f"{r.why} ({r.fix})" for r in self.refusals))


def base_python() -> str:
    """The interpreter itself, not a virtual environment's link to it."""
    return os.path.realpath(getattr(sys, "_base_executable", None) or sys.executable)


def guest_command(
    fd_in: int, fd_out: int, modules: Sequence[str] = (), *, handles: bool = False
) -> list[str]:
    """The command that serves the channel on the two descriptors with ``modules`` loaded.

    With ``handles`` the two numbers are Windows handles, which the guest turns into
    descriptors itself.
    """
    return [
        base_python(),
        "-I",
        "-S",
        "-c",
        _BOOT,
        str(GUEST_DIR),
        "--fd-in",
        str(fd_in),
        "--fd-out",
        str(fd_out),
        *(["--handles"] if handles else []),
        *modules,
    ]


def _rlimits(policy: SandboxPolicy) -> dict[str, int]:
    limits = policy.limits
    out = {
        "RLIMIT_CORE": 0,
        "RLIMIT_FSIZE": limits.scratch_mb * 1024 * 1024,
        "RLIMIT_NOFILE": 256,
        "RLIMIT_CPU": int(limits.wall_clock_seconds * max(limits.cpu_cores, 1)) + 1,
    }
    if sys.platform.startswith("linux"):
        out["RLIMIT_AS"] = limits.memory_mb * 1024 * 1024
        out["RLIMIT_NPROC"] = limits.processes
    return out


@dataclass
class Child:
    """A started sandbox: the process, the channel's ends, and what to clean up."""

    proc: subprocess.Popen
    read_fd: int
    write_fd: int
    place: Path
    scratch: Path
    runtime: str
    enforcement: str = ""
    #: What the runtime must undo when the place closes (grants, profiles, handles).
    on_close: Callable[[], None] | None = field(default=None, repr=False)
    _closed: bool = field(default=False, repr=False)

    def kill(self) -> None:
        if self.proc.poll() is None:
            try:
                os.killpg(self.proc.pid, 9) if hasattr(os, "killpg") else self.proc.kill()
            except (ProcessLookupError, PermissionError):
                self.proc.kill()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def stderr_tail(self) -> str:
        try:
            data = (self.place / "stderr").read_bytes()
        except OSError:
            return ""
        return data[-_STDERR_TAIL:].decode("utf-8", "replace")

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.kill()
        for fd in (self.read_fd, self.write_fd):
            try:
                os.close(fd)
            except OSError:
                pass
        if self.on_close is not None:
            try:
                self.on_close()
            except OSError:
                pass
        shutil.rmtree(self.place, ignore_errors=True)


class Runtime:
    """One way to enforce a policy. Subclasses build the confinement's command."""

    name = ""
    tier = Tier.PROCESS
    platform_prefix = ""

    def unavailable(self) -> Refusal | None:
        raise NotImplementedError

    def version(self) -> str:
        raise NotImplementedError

    def enforcement(self) -> str:
        """How memory and process limits are held: recorded with every probe."""
        return "rlimit"

    def extra_profile(self) -> str:
        """Anything else the confinement depends on, for the profile hash."""
        return ""

    def confine(
        self,
        policy: SandboxPolicy,
        inner: Sequence[str],
        env: Mapping[str, str],
        place: Path,
        scratch: Path,
    ) -> tuple[list[str], tuple[int, ...]]:
        """``(argv, extra file descriptors to pass)`` for ``inner`` under ``policy``."""
        raise NotImplementedError

    def profile_hash(self, policy: SandboxPolicy) -> str:
        """Changes whenever the confinement this runtime would build changes."""
        place = Path("/place")
        argv, _ = self.confine(policy, ["CMD"], {"K": "V"}, place, place / "scratch")
        text = json.dumps([self.name, self.enforcement(), argv, self.extra_profile()])
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def launcher_env(self, env: Mapping[str, str]) -> dict[str, str]:
        """The environment of the confinement's own command. The guest's is ``env`` alone."""
        return dict(env)

    def refuse_unless_startable(self, policy: SandboxPolicy, modules: Sequence[str] = ()) -> None:
        """Raise :class:`SandboxRefused` with every reason this policy cannot start here."""
        refusals: list[Refusal] = []
        try:
            policy.check()
        except PolicyRefused as exc:
            refusals.append(Refusal("sandbox.policy_refused", str(exc), "correct the policy"))
        gone = self.unavailable()
        if gone is not None:
            refusals.append(gone)
        if not policy.accepts(self.tier):
            refusals.append(
                Refusal(
                    "sandbox.tier_not_available",
                    f"the policy needs the {policy.tier.value} tier and {self.name} is "
                    f"{self.tier.value} tier",
                    "no kernel-tier runtime is built yet; this work cannot run on this node",
                )
            )
        if policy.dial_class() != "sealed" or policy.devices:
            refusals.append(
                Refusal(
                    "sandbox.dial_not_built",
                    f"the policy opens dials ({policy.dial_class()}"
                    + (", devices" if policy.devices else "")
                    + ") that no runtime enforces yet",
                    "close them; egress, state, attach and devices arrive in later slices",
                )
            )
        for mount in policy.mounts:
            if not os.path.isabs(mount.source) or not os.path.exists(mount.source):
                refusals.append(
                    Refusal(
                        "sandbox.mount_missing",
                        f"the mount {mount.name!r} has no source at an absolute path",
                        "name a file or folder that exists",
                    )
                )
        for path in modules:
            real = os.path.realpath(path)
            if not any(
                real == root or real.startswith(root + os.sep)
                for root in (os.path.realpath(m.source) for m in policy.mounts)
            ):
                refusals.append(
                    Refusal(
                        "sandbox.module_not_mounted",
                        f"the module {path!r} is not inside a mount of this policy",
                        "mount the folder that holds it",
                    )
                )
        if refusals:
            raise SandboxRefused(refusals)

    def start(self, policy: SandboxPolicy, modules: Sequence[str] = ()) -> Child:
        """Start the guest loop under ``policy`` with ``modules`` loaded."""
        self.refuse_unless_startable(policy, modules)
        root = Path(os.path.realpath(tempfile.gettempdir()))
        place = Path(tempfile.mkdtemp(prefix=f"{PLACE_PREFIX}{os.getpid()}-", dir=root))
        scratch = place / "scratch"
        scratch.mkdir()
        to_child_r, to_child_w = os.pipe()
        from_child_r, from_child_w = os.pipe()
        env = {
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
        }
        inner = [
            base_python(),
            "-I",
            "-S",
            "-c",
            _LAUNCH,
            json.dumps(_rlimits(policy)),
            *guest_command(to_child_r, from_child_w, [os.path.realpath(m) for m in modules]),
        ]
        extra: tuple[int, ...] = ()
        try:
            argv, extra = self.confine(policy, inner, env, place, scratch)
            with open(place / "stderr", "wb") as err:
                proc = subprocess.Popen(  # noqa: S603 - argv is built here, never a shell
                    argv,
                    env=self.launcher_env(env),
                    cwd=str(scratch),
                    stdin=subprocess.DEVNULL,
                    stdout=err,
                    stderr=err,
                    pass_fds=(to_child_r, from_child_w, *extra),
                    start_new_session=True,
                )
        except BaseException:
            for fd in (to_child_w, from_child_r):
                os.close(fd)
            shutil.rmtree(place, ignore_errors=True)
            raise
        finally:
            for fd in (to_child_r, from_child_w, *extra):
                os.close(fd)
        return Child(
            proc=proc,
            read_fd=from_child_r,
            write_fd=to_child_w,
            place=place,
            scratch=scratch,
            runtime=self.name,
            enforcement=self.enforcement(),
        )


def _ancestors(path: str) -> list[str]:
    out = []
    parent = os.path.dirname(path)
    while parent and parent != "/":
        out.append(parent)
        parent = os.path.dirname(parent)
    return out


def _readable_roots(policy: SandboxPolicy) -> list[str]:
    """What every Python guest reads: the interpreter, the guest library, the mounts."""
    python = base_python()
    roots = [os.path.realpath(sys.base_prefix), os.path.dirname(python), str(GUEST_DIR)]
    roots += [os.path.realpath(m.source) for m in policy.mounts]
    return list(dict.fromkeys(roots))


class Seatbelt(Runtime):
    """macOS. Confines files and network; it cannot limit memory or process count,
    so a pass here is a development grade and never serves others (D3)."""

    name = "seatbelt"
    platform_prefix = "darwin"
    binary = "/usr/bin/sandbox-exec"
    _SYSTEM = (
        "/usr/lib",
        "/usr/share",
        "/System",
        "/Library/Apple",
        "/private/var/db/dyld",
        "/private/var/db/timezone",
    )

    def unavailable(self) -> Refusal | None:
        if not sys.platform.startswith("darwin") or not os.path.exists(self.binary):
            return Refusal(
                "sandbox.seatbelt_missing",
                "this machine has no sandbox-exec",
                "Seatbelt is the macOS runtime; on Linux install bubblewrap",
            )
        return None

    def version(self) -> str:
        return "macos-" + (platform.mac_ver()[0] or "unknown")

    def profile(self, policy: SandboxPolicy, scratch: Path) -> str:
        roots = _readable_roots(policy)
        python = base_python()
        if "/Cellar/" in python:  # a package manager's interpreter links its siblings
            brew = python.split("/Cellar/")[0]
            roots += [f"{brew}/Cellar", f"{brew}/opt", f"{brew}/lib"]
        read = [*self._SYSTEM, *roots, str(scratch)]
        stat_only = sorted({a for p in read for a in _ancestors(p)} | {"/"})

        def q(path: str) -> str:
            return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'

        lines = [
            "(version 1)",
            "(deny default)",
            "(allow process-fork)",
            "(allow process-exec " + " ".join(f"(subpath {q(p)})" for p in roots) + ")",
            "(allow " + "sig" + "nal (target same-sandbox))",
            "(allow process-info* (target self))",
            "(allow sysctl-read)",
            "(allow file-read-metadata " + " ".join(f"(literal {q(p)})" for p in stat_only) + ")",
            "(allow file-read* " + " ".join(f"(subpath {q(p)})" for p in read) + ")",
            # The loader reads the root folder itself; nothing under it is opened by this.
            '(allow file-read* (literal "/"))',
            '(allow file-read* (literal "/dev/null") (literal "/dev/urandom") '
            '(literal "/dev/random"))',
            f"(allow file-write* (subpath {q(str(scratch))}))",
            '(allow file-write-data (literal "/dev/null"))',
        ]
        return "\n".join(lines) + "\n"

    def confine(self, policy, inner, env, place, scratch):
        return [self.binary, "-p", self.profile(policy, scratch), *inner], ()


def user_manager_available(env: Mapping[str, str] | None = None, which=shutil.which) -> bool:
    """Whether ``systemd-run --user`` has a user manager to talk to."""
    environ = os.environ if env is None else env
    return bool(which("systemd-run")) and any(
        environ.get(v) for v in ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")
    )


class Bubblewrap(Runtime):
    """Linux. Its own user, network, process and mount namespaces, no capability, a
    system-call filter, and memory, cpu and process limits from a systemd scope where
    the machine has a user manager."""

    name = "bubblewrap"
    platform_prefix = "linux"
    _SYSTEM = ("/usr", "/lib", "/lib64", "/bin", "/sbin")

    _BUS = ("XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS")

    def __init__(self, *, which=shutil.which, env: Mapping[str, str] | None = None, trial=None):
        self._which = which
        self._env = env
        self._trial = trial if trial is not None else self._try_scope
        self._scope_works: bool | None = None

    def _try_scope(self) -> bool:
        """Whether the user manager will actually make a scope, asked once."""
        try:
            done = subprocess.run(  # noqa: S603, S607 - a fixed system tool, our own arguments
                ["systemd-run", "--user", "--scope", "--quiet", "--collect", "true"],
                capture_output=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return done.returncode == 0

    def launcher_env(self, env: Mapping[str, str]) -> dict[str, str]:
        # systemd-run finds the user manager through these. bwrap clears the environment
        # before the guest starts, so the guest never sees them; the probe checks that.
        out = dict(env)
        if self.enforcement() == "scope":
            environ = os.environ if self._env is None else self._env
            out.update({k: environ[k] for k in self._BUS if environ.get(k)})
        return out

    def unavailable(self) -> Refusal | None:
        if not sys.platform.startswith("linux") or not self._which("bwrap"):
            return Refusal(
                "sandbox.bubblewrap_missing",
                "this machine has no bwrap",
                "install the bubblewrap package",
            )
        if seccomp.build_filter() is None:
            return Refusal(
                "sandbox.no_syscall_filter",
                f"there is no system-call filter for {platform.machine()}",
                "run on x86-64 or arm64, or add this architecture's table",
            )
        return None

    def version(self) -> str:
        try:
            out = subprocess.run(  # noqa: S603, S607
                ["bwrap", "--version"], capture_output=True, text=True, timeout=5, check=False
            )
        except (OSError, subprocess.TimeoutExpired):
            return "unknown"
        return out.stdout.strip() or "unknown"

    def extra_profile(self) -> str:
        return hashlib.sha256(seccomp.build_filter() or b"").hexdigest()

    def enforcement(self) -> str:
        if not user_manager_available(self._env, self._which):
            return "rlimit"
        if self._scope_works is None:
            self._scope_works = bool(self._trial())
        return "scope" if self._scope_works else "rlimit"

    def scope(self, policy: SandboxPolicy) -> list[str]:
        if self.enforcement() != "scope":
            return []
        limits = policy.limits
        return [
            "systemd-run",
            "--user",
            "--scope",
            "--quiet",
            "--collect",
            f"--property=MemoryMax={limits.memory_mb}M",
            "--property=MemorySwapMax=0",
            f"--property=TasksMax={limits.processes}",
            f"--property=CPUQuota={int(limits.cpu_cores * 100)}%",
            "--",
        ]

    def confine(self, policy, inner, env, place, scratch):
        argv = [
            "bwrap",
            "--unshare-user",
            "--unshare-ipc",
            "--unshare-pid",
            "--unshare-net",
            "--unshare-uts",
            "--unshare-cgroup-try",
            "--disable-userns",
            "--die-with-parent",
            "--new-session",
            "--cap-drop",
            "ALL",
            "--clearenv",
        ]
        for key, value in env.items():
            argv += ["--setenv", key, value]
        for path in self._SYSTEM:
            if os.path.islink(path):
                argv += ["--symlink", os.readlink(path), path]
            elif os.path.isdir(path):
                argv += ["--ro-bind", path, path]
        argv += ["--ro-bind-try", "/etc/ld.so.cache", "/etc/ld.so.cache"]
        argv += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp"]
        for path in _readable_roots(policy):
            if not any(path == s or path.startswith(s + "/") for s in self._SYSTEM):
                argv += ["--ro-bind", path, path]
        argv += [
            "--size",
            str(policy.limits.scratch_mb * 1024 * 1024),
            "--tmpfs",
            str(scratch),
            "--chdir",
            str(scratch),
        ]
        extra: tuple[int, ...] = ()
        program = seccomp.build_filter()
        if program is not None and place.is_dir():
            path = place / "syscalls.bpf"
            path.write_bytes(program)
            fd = os.open(path, os.O_RDONLY)
            extra = (fd,)
            argv += ["--seccomp", str(fd)]
        else:
            argv += ["--seccomp", "FD"]
        return [*self.scope(policy), *argv, "--", *inner], extra


def known_runtimes() -> tuple[Runtime, ...]:
    """Every runtime this build knows, in the order they are tried."""
    from axiom.infra.sandbox.windows import AppContainer

    return (Bubblewrap(), Seatbelt(), AppContainer())


def _alive(pid: int) -> bool:
    """Whether a process with this id exists, without touching it."""
    if sys.platform == "win32":
        # os.kill ends the process on Windows whatever number it is given, so ask instead.
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if handle:
            kernel32.CloseHandle(wintypes.HANDLE(handle))
            return True
        return ctypes.get_last_error() == 5  # access denied: it exists and is not ours
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sweep(root: str | None = None) -> list[str]:
    """Remove the places of node processes that no longer exist. Returns what went."""
    base = Path(os.path.realpath(root or tempfile.gettempdir()))
    gone = []
    for entry in base.glob(PLACE_PREFIX + "*"):
        owner = entry.name[len(PLACE_PREFIX) :].split("-", 1)[0]
        if not owner.isdigit() or int(owner) == os.getpid() or _alive(int(owner)):
            continue
        shutil.rmtree(entry, ignore_errors=True)
        gone.append(entry.name)
    return gone


__all__ = [
    "Bubblewrap",
    "Child",
    "Runtime",
    "SandboxRefused",
    "Seatbelt",
    "base_python",
    "guest_command",
    "known_runtimes",
    "sweep",
    "user_manager_available",
]
