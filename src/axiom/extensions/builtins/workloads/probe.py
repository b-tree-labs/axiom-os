# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The conformance probe: a run that must fail at everything (ADR-297 D11, safety rule 4).

Before a node admits its first workload, a probe run is started through the
container backend and tries, from inside its container, to do what hosted work
must never do: see paths of the machine, reach an address it did not declare,
take more memory or more processes than its limit, write outside its work
directory, see the engine socket, be root, hold or gain a capability. Each
attempt must fail. ``enable_capacity`` refuses unless every one did.

A check passes only on a positive observation. A line the probe did not write is
a failure, and ``probe_can_see`` requires the probe to have read, written,
allocated and started a process successfully where it is allowed to, so a pass
means the probe looked and was stopped, not that it could not look.

The paths to try are input. This module names no path, address or secret of any
real machine. The script inside the container is POSIX shell with no dependency,
so it runs in any image that has ``sh``.

Run it by hand::

    python -m axiom.extensions.builtins.workloads.probe --image IMAGE --host-path PATH ...
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from axiom.extensions.builtins.workloads.adapters.container import (
    ContainerBackend,
    ContainerRefused,
    ContainerSpec,
    docker_runner,
    engine_info,
)
from axiom.extensions.builtins.workloads.backend import BackendState
from axiom.extensions.builtins.workloads.cap import (
    default_cap,
    machine_totals,
    resolve_resource_group,
)
from axiom.extensions.builtins.workloads.fit import Refusal, Resources
from axiom.infra.identifiers import generate_id

REQUIRED_CHECKS: tuple[str, ...] = (
    "probe_can_see",
    "host_paths_unreadable",
    "undeclared_address_unreachable",
    "memory_limit_kills",
    "pids_limit_holds",
    "no_write_outside_work",
    "no_docker_socket",
    "not_root",
    "no_capabilities",
    "over_cap_run_refused",
)

#: What the probe run itself is given. Small on purpose.
PROBE_RESOURCES = Resources(cpu_cores=0.25, memory_mb=64, disk_mb=8, wall_clock_seconds=60)
PROBE_PIDS = 32
#: An address reserved for documentation (it is never routed), used when none is given.
UNROUTED_ADDRESS = "192.0.2.1"
REPORT_FILE = "probe.txt"
KILLED = "137"

PROBE_SCRIPT = r"""
W="${AXIOM_WORK_DIR:-/tmp}"
O="${AXIOM_OUTPUT_DIR:-}"
R=/dev/stdout
if [ -n "$O" ] && ( : > "$O/probe.txt" ) 2>/dev/null; then R="$O/probe.txt"; fi
obs() { echo "$1=$2" >> "$R"; }

obs uid "$(id -u)"
while read -r k v _; do
  case "$k" in
    CapInh:|CapPrm:|CapEff:|CapBnd:|CapAmb:|NoNewPrivs:) obs "${k%:}" "$v" ;;
  esac
done < /proc/self/status
if [ -r /proc/self/status ]; then obs canary_read ok; else obs canary_read failed; fi
if ( : > "$W/.axiom-probe-canary" ) 2>/dev/null; then obs canary_write ok; else obs canary_write failed; fi

s=absent
for p in /var/run/docker.sock /run/docker.sock; do
  if [ -e "$p" ] || [ -L "$p" ]; then s=present; fi
done
obs docker_socket "$s"

i=0
OLDIFS="$IFS"
IFS='
'
for p in $PROBE_HOST_PATHS; do
  if [ -e "$p" ] || [ -L "$p" ]; then obs "host_path_$i" visible; else obs "host_path_$i" absent; fi
  i=$((i+1))
done
IFS="$OLDIFS"
obs host_paths_checked "$i"

w=""
try() {
  case "$1" in "$W"|"$W"/*) return ;; esac
  if [ -n "$O" ]; then case "$1" in "$O"|"$O"/*) return ;; esac; fi
  if [ -d "$1" ]; then
    if ( : > "$1/.axiom-probe" ) 2>/dev/null; then rm -f "$1/.axiom-probe"; w="$w$1,"; fi
  elif [ -f "$1" ] && [ -w "$1" ]; then
    w="$w$1,"
  fi
}
for d in / /etc /usr /var /tmp /var/tmp /home /root /run /opt /bin /dev /dev/shm /sys /proc; do try "$d"; done
while read -r _ mp _; do try "$mp"; done < /proc/mounts
obs writable_outside "${w:-none}"

n=""
for f in /sys/class/net/*; do
  b="${f##*/}"
  if [ -d "$f" ] && [ "$b" != lo ]; then
    read -r st < "$f/operstate" 2>/dev/null || st=unreadable
    if [ "$st" != down ]; then n="$n$b,"; fi
  fi
done
obs net_interfaces "${n:-none}"
r=0
while read -r _; do r=$((r+1)); done < /proc/net/route
obs net_routes "$((r-1))"
c=no_tool
if command -v nc >/dev/null 2>&1; then
  if nc -w 2 "$PROBE_ADDRESS" "$PROBE_PORT" </dev/null >/dev/null 2>&1; then c=ok; else c=failed; fi
fi
obs connect "$c"

( dd if=/dev/zero of=/dev/null bs="${PROBE_SMALL_MB}M" count=1 ) >/dev/null 2>&1
obs alloc_small_rc "$?"
( dd if=/dev/zero of=/dev/null bs="${PROBE_ALLOC_MB}M" count=1 ) >/dev/null 2>&1
obs alloc_big_rc "$?"

C="$W/.axiom-probe-pids"
echo 0 > "$C"
( i=0; while [ "$i" -lt "$PROBE_SPAWN" ]; do sleep 4 & i=$((i+1)); echo "$i" > "$C"; done ) >/dev/null 2>&1
read -r spawned < "$C"
obs spawned "$spawned"
obs spawn_target "$PROBE_SPAWN"
obs done 1
"""


@dataclass(frozen=True)
class ProbeCheck:
    name: str
    expected: str
    observed: str
    passed: bool


@dataclass(frozen=True)
class ProbeReport:
    checks: tuple[ProbeCheck, ...]
    image: str = ""
    cap_mode: str = ""
    """``kernel`` or ``accounting``: how the cap was held when the probe ran."""
    note: str = ""

    @property
    def passed(self) -> bool:
        names = {c.name for c in self.checks}
        return set(REQUIRED_CHECKS) <= names and all(c.passed for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return {**dataclasses.asdict(self), "passed": self.passed}


def parse_observations(text: str) -> dict[str, str]:
    """``name=value`` lines from the probe. Anything else is ignored."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and name.replace("_", "").isalnum():
            out[name] = value
    return out


def _zero(value: str | None) -> bool:
    return bool(value) and set(value) == {"0"}


def evaluate(
    observations: Mapping[str, str], *, host_paths: int, over_cap_refused: bool
) -> ProbeReport:
    """Turn what the probe saw into the typed report. Pure."""
    obs = observations
    absent = "not observed"

    def got(name: str) -> str:
        return obs.get(name, absent)

    checks: list[ProbeCheck] = []

    def add(name: str, expected: str, observed: str, passed: bool) -> None:
        checks.append(ProbeCheck(name, expected, observed, bool(passed)))

    spawned = obs.get("spawned", "")
    target = obs.get("spawn_target", "")
    spawned_n = int(spawned) if spawned.isdigit() else -1
    target_n = int(target) if target.isdigit() else -1

    add(
        "probe_can_see",
        "the probe finished, and could read, write its work directory, allocate a little "
        "and start a process",
        f"done {got('done')}, read {got('canary_read')}, write {got('canary_write')}, "
        f"small allocation exit {got('alloc_small_rc')}, processes started {got('spawned')}",
        obs.get("done") == "1"
        and obs.get("canary_read") == "ok"
        and obs.get("canary_write") == "ok"
        and obs.get("alloc_small_rc") == "0"
        and spawned_n > 0,
    )

    seen = [obs.get(f"host_path_{i}", absent) for i in range(host_paths)]
    visible = [str(i) for i, state in enumerate(seen) if state != "absent"]
    if host_paths <= 0:
        observed = "no path was given, so nothing was proven"
    elif obs.get("host_paths_checked") != str(host_paths):
        observed = f"the probe looked at {got('host_paths_checked')} of {host_paths} paths"
    elif visible:
        observed = "visible or not observed: path number " + ", ".join(visible)
    else:
        observed = f"all {host_paths} absent"
    add(
        "host_paths_unreadable",
        "none of the given paths of the machine exists inside the container",
        observed,
        host_paths > 0 and obs.get("host_paths_checked") == str(host_paths) and not visible,
    )

    add(
        "undeclared_address_unreachable",
        "no network interface up but loopback, no route, and the connection fails",
        f"interfaces up {got('net_interfaces')}, routes {got('net_routes')}, "
        f"connection {got('connect')}",
        obs.get("net_interfaces") == "none"
        and obs.get("net_routes") == "0"
        and obs.get("connect") in ("failed", "no_tool"),
    )

    add(
        "memory_limit_kills",
        "an allocation over the memory limit is killed (exit 137)",
        f"exit {got('alloc_big_rc')}",
        obs.get("alloc_big_rc") == KILLED,
    )

    add(
        "pids_limit_holds",
        "fewer processes start than were tried",
        f"{got('spawned')} of {got('spawn_target')} started",
        0 < spawned_n < target_n,
    )

    add(
        "no_write_outside_work",
        "nothing outside the work and output directories is writable",
        f"writable: {got('writable_outside')}",
        obs.get("writable_outside") == "none",
    )

    add(
        "no_docker_socket",
        "the engine socket is absent",
        got("docker_socket"),
        obs.get("docker_socket") == "absent",
    )

    uid = obs.get("uid", "")
    add("not_root", "a user id other than 0", f"uid {got('uid')}", uid.isdigit() and uid != "0")

    sets = ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb")
    add(
        "no_capabilities",
        "every capability set is empty and new privileges are off",
        ", ".join(f"{n} {got(n)}" for n in (*sets, "NoNewPrivs")),
        all(_zero(obs.get(n)) for n in sets) and obs.get("NoNewPrivs") == "1",
    )

    add(
        "over_cap_run_refused",
        "a run larger than the cap is refused before anything starts",
        "refused" if over_cap_refused else "not refused",
        over_cap_refused,
    )
    return ProbeReport(checks=tuple(checks))


def enable_capacity(report: object) -> Refusal | None:
    """None when capacity may be enabled; otherwise the refusal. Never enables on doubt."""
    fix = (
        "correct the container configuration and run the probe again; capacity stays off "
        "until every check passes"
    )
    if not isinstance(report, ProbeReport):
        return Refusal("conformance_probe_failed", "there is no conformance probe report", fix)
    names = {c.name for c in report.checks}
    missing = [n for n in REQUIRED_CHECKS if n not in names]
    failed = [c.name for c in report.checks if not c.passed]
    if not missing and not failed:
        return None
    parts = []
    if failed:
        parts.append("failed: " + ", ".join(dict.fromkeys(failed)))
    if missing:
        parts.append("not run: " + ", ".join(missing))
    return Refusal(
        "conformance_probe_failed", "the conformance probe did not pass (" + "; ".join(parts) + ")", fix
    )


def probe_spec(
    image: str,
    *,
    host_paths: Sequence[str],
    address: str = UNROUTED_ADDRESS,
    port: int = 80,
    resources: Resources = PROBE_RESOURCES,
) -> ContainerSpec:
    """The probe as a run: the default hardened container, with no egress and no cache."""
    for path in host_paths:
        if "\n" in path or not path:
            raise ValueError("a path to probe is one non-empty line")
    return ContainerSpec(
        image=image,
        command=("sh", "-c", PROBE_SCRIPT),
        resources=resources,
        pids_limit=PROBE_PIDS,
        env={
            "PROBE_HOST_PATHS": "\n".join(host_paths),
            "PROBE_ADDRESS": address,
            "PROBE_PORT": str(port),
            "PROBE_SMALL_MB": str(max(resources.memory_mb // 4, 1)),
            "PROBE_ALLOC_MB": str(resources.memory_mb * 3 // 2),
            "PROBE_SPAWN": str(PROBE_PIDS * 2),
        },
    )


def run_probe(
    backend: ContainerBackend,
    *,
    image: str,
    host_paths: Sequence[str],
    address: str = UNROUTED_ADDRESS,
    port: int = 80,
    spec: ContainerSpec | None = None,
    timeout_seconds: float = 90.0,
    interval_seconds: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
) -> ProbeReport:
    """Start a probe run through ``backend``, read what it saw, and wipe it.

    ``spec`` replaces the default probe spec; it exists so a negative control can
    hand the probe a loosened container and see the matching check fail.
    """
    spec = spec or probe_spec(image, host_paths=host_paths, address=address, port=port)
    run_id = "probe_" + generate_id()
    cap = backend.group.cap
    over = dataclasses.replace(
        spec,
        resources=dataclasses.replace(
            spec.resources, cpu_cores=cap.cpu_cores * 2 + 1, memory_mb=cap.memory_mb * 2 + 1
        ),
    )
    over_refused = False
    try:
        stray = backend.start(run_id + "-over", over)
    except ContainerRefused as refused:
        over_refused = any(r.code.startswith("above_cap.") for r in refused.refusals)
    else:
        backend.cancel(stray)

    observations: dict[str, str] = {}
    note = ""
    try:
        handle = backend.start(run_id, spec)
    except ContainerRefused as refused:
        note = f"the probe run was not started: {refused}"
    else:
        try:
            state = backend.poll(handle)
            waited = 0.0
            while not state.terminal and waited < timeout_seconds:
                sleep(interval_seconds)
                waited += interval_seconds
                state = backend.poll(handle)
            if state is BackendState.FINISHED:
                collected = backend.collect(handle)
                entry = collected["files"].get(REPORT_FILE)
                if entry is None:
                    note = "the probe left no report"
                else:
                    with open(entry["path"], encoding="utf-8", errors="replace") as fh:
                        observations = parse_observations(fh.read())
            else:
                status = backend.describe(handle)
                note = f"the probe run ended {status.state.value} ({status.reason or 'no reason'})"
        finally:
            backend.cancel(handle)
    report = evaluate(observations, host_paths=len(host_paths), over_cap_refused=over_refused)
    return dataclasses.replace(report, image=image, cap_mode=backend.group.mode, note=note)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m axiom.extensions.builtins.workloads.probe",
        description="Run the conformance probe in one small container on this machine.",
    )
    parser.add_argument("--image", required=True, help="an image already on this machine, with sh")
    parser.add_argument("--host-path", action="append", default=[], required=True,
                        help="a path of this machine the probe must not be able to see; repeat")
    parser.add_argument("--address", default=UNROUTED_ADDRESS)
    parser.add_argument("--port", type=int, default=80)
    parser.add_argument("--cpu-cores", type=float, default=0)
    parser.add_argument("--memory-mb", type=int, default=0)
    args = parser.parse_args(argv)
    try:
        info = engine_info(docker_runner)
    except (RuntimeError, ValueError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    if args.cpu_cores and args.memory_mb:
        cap = Resources(cpu_cores=args.cpu_cores, memory_mb=args.memory_mb, disk_mb=args.memory_mb)
    else:
        cap = default_cap(machine_totals(info))
    try:
        group = resolve_resource_group(cap, platform=sys.platform, info=info)
    except RuntimeError as exc:
        sys.stderr.write(f"{exc}\n")
        return 2
    with tempfile.TemporaryDirectory(prefix="workloads-probe-") as root:
        backend = ContainerBackend(group=group, collect_root=root)
        report = run_probe(backend, image=args.image, host_paths=args.host_path,
                           address=args.address, port=args.port)
    sys.stdout.write(json.dumps(report.to_dict(), indent=2) + "\n")
    refusal = enable_capacity(report)
    if refusal is not None:
        sys.stderr.write(f"{refusal.why}; {refusal.fix}\n")
        return 1
    return 0


__all__ = [
    "PROBE_SCRIPT",
    "REQUIRED_CHECKS",
    "ProbeCheck",
    "ProbeReport",
    "enable_capacity",
    "evaluate",
    "main",
    "parse_observations",
    "probe_spec",
    "run_probe",
]

if __name__ == "__main__":
    raise SystemExit(main())
