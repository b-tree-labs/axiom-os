# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The Windows process-tier runtime: an AppContainer inside a job object.

An AppContainer is the Windows boundary that denies by default: a process in one can open
only what an access list grants to its own identity, and with no capability it has no
network, loopback included. The job object holds memory, process count and cpu for the
whole place and ends every process in it when the node lets go, so limits here are held
for the place and not per process.

What the guest is granted, and nothing else:

- read and execute on the interpreter and the guest library, granted once to the
  "all application packages" group (this is how Windows' own system folders are shared
  with every container; neither folder holds anything private);
- read and execute on the policy's mounts, granted to this place's own identity and
  removed when the place closes;
- modify on its scratch folder, to this place's own identity.

Each place has its own container profile, so one place cannot open another's scratch.
"""

from __future__ import annotations

import ctypes
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Sequence
from ctypes import wintypes
from pathlib import Path

from axiom.infra.sandbox.policy import SandboxPolicy
from axiom.infra.sandbox.runtimes import (
    GUEST_DIR,
    PLACE_PREFIX,
    Child,
    Refusal,
    Runtime,
    base_python,
    guest_command,
)

ALL_APPLICATION_PACKAGES = "*S-1-15-2-1"

_EXTENDED_STARTUPINFO_PRESENT = 0x00080000
_CREATE_SUSPENDED = 0x00000004
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_NO_WINDOW = 0x08000000
_STARTF_USESTDHANDLES = 0x00000100
_ATTRIBUTE_HANDLE_LIST = 0x00020002
_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
_JOB_EXTENDED_LIMIT = 9
_JOB_CPU_RATE = 15
_JOB_UI_RESTRICTIONS = 4
_LIMIT_ACTIVE_PROCESS = 0x00000008
_LIMIT_JOB_MEMORY = 0x00000200
_LIMIT_DIE_ON_UNHANDLED = 0x00000400
_LIMIT_KILL_ON_CLOSE = 0x00002000
_CPU_ENABLE = 0x1
_CPU_HARD_CAP = 0x4
_UI_ALL = 0xFF
_WAIT_TIMEOUT = 0x102
_STILL_ACTIVE = 259
_ALREADY_EXISTS = 0x800700B7


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _StartupInfoEx(ctypes.Structure):
    _fields_ = [("StartupInfo", _StartupInfo), ("lpAttributeList", ctypes.c_void_p)]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class _SecurityCapabilities(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
    ]


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [(name, ctypes.c_uint64) for name in ("a", "b", "c", "d", "e", "f")]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _CpuRate(ctypes.Structure):
    _fields_ = [("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD)]


class _UiRestrictions(ctypes.Structure):
    _fields_ = [("UIRestrictionsClass", wintypes.DWORD)]


def _libraries():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.CreateWellKnownSid.argtypes = [
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.CreateRestrictedToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.CreateProcessAsUserW.argtypes = [
        wintypes.HANDLE,
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_ProcessInformation),
    ]
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPWSTR,
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        ctypes.POINTER(_ProcessInformation),
    ]
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    userenv.CreateAppContainerProfile.restype = ctypes.c_long
    userenv.CreateAppContainerProfile.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    userenv.DeleteAppContainerProfile.restype = ctypes.c_long
    userenv.DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]
    advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    advapi32.FreeSid.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    return kernel32, userenv, advapi32


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


def _unprivileged_token(kernel32, advapi32):
    """This process's token with every privilege removed but the one every process needs
    to walk folders, so a guest started by an elevated node holds none of its privileges.

    The administrators group is left as it is. Turning it deny-only stops the guest from
    starting at all (it can no longer reach its desktop), and inside a container it opens
    nothing: a container process is refused any object whose access list does not also
    name its container, whatever groups its token carries. The probe checks both halves.
    """
    token = wintypes.HANDLE()
    # duplicate | query | assign primary
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x000B, ctypes.byref(token)):
        raise _fail("OpenProcessToken")
    try:
        restricted = wintypes.HANDLE()
        if not advapi32.CreateRestrictedToken(
            token, 0x1, 0, None, 0, None, 0, None, ctypes.byref(restricted)
        ):
            raise _fail("CreateRestrictedToken")
        return restricted
    finally:
        kernel32.CloseHandle(token)


def _fail(what: str) -> OSError:
    return OSError(f"{what} failed (Windows error {ctypes.get_last_error()})")


def _windows_folder(system: bool = False) -> str:
    """The Windows folder (or its system folder), asked of Windows and not of the
    environment, which a caller of the node could have changed."""
    buffer = ctypes.create_unicode_buffer(260)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    ask = kernel32.GetSystemDirectoryW if system else kernel32.GetWindowsDirectoryW
    if not ask(buffer, 260):
        raise _fail("GetSystemDirectory" if system else "GetWindowsDirectory")
    return buffer.value


def _icacls(path: str, *args: str) -> None:
    done = subprocess.run(  # noqa: S603 - a fixed system tool with our own arguments
        [
            os.path.join(_windows_folder(system=True), "icacls.exe"),
            path,
            *args,
            "/Q",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise OSError(
            f"the access list of {path} could not be changed: {done.stdout.strip()} {done.stderr.strip()}"
        )


def _grant_tree(path: str, who: str, rights: str) -> None:
    flags = "(OI)(CI)" if os.path.isdir(path) else ""
    _icacls(path, "/grant", f"{who}:{flags}({rights})")


_shared: set[str] = set()


def _share_with_containers(path: str) -> None:
    """Grant read and execute to every container, once per folder per process."""
    if path in _shared:
        return
    _grant_tree(path, ALL_APPLICATION_PACKAGES, "RX")
    _shared.add(path)


class _Process:
    """The little of ``subprocess.Popen`` a :class:`Child` uses, over a process handle."""

    def __init__(self, kernel32, process, job, pid: int):
        self._k = kernel32
        self._process = process
        self._job = job
        self.pid = pid
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self.returncode is None:
            code = wintypes.DWORD()
            if (
                self._k.GetExitCodeProcess(self._process, ctypes.byref(code))
                and code.value != _STILL_ACTIVE
            ):
                self.returncode = code.value
        return self.returncode

    def wait(self, timeout: float | None = None) -> int:
        millis = 0xFFFFFFFF if timeout is None else int(timeout * 1000)
        if self._k.WaitForSingleObject(self._process, millis) == _WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired("sandbox guest", timeout or 0)
        return self.poll() or 0

    def kill(self) -> None:
        # The job ends every process in the place, not only the first.
        self._k.TerminateJobObject(self._job, 9)

    def release(self) -> None:
        for handle in (self._process, self._job):
            self._k.CloseHandle(handle)


class AppContainer(Runtime):
    """Windows. An AppContainer with no capability, inside a job object."""

    name = "appcontainer"
    platform_prefix = "win32"
    #: What the guest may do with a mount: read and execute, never write.
    mount_rights = "RX"

    def unavailable(self) -> Refusal | None:
        if sys.platform != "win32":
            return Refusal(
                "sandbox.appcontainer_missing",
                "this machine is not Windows",
                "AppContainer is the Windows runtime",
            )
        if sys.getwindowsversion().build < 9200:
            return Refusal(
                "sandbox.appcontainer_missing",
                "this Windows has no AppContainer",
                "run on Windows 8, Server 2012 or later",
            )
        return None

    def version(self) -> str:
        v = sys.getwindowsversion()
        return f"windows-{v.major}.{v.minor}.{v.build}"

    def enforcement(self) -> str:
        return "job"

    def confine(self, policy, inner, env, place, scratch):
        # Not a command line: recorded so the profile hash changes when the confinement does.
        limits = policy.limits
        return [
            "appcontainer",
            "capabilities=none",
            "token=no-privileges",
            f"job-memory={limits.memory_mb}M",
            f"job-processes={limits.processes}",
            f"job-cpu={limits.cpu_cores}",
            "kill-on-close",
            "ui-restricted",
            *[f"mount-rx={m.name}" for m in policy.mounts],
            *inner,
        ], ()

    def _environment(self, scratch: Path) -> dict[str, str]:
        root = _windows_folder()
        return {
            "SYSTEMROOT": root,
            "WINDIR": root,
            "SYSTEMDRIVE": os.path.splitdrive(root)[0],
            "PATH": _windows_folder(system=True),
            "TEMP": str(scratch),
            "TMP": str(scratch),
            "HOME": str(scratch),
            "LANG": "C.UTF-8",
            # Windows points these at the container's own folders at start, and will not
            # start a container process without them (error 203).
            "LOCALAPPDATA": str(scratch),
            "APPDATA": str(scratch),
            "USERPROFILE": str(scratch),
        }

    def _job(self, kernel32, policy: SandboxPolicy):
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise _fail("CreateJobObject")
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = (
            _LIMIT_ACTIVE_PROCESS
            | _LIMIT_JOB_MEMORY
            | _LIMIT_DIE_ON_UNHANDLED
            | _LIMIT_KILL_ON_CLOSE
        )
        limits.BasicLimitInformation.ActiveProcessLimit = policy.limits.processes
        limits.JobMemoryLimit = policy.limits.memory_mb * 1024 * 1024
        if not kernel32.SetInformationJobObject(
            job, _JOB_EXTENDED_LIMIT, ctypes.byref(limits), ctypes.sizeof(limits)
        ):
            raise _fail("SetInformationJobObject (limits)")
        share = policy.limits.cpu_cores / max(os.cpu_count() or 1, 1)
        rate = _CpuRate(_CPU_ENABLE | _CPU_HARD_CAP, max(1, min(10000, int(share * 10000))))
        if not kernel32.SetInformationJobObject(
            job, _JOB_CPU_RATE, ctypes.byref(rate), ctypes.sizeof(rate)
        ):
            raise _fail("SetInformationJobObject (cpu)")
        ui = _UiRestrictions(_UI_ALL)
        if not kernel32.SetInformationJobObject(
            job, _JOB_UI_RESTRICTIONS, ctypes.byref(ui), ctypes.sizeof(ui)
        ):
            raise _fail("SetInformationJobObject (ui)")
        return job

    def start(self, policy: SandboxPolicy, modules: Sequence[str] = ()) -> Child:
        import msvcrt

        self.refuse_unless_startable(policy, modules)
        kernel32, userenv, advapi32 = _libraries()
        root = Path(os.path.realpath(tempfile.gettempdir()))
        place = Path(tempfile.mkdtemp(prefix=f"{PLACE_PREFIX}{os.getpid()}-", dir=root))
        scratch = place / "scratch"
        scratch.mkdir()
        profile = f"axiom.sandbox.{uuid.uuid4().hex}"
        sid = ctypes.c_void_p()
        cleanup: list = []
        started_job: list = []
        fds: list[int] = []
        try:
            result = userenv.CreateAppContainerProfile(
                profile, profile, profile, None, 0, ctypes.byref(sid)
            )
            if result != 0:
                raise OSError(f"CreateAppContainerProfile failed (0x{result & 0xFFFFFFFF:08X})")
            cleanup.append(lambda: userenv.DeleteAppContainerProfile(profile))
            cleanup.append(lambda: advapi32.FreeSid(sid))
            text = wintypes.LPWSTR()
            if not advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
                raise _fail("ConvertSidToStringSid")
            who = "*" + text.value
            kernel32.LocalFree(text)

            python = base_python()
            _share_with_containers(os.path.realpath(sys.base_prefix))
            _share_with_containers(os.path.dirname(python))
            _share_with_containers(str(GUEST_DIR))
            _grant_tree(str(scratch), who, "M")
            for mount in policy.mounts:
                source = os.path.realpath(mount.source)
                _grant_tree(source, who, self.mount_rights)
                cleanup.append(lambda s=source: _icacls(s, "/remove", who))

            to_child_r, to_child_w = os.pipe()
            from_child_r, from_child_w = os.pipe()
            fds += [to_child_r, to_child_w, from_child_r, from_child_w]
            err_fd = os.open(place / "stderr", os.O_WRONLY | os.O_CREAT | os.O_BINARY)
            fds.append(err_fd)
            inherited = [msvcrt.get_osfhandle(fd) for fd in (to_child_r, from_child_w, err_fd)]
            for handle in inherited:
                os.set_handle_inheritable(handle, True)

            command = guest_command(
                inherited[0], inherited[1], [os.path.realpath(m) for m in modules], handles=True
            )
            job = self._job(kernel32, policy)
            started_job.append(job)

            capabilities = _SecurityCapabilities(sid, None, 0, 0)
            handle_array = (wintypes.HANDLE * len(inherited))(*inherited)
            size = ctypes.c_size_t()
            kernel32.InitializeProcThreadAttributeList(None, 2, 0, ctypes.byref(size))
            attributes = ctypes.create_string_buffer(size.value)
            if not kernel32.InitializeProcThreadAttributeList(attributes, 2, 0, ctypes.byref(size)):
                raise _fail("InitializeProcThreadAttributeList")
            try:
                if not kernel32.UpdateProcThreadAttribute(
                    attributes,
                    0,
                    _ATTRIBUTE_SECURITY_CAPABILITIES,
                    ctypes.byref(capabilities),
                    ctypes.sizeof(capabilities),
                    None,
                    None,
                ):
                    raise _fail("UpdateProcThreadAttribute (container)")
                if not kernel32.UpdateProcThreadAttribute(
                    attributes,
                    0,
                    _ATTRIBUTE_HANDLE_LIST,
                    ctypes.byref(handle_array),
                    ctypes.sizeof(handle_array),
                    None,
                    None,
                ):
                    raise _fail("UpdateProcThreadAttribute (handles)")
                startup = _StartupInfoEx()
                startup.StartupInfo.cb = ctypes.sizeof(startup)
                startup.StartupInfo.dwFlags = _STARTF_USESTDHANDLES
                startup.StartupInfo.hStdOutput = inherited[2]
                startup.StartupInfo.hStdError = inherited[2]
                startup.lpAttributeList = ctypes.cast(attributes, ctypes.c_void_p)
                block = (
                    "".join(f"{k}={v}\0" for k, v in sorted(self._environment(scratch).items()))
                    + "\0"
                )
                info = _ProcessInformation()
                line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
                token = _unprivileged_token(kernel32, advapi32)
                try:
                    started = advapi32.CreateProcessAsUserW(
                        token,
                        python,
                        line,
                        None,
                        None,
                        True,
                        _EXTENDED_STARTUPINFO_PRESENT
                        | _CREATE_SUSPENDED
                        | _CREATE_UNICODE_ENVIRONMENT
                        | _CREATE_NO_WINDOW,
                        ctypes.create_unicode_buffer(block),
                        str(scratch),
                        ctypes.byref(startup),
                        ctypes.byref(info),
                    )
                    why = None if started else _fail("CreateProcessAsUser")
                finally:
                    kernel32.CloseHandle(token)
                if why is not None:
                    raise why
            finally:
                kernel32.DeleteProcThreadAttributeList(attributes)
            # Suspended until it is in the job, so nothing runs outside the limits.
            if not kernel32.AssignProcessToJobObject(job, info.hProcess):
                error = _fail("AssignProcessToJobObject")
                kernel32.TerminateProcess(info.hProcess, 9)
                raise error
            kernel32.ResumeThread(info.hThread)
            kernel32.CloseHandle(info.hThread)
        except BaseException:
            for handle in started_job:
                kernel32.CloseHandle(handle)
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            for undo in reversed(cleanup):
                try:
                    undo()
                except OSError:
                    pass
            shutil.rmtree(place, ignore_errors=True)
            raise
        for fd in (to_child_r, from_child_w, err_fd):
            os.close(fd)
        import msvcrt as _m

        for fd in (from_child_r, to_child_w):
            _m.setmode(fd, os.O_BINARY)
        proc = _Process(kernel32, info.hProcess, job, info.dwProcessId)

        def on_close() -> None:
            proc.release()
            for undo in reversed(cleanup):
                try:
                    undo()
                except OSError:
                    pass

        return Child(
            proc=proc,
            read_fd=from_child_r,
            write_fd=to_child_w,
            place=place,
            scratch=scratch,
            runtime=self.name,
            enforcement=self.enforcement(),
            on_close=on_close,
        )
