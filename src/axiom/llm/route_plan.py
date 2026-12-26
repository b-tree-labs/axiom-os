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
chosen model was actually given. The model axis (:class:`ModelAxis`) says what the ``model-fit``
seat's rule did with the class the kind-of-work row asked for: the class served, whether the model
was kept for the conversation or changed, and why. ``applied`` says per axis whether the plan was
honoured or only asked for (C14). The other axes of C1 (context, tools, profile) join as the
pipeline arrives.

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
    "kept_for_conversation",  # the model that already served this conversation, still good enough for the row
    "expert_lane",  # a stronger model answered from a brief on its own lane; the conversation stays on its model
    "kind_of_work",  # the class the strategy's row asks for this kind of work, among the providers the guard left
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
    "not_for_kind",  # it declares it must not serve this kind of work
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


#: Why the class served is not the class asked, or why the row's class was only asked for.
MODEL_FIT_REASONS = (
    "",  # the class asked is the class served, or the conversation's model was kept
    "class_unavailable",  # no provider the guard left has the class: the nearest class took the call
    "unclassified",  # no provider the guard left has any class: one with none took the call
    "explicit_choice",  # a pin, the request's model or the preference setting chose
    "switch_off",  # ``routing.model.by_kind`` is off
    "undeclared",  # no provider the guard left declares, in its own config, a class, a strength or a barred kind
    "guard_relaxed",  # nothing met the request's tags or task, so a relaxed set was taken by priority
)

#: What the conversation's earlier model had to do with this choice.
CONTINUITY = (
    "",  # the rule did not run
    "no_conversation",  # no conversation is bound to the call
    "sticky_off",  # ``routing.model.sticky`` is off
    "new_conversation",  # nothing has served this conversation yet
    "same_turn",  # a later call of one user turn: the model that answered the turn is held
    "kept",  # the conversation's model is still at or above the class asked
    "kept_nothing_higher",  # the work asks for more, and nothing the guard left is above the conversation's model
    "switched_up",  # the work asks for a class above the conversation's model
    "switched_not_a_survivor",  # the guard no longer leaves the conversation's model for this request
    "switched_not_for_kind",  # the conversation's model declares it must not serve this kind of work
    "switched_unclassified",  # the conversation's model has no class to compare
    "explicit_choice",  # a pin, the request's model or the preference setting chose
    "expert_lane",  # the work asks for more: a stronger model answered from a brief, and the conversation's model is kept
)

#: What the lane rule did with a turn (``axiom.llm.lanes``).
LANE_MODES = (
    "home",  # the conversation's own model holds the turn, with the whole conversation
    "expert",  # a stronger model answered from a brief, on its own lane
    "switch",  # the conversation moved to the stronger model, with the whole conversation
)

#: Why the lane rule did it.
LANE_REASONS = (
    "",  # the conversation's model is at or above the class asked: nothing to decide
    "priced",  # the estimate on the plan chose
    "prices_unknown",  # a price is not declared: the fixed rule (the home lane stays, the hard turn takes the expert lane)
    "no_stronger_survivor",  # the work asks for more and nothing the guard left is stronger
    "lane_budget_exhausted",  # the expert lane's uses are spent: the conversation moved instead
    "same_turn",  # a later call of a turn the expert lane is answering
)


@dataclass(frozen=True)
class LaneAxis:
    """The lane of one call: which thread of the conversation the request was built from, and why."""

    #: One of :data:`LANE_MODES`.
    mode: str = "home"
    #: One of :data:`LANE_REASONS`.
    reason: str = ""
    #: The provider that holds the conversation.
    home: str = ""
    #: The provider on the expert lane, when one was considered.
    expert: str = ""
    #: The lane's run (``axiom.agents.runs``) and which use of it this turn is; "" and 0 on the home lane.
    run_id: str = ""
    use: int = 0
    #: What the expert was given, by reference: sizes, counts and hashes (``lanes.Brief.record``), or None.
    brief: dict[str, Any] | None = None
    #: The priced options and the choice (``lanes.decide_lane``), or None when nothing was priced.
    estimate: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "reason": self.reason,
            "home": self.home,
            "expert": self.expert,
            "run_id": self.run_id,
            "use": self.use,
            "brief": self.brief,
            "estimate": self.estimate,
        }


@dataclass(frozen=True)
class ModelAxis:
    """The model axis of one call: the class the kind-of-work row asked for and what was done with it."""

    #: The kind of work (``effort_seat.KINDS``).
    kind: str = ""
    #: The class the strategy's row asked for.
    class_asked: str = ""
    #: The class of the provider that took the call; "" when it has none.
    class_served: str = ""
    #: Whether the rule chose by the class. False: the class was only asked for, and ``reason`` says why.
    applied: bool = False
    #: One of :data:`MODEL_FIT_REASONS`.
    reason: str = ""
    #: Whether the provider chosen declares this kind of work in ``good_for``.
    good_for: bool = False
    #: One of :data:`CONTINUITY`.
    continuity: str = ""
    #: Whether a provider other than the one selected answered, after a failure.
    fallback: bool = False
    #: The provider that answered; "" until one does.
    served_by: str = ""
    #: The ids the seat chose among: what the guard left, less any that must not serve this kind.
    options: tuple[str, ...] = ()
    #: The effort level the conversation's model was last given, when this call's level differs from it.
    previous_effort: str = ""
    #: Whether this call changed the effort level on a kept model whose record does not say that is cache-safe.
    effort_change_breaks_cache: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "class_asked": self.class_asked,
            "class_served": self.class_served,
            "applied": self.applied,
            "reason": self.reason,
            "good_for": self.good_for,
            "continuity": self.continuity,
            "fallback": self.fallback,
            "served_by": self.served_by,
            "options": list(self.options),
            "previous_effort": self.previous_effort,
            "effort_change_breaks_cache": self.effort_change_breaks_cache,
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
    #: The model axis, or None when no kind-of-work row asked for a class.
    model_fit: ModelAxis | None = None
    #: The lane axis, or None when ``routing.lanes`` is off or no lane rule ran.
    lane: LaneAxis | None = None

    def to_dict(self) -> dict[str, Any]:
        effort = self.effort or EffortAxis()
        fit = self.model_fit or ModelAxis()
        asked = fit.class_asked or effort.model_class
        applied: dict[str, str] = {}
        if self.effort is not None:
            # C14: per axis, whether the plan was applied, only asked for, or not supported.
            applied["effort"] = "applied" if (effort.applied or not effort.level) else "not_supported"
        if asked and (self.effort is not None or self.model_fit is not None):
            applied["model_class"] = "applied" if fit.applied else "requested"
        out = {
            "provider": self.provider,
            "model": self.model,
            "rule": self.rule,
            "removed": [{"option": r.option, "reason": r.reason} for r in self.removed],
            "model_class": asked,
            "effort": effort.to_dict(),
            "model_fit": fit.to_dict(),
            "applied": applied,
        }
        if self.lane is not None:  # absent with the switch off, so a plan reads as it did
            out["lane"] = self.lane.to_dict()
        return out


#: What a trace says when a selection recorded no plan.
UNRECORDED: dict[str, Any] = RoutePlan("", "", "unrecorded").to_dict()
