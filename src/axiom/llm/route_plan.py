# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The route plan, first slice (routing plan P1.3; spec-routing-strategies C1).

Every selection leaves a :class:`RoutePlan`: the provider and model chosen, the rule that chose
it, and for each other provider the reason it was not chosen. It is plain data. The turn's trace
carries it as ``route`` (``trace_contract``), so "why this route" is read from the record rather
than rebuilt later from settings that may have changed.

The plan covers the seat the gateway fills, the model, and the effort axis (:class:`EffortAxis`):
the level decided for the question, the rule that chose it, the kind of work, and the level the
chosen model was actually given. The row's model class is recorded as asked for; no selector acts
on it yet, and ``applied`` says so per axis (C14). The other axes of C1 (context, tools, profile)
join as the pipeline arrives.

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


#: What chose the effort level (``effort_seat.RULES``, plus the two a record alone can say).
EFFORT_RULES = (
    "request",  # the request named it
    "session",  # the session's standing choice
    "strategy_kind",  # the strategy's row for the kind of work
    "provider_default",  # no decision: the provider's own static setting
    "none",  # nothing was set anywhere
    "unrecorded",  # a call that recorded no effort (never written by the shaper)
)

#: What may have lowered the level before it was mapped.
EFFORT_LOWERED_BY = ("", "ceiling", "budget")


@dataclass(frozen=True)
class EffortAxis:
    """The effort axis of one call: what was decided, and what the model that took the call was given."""

    #: The level decided, one of ``effort.LEVELS``; "" when nothing was decided or set.
    level: str = ""
    #: One of :data:`EFFORT_RULES`.
    rule: str = "unrecorded"
    #: The kind of work (``effort_seat.KINDS``), or "".
    kind: str = ""
    #: The level the model was actually given after the clamp; "" when nothing was sent.
    applied: str = ""
    #: Why ``applied`` differs from ``level``, or how a budget shaped it; "" when it does not.
    note: str = ""
    strategy: str = ""
    strategy_version: str = ""
    #: The model the level was mapped for. A fallback to another model is mapped, and recorded, again.
    model: str = ""
    #: The model class the strategy's row asked for.
    model_class: str = ""
    #: One of :data:`EFFORT_LOWERED_BY`.
    lowered_by: str = ""
    #: The reasoning-token budget sent or held to, or None.
    max_reasoning_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "level": self.level,
            "rule": self.rule,
            "kind": self.kind,
            "applied": self.applied,
            "note": self.note,
            "lowered_by": self.lowered_by,
            "max_reasoning_tokens": self.max_reasoning_tokens,
            "model": self.model,
            "strategy": {"name": self.strategy, "version": self.strategy_version},
        }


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
    #: The effort axis, or None when no call recorded one.
    effort: EffortAxis | None = None

    def to_dict(self) -> dict[str, Any]:
        effort = self.effort or EffortAxis()
        applied: dict[str, str] = {}
        if self.effort is not None:
            # C14: per axis, whether the plan was applied, only asked for, or not supported.
            applied["effort"] = "applied" if (effort.applied or not effort.level) else "not_supported"
            if effort.model_class:
                applied["model_class"] = "requested"
        return {
            "provider": self.provider,
            "model": self.model,
            "rule": self.rule,
            "removed": [{"option": r.option, "reason": r.reason} for r in self.removed],
            "model_class": effort.model_class,
            "effort": effort.to_dict(),
            "applied": applied,
        }


#: What a trace says when a selection recorded no plan.
UNRECORDED: dict[str, Any] = RoutePlan("", "", "unrecorded").to_dict()
