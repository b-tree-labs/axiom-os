# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What a workload needs, what an execution target records, and whether one fits the other.

ADR-297 D4. Both sides are stated in the same terms, so fitting is a comparison
of like with like and every refusal can name the limit and the fix. An
``ExecutionTarget`` here has the shape of the registry's execution-target
record (ADR-294 D1) plus the resource fields ADR-297 adds; until that registry
exists a later slice keeps a small table of these inside this extension.

Every number is a declared limit, with its unit in the field name. Nothing here
is measured, and nothing here asks whether a target has room right now: that is
the node steward's answer at admission, from vitals.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, fields
from enum import Enum

from axiom.governance.classification import Classification, classification_lte


class Reach(str, Enum):
    """How far something resolves, narrowest first (ADR-294 D1)."""

    NODE = "node"
    ENCLOSURE = "enclosure"
    SITE = "site"
    OUTSIDE = "outside"

    @property
    def width(self) -> int:
        return _REACH_WIDTH[self]


_REACH_WIDTH = {reach: i for i, reach in enumerate(Reach)}


REACH_VERIFIED = "verified"
REACH_STATES = (REACH_VERIFIED, "unverified", "stale")


class Isolation(str, Enum):
    PROCESS = "process"
    CONTAINER = "container"
    VM = "vm"


class Placement(str, Enum):
    LOCAL = "local"
    SITE = "site"
    HOSTED = "hosted"
    PEER = "peer"


@dataclass(frozen=True)
class Resources:
    """Declared limits. Zero means none: a target with ``gpu_count = 0`` has no gpu."""

    cpu_cores: float = 0
    memory_mb: int = 0
    disk_mb: int = 0
    wall_clock_seconds: int = 0
    gpu_count: int = 0
    compute_hours: float = 0
    """Hours drawn from an allocation on a shared queue."""

    def __post_init__(self) -> None:
        for f in fields(self):
            if getattr(self, f.name) < 0:
                raise ValueError(f"{f.name} is a limit and cannot be negative")


@dataclass(frozen=True)
class Egress:
    """One address something may reach, and what for."""

    address: str
    purpose: str

    def __post_init__(self) -> None:
        if not self.address:
            raise ValueError("an egress entry names its address")
        if not self.purpose:
            raise ValueError("an egress entry states its purpose")


@dataclass(frozen=True)
class Needs:
    """What a workload states about itself."""

    kind: str
    classification: Classification
    reach: Reach
    """How far the workload's content may travel."""
    resources: Resources
    isolation: Isolation
    controlled_code: bool = False
    """Whether the code it runs is a controlled code (ADR-175)."""
    egress: tuple[Egress, ...] = ()
    data_readable: tuple[str, ...] = ()
    """What it may read. Nothing, unless it says so."""


@dataclass(frozen=True)
class ExecutionTarget:
    """Somewhere work can be placed: a node's capacity, a queue, a machine class."""

    id: str
    placement: Placement
    kinds: tuple[str, ...]
    """The workload kinds it accepts."""
    classification: Classification
    """Its ceiling."""
    reach: Reach
    """Its verified reach class."""
    resources: Resources
    """The most one workload may ask of it."""
    cap: Resources
    """The most all hosted work together may take of it. Its wall clock is not read."""
    isolation: tuple[Isolation, ...]
    """The isolation forms it has."""
    requires_controlled_execution: bool = False
    egress: tuple[Egress, ...] = ()
    """The addresses it lets a workload reach, each for one purpose."""
    data_readable: tuple[str, ...] = ()
    """What it lets a workload read. Nothing, unless it says so."""
    pool: str = ""
    """The pool it belongs to. Intake matches an offer only to targets of the offer's pool."""
    reach_state: str = "verified"
    """``verified``, ``unverified`` or ``stale``: whether ``reach`` was measured, and recently.
    Reach is derived, never declared (ADR-294 D6); anything not verified reads as ``outside``."""
    windows: tuple[str, ...] = ()
    """The times it takes work, when it declares any. Carried, not yet read."""
    queue: str = ""
    allocation: str = ""
    """For a scheduler executor: the queue it submits to and the allocation it draws on."""
    authorized_persons_ref: str = ""
    """Where its run list is kept. Nothing resolves it yet."""

    @property
    def effective_reach(self) -> Reach:
        """The reach matching acts on: the measured class when verified, otherwise the widest."""
        return self.reach if self.reach_state == REACH_VERIFIED else Reach.OUTSIDE


@dataclass(frozen=True)
class Refusal:
    """One reason something does not fit: a code for machines, a reason and a fix for people."""

    code: str
    why: str
    fix: str
    target_id: str = ""

    def to_unmet(self) -> dict[str, str]:
        """The ``unmet`` shape a refused call carries (ADR-185)."""
        return {"id": self.code, "why": self.why, "fix": self.fix}


@dataclass(frozen=True)
class Fit:
    """Whether one workload fits one target: no refusals, or every one of them."""

    target_id: str
    refusals: tuple[Refusal, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.refusals


@dataclass(frozen=True)
class Match:
    """The strict lookup's answer: exactly one target, or a refusal."""

    target: ExecutionTarget | None = None
    code: str = ""
    why: str = ""
    fix: str = ""
    refusals: tuple[Refusal, ...] = ()
    """Why each target that did not fit was dropped."""
    receipt: str = ""
    """The receipt of the lookup that decided, when a registry made the choice."""

    @property
    def ok(self) -> bool:
        return self.target is not None


#: Wall clock limits one workload. It is not a quantity hosted work shares, so the cap
#: does not carry it.
_NOT_CAPPED = frozenset({"wall_clock_seconds"})

_UNITS = {
    "cpu_cores": "cpu cores",
    "memory_mb": "MB of memory",
    "disk_mb": "MB of disk",
    "wall_clock_seconds": "seconds of wall clock",
    "gpu_count": "gpus",
    "compute_hours": "compute hours",
}


def fits(needs: Needs, target: ExecutionTarget) -> Fit:
    """Check ``needs`` against every limit of ``target``. Every limit is checked, not only the first."""
    out: list[Refusal] = []

    def refuse(code: str, why: str, fix: str) -> None:
        out.append(Refusal(code=code, why=why, fix=fix, target_id=target.id))

    if needs.kind not in target.kinds:
        refuse(
            "kind_not_accepted",
            f"{target.id} does not accept the kind {needs.kind}; it accepts "
            f"{', '.join(target.kinds) or 'no kinds'}",
            f"offer it to a target that accepts {needs.kind}, or declare the kind on this target",
        )
    if not classification_lte(needs.classification, target.classification):
        refuse(
            "above_classification_ceiling",
            f"the workload is {needs.classification.value} and the ceiling of {target.id} "
            f"is {target.classification.value}",
            f"place it on a target whose ceiling is {needs.classification.value} or higher",
        )
    if needs.controlled_code and not target.requires_controlled_execution:
        refuse(
            "controlled_code_needs_controlled_execution",
            f"the workload runs a controlled code and {target.id} does not require controlled execution",
            "place it on a target that requires controlled execution, through its authorized person",
        )
    if target.effective_reach.width > needs.reach.width:
        reaches = (
            f"reaches {target.reach.value}"
            if target.reach_state == REACH_VERIFIED
            else f"has a reach that is {target.reach_state}, which reads as {Reach.OUTSIDE.value},"
        )
        refuse(
            "reach_wider_than_allowed",
            f"{target.id} {reaches} and the workload's content may travel "
            f"no further than {needs.reach.value}",
            f"place it on a target whose verified reach is {needs.reach.value} or narrower",
        )
    if needs.isolation not in target.isolation:
        have = ", ".join(i.value for i in target.isolation) or "none"
        refuse(
            "isolation_not_available",
            f"the workload needs {needs.isolation.value} isolation and {target.id} has {have}",
            f"place it on a target that has {needs.isolation.value} isolation",
        )
    for f in fields(Resources):
        want = getattr(needs.resources, f.name)
        ceiling = getattr(target.resources, f.name)
        cap = getattr(target.cap, f.name)
        unit = _UNITS[f.name]
        if want > ceiling:
            refuse(
                f"above_ceiling.{f.name}",
                f"the workload asks for {want:g} {unit} and {target.id} gives one workload "
                f"at most {ceiling:g}",
                f"ask for {ceiling:g} {unit} or fewer, or place it on a larger target",
            )
        if f.name not in _NOT_CAPPED and want > cap:
            refuse(
                f"above_cap.{f.name}",
                f"the workload asks for {want:g} {unit} and the cap on all hosted work at "
                f"{target.id} is {cap:g}",
                f"ask for {cap:g} {unit} or fewer, or place it on a target with a larger cap",
            )
    blocked = [e for e in needs.egress if e not in target.egress]
    if blocked:
        listed = "; ".join(f"{e.address} ({e.purpose})" for e in blocked)
        refuse(
            "egress_not_allowed",
            f"{target.id} does not allow the workload to reach: {listed}",
            "remove the address from the workload, or declare it with that purpose on the target",
        )
    unreadable = [d for d in needs.data_readable if d not in target.data_readable]
    if unreadable:
        refuse(
            "data_not_readable",
            f"{target.id} does not let a workload read: {', '.join(unreadable)}",
            "remove the data from what the workload reads, or declare it readable on the target",
        )
    return Fit(target_id=target.id, refusals=tuple(out))


#: Local before site before hosted before peer (ADR-297 D4).
_PLACEMENT_ORDER = {placement: i for i, placement in enumerate(Placement)}


def _rank(target: ExecutionTarget, free: Mapping[str, float] | None = None) -> tuple[int, int, float]:
    """Narrowest reach, then local over site over hosted over peer, then the most free capacity."""
    room = float(free.get(target.id, 0.0)) if free else 0.0
    return (target.effective_reach.width, _PLACEMENT_ORDER[target.placement], -room)


def match(
    needs: Needs,
    targets: Iterable[ExecutionTarget],
    *,
    free: Mapping[str, float] | None = None,
) -> Match:
    """The strict policy: exactly one best target, or a refusal. Never a silent fallback.

    Targets that do not fit are dropped with their reasons. Of those that fit,
    the best has the narrowest reach; then a local placement is preferred over
    site, hosted and peer in that order; then the target with the most free
    capacity under its cap, when ``free`` gives each target's free share (the
    caller measures it; nothing here reads a node). A tie these do not break is
    a refusal that names the tied targets, because choosing between them would
    be a guess.
    """
    candidates = list(targets)
    if not candidates:
        return Match(
            code="no_target",
            why="there is no execution target to place the workload on",
            fix="declare a target: a node that lends capacity, or a queue a node can reach",
        )
    fitting: list[ExecutionTarget] = []
    dropped: list[Refusal] = []
    for target in candidates:
        fit = fits(needs, target)
        if fit.ok:
            fitting.append(target)
        else:
            dropped.extend(fit.refusals)
    if not fitting:
        return Match(
            code="no_target_fits",
            why=f"none of the {len(candidates)} execution targets fits the workload",
            fix="see each target's refusal for the limit it is over and how to get under it",
            refusals=tuple(dropped),
        )
    best = min(_rank(t, free) for t in fitting)
    winners = [t for t in fitting if _rank(t, free) == best]
    if len(winners) > 1:
        return Match(
            code="no_single_best_target",
            why="more than one target fits equally well: " + ", ".join(t.id for t in winners),
            fix="narrow the kinds one of them accepts, or state the workload's needs so that "
            "one target is the best fit",
            refusals=tuple(dropped),
        )
    return Match(target=winners[0], refusals=())


__all__ = [
    "Egress",
    "ExecutionTarget",
    "Fit",
    "Isolation",
    "Match",
    "Needs",
    "REACH_STATES",
    "Placement",
    "Reach",
    "Refusal",
    "Resources",
    "fits",
    "match",
]
