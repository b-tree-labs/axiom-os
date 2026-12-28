# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What happens to a build job no target can take: a declared plan per pool.

The owner's decision 2 in the workloads PRD: a configurable fallback plan per
pool, with a per-repository override, and the forge's hosted runners as the
default. This module is the plan as data and the pure function that resolves it
for one repository. It falls back to nothing itself, and records nothing: the
slice that routes build jobs acts on the answer and records every fallback.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import Enum
from types import MappingProxyType


class FallbackAction(str, Enum):
    FORGE_HOSTED_RUNNERS = "forge_hosted_runners"
    """Leave the job to the forge's own hosted runners."""
    NONE = "none"
    """No fallback: the refusal stands, and the job waits or fails where it is."""


DEFAULT_FALLBACK = FallbackAction.FORGE_HOSTED_RUNNERS


def _empty() -> Mapping[str, FallbackAction]:
    return MappingProxyType({})


@dataclass(frozen=True)
class FallbackPlan:
    pool: str
    default: FallbackAction = DEFAULT_FALLBACK
    repositories: Mapping[str, FallbackAction] = field(default_factory=_empty)
    """Overrides, by repository as owner/name. Matched exactly."""

    def __post_init__(self) -> None:
        if not self.pool:
            raise ValueError("a fallback plan names its pool")
        try:
            default = FallbackAction(self.default)
            overrides = {str(k): FallbackAction(v) for k, v in dict(self.repositories).items()}
        except ValueError as exc:
            actions = ", ".join(a.value for a in FallbackAction)
            raise ValueError(f"{exc}; the fallback actions are {actions}") from exc
        object.__setattr__(self, "default", default)
        object.__setattr__(self, "repositories", MappingProxyType(overrides))


@dataclass(frozen=True)
class FallbackResolution:
    pool: str
    repository: str
    action: FallbackAction
    source: str
    """``repository`` (an override), ``pool`` (the pool's plan) or ``default`` (no plan declared)."""

    def to_dict(self) -> dict[str, str]:
        return {
            "pool": self.pool,
            "repository": self.repository,
            "action": self.action.value,
            "source": self.source,
        }


def resolve_fallback(
    plans: Iterable[FallbackPlan], *, pool: str, repository: str
) -> FallbackResolution:
    """The fallback for one repository in one pool: its override, else the pool's, else the default."""
    mine = [p for p in plans if p.pool == pool]
    if len(mine) > 1:
        raise ValueError(f"the pool {pool} has {len(mine)} fallback plans; declare one")
    if not mine:
        return FallbackResolution(pool, repository, DEFAULT_FALLBACK, "default")
    plan = mine[0]
    if repository in plan.repositories:
        return FallbackResolution(pool, repository, plan.repositories[repository], "repository")
    return FallbackResolution(pool, repository, plan.default, "pool")


__all__ = [
    "DEFAULT_FALLBACK",
    "FallbackAction",
    "FallbackPlan",
    "FallbackResolution",
    "resolve_fallback",
]
