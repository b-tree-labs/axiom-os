# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The system-call filter the Linux process tier runs under (ADR-20261207-1637 D2).

A classic BPF program, in the form ``bwrap --seccomp`` reads: the calls a guest has no
use for and a kernel has had bugs behind are answered with EPERM, a call made under
another architecture's numbering kills the process, and everything else is allowed.
It is a second layer; the namespaces are the first. The probe checks, from inside,
that calls on this list are refused.

Built here with no library so the node needs none. An architecture with no table has
no filter, and the runtime is then refused rather than run without one.
"""

from __future__ import annotations

import errno
import platform
import struct

_ALLOW = 0x7FFF0000
_ERRNO = 0x00050000
_KILL_PROCESS = 0x80000000
_LD_ABS = 0x20
_JEQ = 0x15
_JGE = 0x35
_RET = 0x06
_OFFSET_NR = 0
_OFFSET_ARCH = 4

#: Numbers shared by every architecture (calls added since Linux 5.1).
_COMMON = {
    "io_uring_setup": 425,
    "io_uring_enter": 426,
    "io_uring_register": 427,
    "open_tree": 428,
    "move_mount": 429,
    "fsopen": 430,
    "fsconfig": 431,
    "fsmount": 432,
    "fspick": 433,
    "process_madvise": 440,
    "mount_setattr": 442,
}

_TABLES: dict[str, tuple[int, dict[str, int]]] = {
    "x86_64": (
        0xC000003E,
        {
            "ptrace": 101,
            "mount": 165,
            "umount2": 166,
            "pivot_root": 155,
            "chroot": 161,
            "unshare": 272,
            "setns": 308,
            "bpf": 321,
            "keyctl": 250,
            "add_key": 248,
            "request_key": 249,
            "perf_event_open": 298,
            "userfaultfd": 323,
            "kexec_load": 246,
            "kexec_file_load": 320,
            "init_module": 175,
            "finit_module": 313,
            "delete_module": 176,
            "reboot": 169,
            "swapon": 167,
            "swapoff": 168,
            "process_vm_readv": 310,
            "process_vm_writev": 311,
            "open_by_handle_at": 304,
            "name_to_handle_at": 303,
            "acct": 163,
            "settimeofday": 164,
            "clock_settime": 227,
            "clock_adjtime": 305,
            "adjtimex": 159,
            "personality": 135,
            "quotactl": 179,
            "kcmp": 312,
            "vhangup": 153,
            "iopl": 172,
            "ioperm": 173,
        },
    ),
    "aarch64": (
        0xC00000B7,
        {
            "ptrace": 117,
            "mount": 40,
            "umount2": 39,
            "pivot_root": 41,
            "chroot": 51,
            "unshare": 97,
            "setns": 268,
            "bpf": 280,
            "keyctl": 219,
            "add_key": 217,
            "request_key": 218,
            "perf_event_open": 241,
            "userfaultfd": 282,
            "kexec_load": 104,
            "kexec_file_load": 294,
            "init_module": 105,
            "finit_module": 273,
            "delete_module": 106,
            "reboot": 142,
            "swapon": 224,
            "swapoff": 225,
            "process_vm_readv": 270,
            "process_vm_writev": 271,
            "open_by_handle_at": 265,
            "name_to_handle_at": 264,
            "acct": 89,
            "settimeofday": 170,
            "clock_settime": 112,
            "clock_adjtime": 266,
            "adjtimex": 171,
            "personality": 92,
            "quotactl": 60,
            "kcmp": 272,
            "vhangup": 58,
        },
    ),
}
_ALIASES = {"amd64": "x86_64", "arm64": "aarch64"}
#: On x86-64 a call numbered at or above this uses the x32 numbering.
_X32_BIT = 0x40000000


def denied_calls(machine: str | None = None) -> dict[str, int] | None:
    """The calls refused on ``machine`` by name and number, or None with no table."""
    name = (machine or platform.machine()).lower()
    table = _TABLES.get(_ALIASES.get(name, name))
    if table is None:
        return None
    return {**table[1], **_COMMON}


def build_filter(machine: str | None = None) -> bytes | None:
    """The filter for ``machine`` as the kernel's ``sock_filter`` array, or None."""
    name = (machine or platform.machine()).lower()
    name = _ALIASES.get(name, name)
    table = _TABLES.get(name)
    if table is None:
        return None
    arch, _ = table
    numbers = sorted(set(denied_calls(name).values()))

    def ins(code: int, jt: int, jf: int, k: int) -> bytes:
        return struct.pack("<HBBI", code, jt, jf, k)

    program = [
        ins(_LD_ABS, 0, 0, _OFFSET_ARCH),
        ins(_JEQ, 1, 0, arch),
        ins(_RET, 0, 0, _KILL_PROCESS),
        ins(_LD_ABS, 0, 0, _OFFSET_NR),
    ]
    if name == "x86_64":
        program += [ins(_JGE, 0, 1, _X32_BIT), ins(_RET, 0, 0, _KILL_PROCESS)]
    # Each test jumps to the shared "refuse" return at the end, or falls to the next.
    for index, number in enumerate(numbers):
        to_refuse = len(numbers) - index
        program.append(ins(_JEQ, to_refuse, 0, number))
    program.append(ins(_RET, 0, 0, _ALLOW))
    program.append(ins(_RET, 0, 0, _ERRNO | errno.EPERM))
    return b"".join(program)


__all__ = ["build_filter", "denied_calls"]
