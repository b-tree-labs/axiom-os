# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The model-fit seat, as a rule (spec-routing-strategies C10, C12; ADR-234 parts 3 and 4; ADR-258).

The guard removes providers; this ranks the ones it left. The effort seat decides the kind of work
and its row names a model class. Among the survivors:

1. A provider that declares the kind in ``not_for`` is removed for that kind.
2. Within one user turn the provider that answered is held.
3. Within one conversation the provider that served it is kept while its class is at or above the
   class asked. It is left only for a class above it, or when it did not survive.
4. Otherwise the class asked chooses: that class, else the nearest class above, else the nearest
   below, else a provider with no class. Several of one class are ordered by ``good_for`` holding
   the kind, then by the order they came in (the existing priority).

Everything here is pure: it reads its arguments and never a setting, a file or the network. A
provider's class is declared (``model_class``) or comes from ``effort.MODEL_CLASS_TABLE``; it is a
declared prior. A strength measured per (model, kind) on a site's own outcomes replaces the prior
behind the gate seam of spec-decision-providers, and is not built here.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from axiom.infra.agent_declaration import MODEL_CLASSES
from axiom.llm.effort import MODEL_CLASS_TABLE
from axiom.llm.effort_seat import KINDS
from axiom.llm.route_plan import ModelAxis

#: The seat's id and decision type, as spec-decision-providers D1 registers a seat.
SEAT_ID = "model-fit"
DECISION_TYPE = "choose"

#: The rules under which this seat chose (``route_plan.RULES``).
SEAT_RULES = ("kind_of_work", "kept_for_conversation", "expert_lane")


def validate_declaration(name: str, model_class: object, good_for: object, not_for: object) -> None:
    """Refuse, in words, a provider that declares an unknown class or kind of work."""
    who = f"provider {name!r}"
    if model_class not in ("", None) and model_class not in MODEL_CLASSES:
        raise ValueError(
            f"{who}: unknown model_class {str(model_class)!r}; classes: {', '.join(MODEL_CLASSES)}"
        )
    for field_name, value in (("good_for", good_for), ("not_for", not_for)):
        if value in (None, ""):
            continue
        if isinstance(value, str) or not isinstance(value, (list, tuple)):
            raise ValueError(
                f"{who}: {field_name} must be a list of kinds of work; kinds: {', '.join(KINDS)}"
            )
        for kind in value:
            if kind not in KINDS:
                raise ValueError(
                    f"{who}: {field_name} names unknown kind of work {str(kind)!r}; kinds: {', '.join(KINDS)}"
                )
    both = sorted(set(good_for or ()) & set(not_for or ()))
    if both:
        raise ValueError(f"{who}: {both[0]!r} is in both good_for and not_for")


def class_of(provider: Any) -> str:
    """The provider's model class: its config, else the table of model names, else "" (unclassified)."""
    declared = str(getattr(provider, "model_class", "") or "").strip()
    if declared in MODEL_CLASSES:
        return declared
    model = str(getattr(provider, "model", "") or "").lower()
    if not model:
        return ""
    return next((cls for pattern, cls in MODEL_CLASS_TABLE if re.search(pattern, model)), "")


def declares(provider: Any) -> bool:
    """Whether the provider's own config says what it is: a class, a strength or a kind it must not serve.

    The table of model names does not count. It fills in a class once somebody has declared
    something; by itself it never moves an install that declared nothing.
    """
    return bool(
        str(getattr(provider, "model_class", "") or "").strip()
        or getattr(provider, "good_for", None)
        or getattr(provider, "not_for", None)
    )


def class_order(asked: str) -> tuple[str, ...]:
    """The classes in the order they are taken for ``asked``: it, then each above it nearest first,
    then each below it nearest first."""
    if asked not in MODEL_CLASSES:
        return MODEL_CLASSES
    i = MODEL_CLASSES.index(asked)
    return (asked, *MODEL_CLASSES[i + 1 :], *reversed(MODEL_CLASSES[:i]))


def _rank(cls: str) -> int:
    return MODEL_CLASSES.index(cls) if cls in MODEL_CLASSES else -1


def _position(order: Sequence[str], cls: str) -> int:
    return order.index(cls) if cls in order else len(order)


@dataclass(frozen=True)
class Fit:
    """What the rule chose. ``provider`` is None when every survivor must not serve the kind."""

    provider: Any
    rule: str
    axis: ModelAxis
    #: Names removed because they declare the kind in ``not_for``.
    barred: tuple[str, ...] = ()


def choose(
    candidates: Sequence[Any],
    *,
    kind: str,
    asked: str,
    held: str = "",
    current: str = "",
    continuity: str = "no_conversation",
) -> Fit:
    """Choose among ``candidates``: the providers the guard left, in their existing order.

    ``held`` is the provider that answered an earlier call of this user turn. ``current`` is the
    provider that served this conversation's last turn, "" when none did or stickiness is off;
    ``continuity`` is what to record when there is no ``current``.
    """
    survivors = [c for c in candidates if kind not in (getattr(c, "not_for", None) or ())]
    barred = tuple(c.name for c in candidates if c not in survivors)
    options = tuple(c.name for c in survivors)

    def fit(provider: Any, rule: str, how: str, reason: str = "") -> Fit:
        served = class_of(provider)
        return Fit(
            provider,
            rule,
            ModelAxis(
                kind=kind,
                class_asked=asked,
                class_served=served,
                applied=bool(served),
                reason=reason,
                good_for=kind in (getattr(provider, "good_for", None) or ()),
                continuity=how,
                options=options,
            ),
            barred,
        )

    if not survivors:
        return Fit(
            None, "none", ModelAxis(kind=kind, class_asked=asked, continuity=continuity), barred
        )
    by_name = {c.name: c for c in survivors}
    if held in by_name:
        return fit(by_name[held], "kind_of_work", "same_turn")

    order = class_order(asked)
    fresh = min(
        enumerate(survivors),
        key=lambda pair: (
            _position(order, class_of(pair[1])),
            0 if kind in (getattr(pair[1], "good_for", None) or ()) else 1,
            pair[0],
        ),
    )[1]
    how = continuity
    if current:
        kept = by_name.get(current)
        if kept is None:
            how = "switched_not_for_kind" if current in barred else "switched_not_a_survivor"
        elif not class_of(kept):
            how = "kept" if fresh is kept else "switched_unclassified"
        elif _rank(class_of(kept)) >= _rank(asked):
            return fit(kept, "kept_for_conversation", "kept")
        elif _rank(class_of(fresh)) > _rank(class_of(kept)):
            how = "switched_up"
        else:
            return fit(kept, "kept_for_conversation", "kept_nothing_higher", "class_unavailable")
    served = class_of(fresh)
    reason = "" if served == asked else ("class_unavailable" if served else "unclassified")
    return fit(fresh, "kind_of_work", how, reason)


def fallback_order(rest: Iterable[Any], *, kind: str, target: str) -> list[Any]:
    """The providers to try after a failure: none that must not serve ``kind``, the class ``target`` first,
    then the nearest classes, then the unclassified; the order they came in within each."""
    order = class_order(target)
    allowed = [p for p in rest if kind not in (getattr(p, "not_for", None) or ())]
    return sorted(
        allowed, key=lambda p: _position(order, class_of(p))
    )  # stable: the given order within a class


__all__ = [
    "DECISION_TYPE",
    "SEAT_ID",
    "SEAT_RULES",
    "Fit",
    "choose",
    "class_of",
    "class_order",
    "declares",
    "fallback_order",
    "validate_declaration",
]
