# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The route plan, first slice (routing plan P1.3; spec-routing-strategies C1).

Every selection leaves a :class:`RoutePlan`: the provider and model chosen, the rule that chose
it, and for each other provider the reason it was not chosen. It is plain data. The turn's trace
carries it as ``route`` (``trace_contract``), so "why this route" is read from the record rather
than rebuilt later from settings that may have changed.

This slice covers the seat the gateway fills today, the model. The other axes of C1 (effort,
context, tools, profile) join the plan as the call shaper and the pipeline arrive.

The codes are closed sets: a reader can switch on them. Adding one is a change to this file and
to the spec's reason-code list.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: What chose the provider.
RULES = (
    "provider_override",  # the person or the process pinned it (--provider, /model)
    "prefer_request",  # the request named it (its model field) and the tier admits it
    "prefer_setting",  # the routing.prefer_provider chain
    "priority",  # the best-priority provider the request's tier, tags and task admit
    "priority_relaxed",  # the same, after a constraint was relaxed because nothing else qualified
    "none",  # nothing could be chosen
    "unrecorded",  # a selection that did not record itself (never written by this module)
)

#: Why a provider was not chosen. ``posture`` is the request's tier, tags or local-only mode.
REASONS = (
    "posture",  # the request's tier does not admit it
    "tags_missing",  # it lacks a tag the request requires
    "not_for_task",  # it is not offered for this task
    "unusable",  # it has no key it needs
    "outranked",  # eligible, and a better seat took the call
)


@dataclass(frozen=True)
class Removal:
    """One provider the plan passed over, and why."""

    option: str
    reason: str


@dataclass(frozen=True)
class RoutePlan:
    """What a selection chose and what it passed over. ``provider`` is empty when nothing was chosen."""

    provider: str
    model: str
    rule: str
    removed: tuple[Removal, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "rule": self.rule,
            "removed": [{"option": r.option, "reason": r.reason} for r in self.removed],
        }


#: What a trace says when a selection recorded no plan.
UNRECORDED: dict[str, Any] = RoutePlan("", "", "unrecorded").to_dict()
