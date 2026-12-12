# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Shared values for the slice A1 tests. Nothing here touches a node, a database or a network."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from axiom.agents.runs import RunManager
from axiom.extensions.builtins.agents.a2a.gate import Decision
from axiom.extensions.builtins.agents.a2a.vocabulary import WorkOffer, parse_principal
from axiom.extensions.builtins.workloads import (
    Afford,
    ExecutionTarget,
    InMemoryWorkloadStore,
    Isolation,
    Needs,
    OfferEnvelope,
    Placement,
    Reach,
    Resources,
    admit_offer,
    run_factory,
    within_cap,
)
from axiom.governance.classification import Classification

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
HERE = "nodea"
OWNER = parse_principal("@pat:example-org")
STEWARD = "@rivet:example-org"

PERMIT = Decision(True, "permit", "test permit", "r-permit")
DENY = Decision(False, "deny", "test deny", "r-deny")
HOLD = Decision(False, "propose_to_human", "test hold", "r-hold")

BUILD_INPUTS: dict[str, Any] = {
    "repository": "example-org/app",
    "repository_private": True,
    "run_id": "9001",
    "job_id": "77001",
    "job": "unit tests",
    "head_sha": "0123456789abcdef0123456789abcdef01234567",
    "head_repository": "example-org/app",
    "fork": False,
    "labels": ["self-hosted", "linux"],
}


def permit(actor: str, intent: str, resource: str) -> Decision:
    return PERMIT


def deny(actor: str, intent: str, resource: str) -> Decision:
    return DENY


def hold(actor: str, intent: str, resource: str) -> Decision:
    return HOLD


def room(ask: Any) -> Afford:
    return Afford.yes()


def needs(**kw: Any) -> Needs:
    args: dict[str, Any] = dict(
        kind="build.job",
        classification=Classification.INTERNAL,
        reach=Reach.NODE,
        resources=Resources(cpu_cores=2, memory_mb=4096, disk_mb=10_000, wall_clock_seconds=600),
        isolation=Isolation.CONTAINER,
    )
    args.update(kw)
    return Needs(**args)


def target(id: str = "node-a", **kw: Any) -> ExecutionTarget:
    args: dict[str, Any] = dict(
        id=id,
        placement=Placement.LOCAL,
        kinds=("build.job",),
        classification=Classification.INTERNAL,
        reach=Reach.NODE,
        resources=Resources(cpu_cores=8, memory_mb=16_384, disk_mb=50_000, wall_clock_seconds=3600),
        cap=Resources(cpu_cores=4, memory_mb=8192, disk_mb=40_000),
        isolation=(Isolation.CONTAINER,),
        pool="example-org",
    )
    args.update(kw)
    return ExecutionTarget(**args)


def envelope(key: str = "key-1", **kw: Any) -> OfferEnvelope:
    tier = kw.pop("tier", "write")
    args: dict[str, Any] = dict(
        offer=WorkOffer(to=STEWARD, title="unit tests", body="", tier=tier),
        kind="build.job",
        owner=OWNER,
        origin=HERE,
        idempotency_key=key,
        needs=needs(),
        offered_by="@rivet:example-org",
        offerer="example-org/app",
        pool="example-org",
        inputs=dict(BUILD_INPUTS),
    )
    args.update(kw)
    return OfferEnvelope(**args)


class Bench:
    """One receiving node in memory: a store, a run manager and the injected answers."""

    def __init__(self, *targets: ExecutionTarget, **kw: Any) -> None:
        self.store = InMemoryWorkloadStore()
        self.runs = RunManager(now=lambda: self.now)
        self.now = NOW
        self.targets = list(targets) or [target()]
        for t in self.targets:
            self.store.put_target(t)
        self.guard = kw.pop("guard", permit)
        self.afford = kw.pop("afford", within_cap)
        self.kw = kw

    def later(self, seconds: float) -> datetime:
        self.now = self.now + timedelta(seconds=seconds)
        return self.now

    def admit(self, env: OfferEnvelope, **kw: Any):
        args: dict[str, Any] = dict(
            targets=self.store.targets(),
            guard=self.guard,
            afford=self.afford,
            now=self.now,
            store=self.store,
            here=HERE,
            new_run=run_factory(self.runs),
        )
        args.update(self.kw)
        args.update(kw)
        return admit_offer(env, **args)
