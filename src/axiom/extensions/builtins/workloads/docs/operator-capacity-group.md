# The capacity group: one step, once, by an operator

On a Linux node whose container engine runs natively with cgroup v2, all hosted work runs
inside one parent group, so the kernel holds the cap however many runs there are (ADR-297 D6).
The `workloads` extension never creates that group and never needs root. An operator creates
it once. Until it exists with limits no looser than the declared cap, the container backend
refuses to start and says "the capacity group is not set up".

This note has not yet been exercised on a node. Check each step on the first one.

## Which form

`docker info --format '{{.CgroupDriver}} {{.CgroupVersion}}'` prints the driver and version.
Version must be `2`. A desktop engine, a rootless engine or cgroup v1 uses the accounting cap
instead and needs none of this.

Replace `CORES` and `MEMORY_MB` with the declared cap. With no declared cap the default is a
third of the cores and a fifth of the memory.

## Driver `systemd`

As root, create `/etc/systemd/system/axiom-workloads.slice`:

```ini
[Unit]
Description=All hosted work, under one cap

[Slice]
CPUQuota=<CORES x 100>%
MemoryMax=<MEMORY_MB>M
MemorySwapMax=0
CPUWeight=1
```

Then:

```sh
systemctl daemon-reload
systemctl start axiom-workloads.slice
```

It survives a restart of the machine. The backend passes `axiom-workloads.slice` as the
parent of every run.

## Driver `cgroupfs`

As root:

```sh
mkdir -p /sys/fs/cgroup/axiom-workloads
echo '+cpu +memory +pids' > /sys/fs/cgroup/cgroup.subtree_control
echo '<CORES x 100000> 100000' > /sys/fs/cgroup/axiom-workloads/cpu.max
echo '<MEMORY_MB x 1048576>' > /sys/fs/cgroup/axiom-workloads/memory.max
echo 0 > /sys/fs/cgroup/axiom-workloads/memory.swap.max
```

This does not survive a restart of the machine; put it in the node's own start-up.

## Check

```sh
cat /sys/fs/cgroup/axiom-workloads*/cpu.max /sys/fs/cgroup/axiom-workloads*/memory.max
```

Both must show numbers, not `max`. The backend reads the same two files, without root. Then
run the conformance probe on the node; capacity stays off until it passes.

## Changing the cap

Change the group first, then the declared cap. A group looser than the declared cap is
refused; a tighter one is accepted.
