# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The effort seat, as a rule (spec-routing-strategies C10, C12; ADR-258 parts 5 and 6).

How hard a model should think is decided per question, from the question's own words, with no
model call:

1. An explicit choice wins: the request's, then the session's.
2. Otherwise the kind of work decides, through the strategy's kinds-of-work table.
3. The strategy's ceiling, and what is left of a token budget, may lower the level. Nothing raises it.

The decision names a level, a model class and optionally a reasoning-token budget. It names no
model: the shaper maps the level onto whichever model was chosen, and again on a fallback.

The table is data (:data:`DEFAULT_STRATEGY`), a first slice of the strategy document of C12. A
setting stores only its differences, and an unknown kind, level, class or field is refused in words.

The rule is the seat's floor. A learned or classifier opinion, when one exists, may only rank
within what the ceiling and the guard left; it joins behind the seam of spec-decision-providers and
is not built here.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from axiom.infra.agent_declaration import MODEL_CLASSES
from axiom.llm.effort import DEFAULT_REASONING_SHARES, LEVELS, to_level

_log = logging.getLogger(__name__)

#: The seat's id and decision type, as spec-decision-providers D1 registers a seat.
SEAT_ID = "effort"
DECISION_TYPE = "choose"

#: What chose the level. Closed: a reader can switch on it.
RULES = ("request", "session", "strategy_kind", "provider_default", "none")

#: The kinds of work the rule tells apart.
KINDS = ("conversation", "data_lookup", "everyday_question", "analysis", "code", "hard_reasoning")

#: The fields a kinds-of-work row may hold.
ROW_FIELDS = ("model_class", "effort", "max_reasoning_tokens")

#: The shipped strategy: each kind of work mapped to a model class and an effort (C12). ``max`` as
#: the ceiling lowers nothing, so a caller's own choice is sent as it was before this seat existed.
DEFAULT_STRATEGY: dict[str, Any] = {
    "name": "balanced",
    "version": "1",
    "effort_ceiling": "max",
    "kinds": {
        "conversation": {"model_class": "simple", "effort": "none"},
        "data_lookup": {"model_class": "simple", "effort": "none"},
        "everyday_question": {"model_class": "standard", "effort": "low"},
        "analysis": {"model_class": "smart", "effort": "medium"},
        "code": {"model_class": "smart", "effort": "medium"},
        "hard_reasoning": {"model_class": "smartest", "effort": "high"},
    },
}


@dataclass(frozen=True)
class EffortStrategy:
    """A validated kinds-of-work table with its ceiling."""

    name: str
    version: str
    ceiling: str
    kinds: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)

    def row(self, kind: str) -> dict[str, Any]:
        return dict(self.kinds.get(kind) or {})

    def effort_for(self, kind: str) -> str:
        return str(self.row(kind).get("effort") or "")


def _level(value: object, what: str) -> str:
    level = to_level(value)
    if not level:
        raise ValueError(f"{what}: unknown effort level {str(value)!r}; levels: {', '.join(LEVELS)}")
    return level


def load_strategy(overrides: Mapping[str, Any] | None = None) -> EffortStrategy:
    """The shipped strategy with ``overrides`` applied: ``{"kinds": {kind: level | row}, "ceiling": level}``.

    A row may give only the fields it changes. Raises ``ValueError`` naming the unknown kind of
    work, effort level, model class or field. A strategy that differs from the shipped one is
    named ``custom``, so a record never credits the shipped table with somebody's edit.
    """
    kinds = {k: dict(v) for k, v in DEFAULT_STRATEGY["kinds"].items()}
    ceiling = str(DEFAULT_STRATEGY["effort_ceiling"])
    overrides = dict(overrides or {})
    changed = False
    for kind, value in dict(overrides.get("kinds") or {}).items():
        if kind not in KINDS:
            raise ValueError(f"effort strategy: unknown kind of work {str(kind)!r}; kinds: {', '.join(KINDS)}")
        row = dict(value) if isinstance(value, Mapping) else {"effort": value}
        for name in row:
            if name not in ROW_FIELDS:
                raise ValueError(f"effort strategy, {kind}: unknown field {str(name)!r}; fields: {', '.join(ROW_FIELDS)}")
        if "effort" in row:
            row["effort"] = _level(row["effort"], f"effort strategy, {kind}")
        if "model_class" in row and row["model_class"] not in MODEL_CLASSES:
            raise ValueError(
                f"effort strategy, {kind}: unknown model class {str(row['model_class'])!r}; "
                f"classes: {', '.join(MODEL_CLASSES)}"
            )
        if row.get("max_reasoning_tokens") is not None:
            tokens = row["max_reasoning_tokens"]
            if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens <= 0:
                raise ValueError(f"effort strategy, {kind}: max_reasoning_tokens must be a whole number above 0")
        kinds[kind].update(row)
        changed = True
    if overrides.get("ceiling"):
        ceiling = _level(overrides["ceiling"], "effort strategy, ceiling")
        changed = True
    return EffortStrategy(
        name="custom" if changed else str(DEFAULT_STRATEGY["name"]),
        version=str(DEFAULT_STRATEGY["version"]),
        ceiling=ceiling,
        kinds=kinds,
    )


@dataclass(frozen=True)
class EffortDecision:
    """What the seat decided for one user turn. It names no model."""

    #: The level asked for, after the ceiling and the budget; "" = no decision (the provider's own default).
    level: str
    #: One of :data:`RULES`.
    rule: str
    #: One of :data:`KINDS`, or "".
    kind: str = ""
    strategy: str = ""
    version: str = ""
    #: The caller's own word when the level came from one, so a model that accepts it gets it unchanged.
    word: str = ""
    #: The row's model class: what the ``model-fit`` rule ranks the surviving providers by (``axiom.llm.model_fit``).
    model_class: str = ""
    #: A ceiling on reasoning tokens for this turn, or None.
    max_reasoning_tokens: int | None = None
    #: What lowered the level: "", ``ceiling`` or ``budget``.
    lowered_by: str = ""


# The matcher for hard work. Deterministic, the words of the question only.
_HARD = re.compile(
    r"\b(prove|proof|proofs|derive|derivation|theorem|lemma|corollary|induction|integral|integrate|"
    r"differential\s+equation|eigen\w*|closed\s+form|step[- ]by[- ]step|multi[- ]step|root\s+cause|"
    r"plan\s+(?:a|an|the|out|for|how)|roadmap|strateg(?:y|ies)\s+for|design\s+(?:a|an|the)|architect(?:ure)?\s+for|"
    r"think\s+(?:hard|carefully|deeply)|reason\s+through|work\s+through)\b",
    re.IGNORECASE,
)
_CODE = re.compile(
    r"```|\b(traceback|stack\s*trace|segfault|exception|compile\s+error|syntax\s+error|unit\s+tests?|regex|sql\s+query)\b|"
    r"\b(write|implement|refactor|debug|fix|optimi[sz]e|review|port)\b[^.?!\n]{0,60}"
    r"\b(code|function|script|class|method|module|program|query|bug|test|tests|loop|algorithm|api|endpoint)\b|"
    r"\b(python|javascript|typescript|rust|golang|java|bash|sql)\b[^.?!\n]{0,40}\b(function|script|code|snippet|program)\b",
    re.IGNORECASE,
)
_ANALYSIS = re.compile(
    r"\b(compare|comparison|contrast|trade-?offs?|pros\s+and\s+cons|advantages\s+and\s+disadvantages|"
    r"explain\s+why|analy[sz]e|analysis|evaluate|assess|implications?|recommend(?:ation)?s?|which\s+is\s+better|"
    r"should\s+(?:i|we)\b)\b|^\s*why\b|\bwhy\s+(?:does|did|is|are|was|were|would|do|can)\b",
    re.IGNORECASE,
)
#: Words that mark one more constraint in a question.
_CONSTRAINT = re.compile(
    r"\b(and|but|must|should|unless|except|without|within|under|at\s+least|at\s+most|no\s+more\s+than|also|either|or)\b",
    re.IGNORECASE,
)
#: A question this long, with this many constraints, is analysis whatever its words.
_LONG_WORDS = 45
_MANY_CONSTRAINTS = 5


def kind_of_work(question: str, *, question_kind: str = "") -> str:
    """The kind of work ``question`` asks for. ``question_kind`` is chat's retrieval kind, when known.

    Small talk stays small talk. A data question is a lookup unless it asks for hard reasoning or
    code: its own words (compare, versus) are what a chart is asked with, not a call for analysis.
    """
    text = str(question or "")
    if question_kind == "conversation":
        return "conversation"
    if _HARD.search(text):
        return "hard_reasoning"
    if _CODE.search(text):
        return "code"
    if question_kind == "data":
        return "data_lookup"
    if _ANALYSIS.search(text):
        return "analysis"
    if len(text.split()) >= _LONG_WORDS and len(_CONSTRAINT.findall(text)) >= _MANY_CONSTRAINTS:
        return "analysis"
    return "everyday_question"


def _fits(level: str, remaining: int, output_limit: int) -> bool:
    """Whether what remains covers the level's expected reasoning plus the reply."""
    if level == "none":
        return True
    return DEFAULT_REASONING_SHARES[level] * output_limit + output_limit <= remaining


def decide_effort(
    question: str,
    *,
    request: str = "",
    session: str = "",
    question_kind: str = "",
    strategy: EffortStrategy | None = None,
    enabled: bool = True,
    max_reasoning_tokens: int | None = None,
    remaining_tokens: int | None = None,
    output_limit: int = 4096,
) -> EffortDecision:
    """The effort for one user turn. Deterministic; reads only its arguments.

    ``request`` and ``session`` are explicit choices (any word :func:`to_level` reads); the request's
    wins. With neither, the kind of work chooses through ``strategy``. With ``enabled`` false and no
    explicit choice there is no decision (level "", rule ``provider_default``), so the provider's own
    static setting is sent as before. ``max_reasoning_tokens`` is the caller's ceiling on reasoning
    tokens (else the row's). ``remaining_tokens`` is what is left of a turn or session budget: a level
    whose expected reasoning plus a reply of ``output_limit`` does not fit is lowered.
    """
    strategy = strategy or load_strategy()
    kind = kind_of_work(question, question_kind=question_kind)
    row = strategy.row(kind)
    word = ""
    if to_level(request):
        level, rule, word = to_level(request), "request", str(request).strip().lower()
    elif to_level(session):
        level, rule, word = to_level(session), "session", str(session).strip().lower()
    elif enabled and row.get("effort"):
        level, rule = str(row["effort"]), "strategy_kind"
    else:
        return EffortDecision(level="", rule="provider_default", kind=kind, strategy=strategy.name,
                              version=strategy.version, model_class=str(row.get("model_class") or ""))
    lowered_by = ""
    if LEVELS.index(level) > LEVELS.index(strategy.ceiling):
        level, lowered_by = strategy.ceiling, "ceiling"
    if remaining_tokens is not None:
        fitting = next((c for c in reversed(LEVELS[: LEVELS.index(level) + 1])
                        if _fits(c, int(remaining_tokens), int(output_limit))), "none")
        if fitting != level:
            level, lowered_by = fitting, "budget"
    if lowered_by:
        word = ""
    budget = max_reasoning_tokens if max_reasoning_tokens is not None else row.get("max_reasoning_tokens")
    return EffortDecision(
        level=level, rule=rule, kind=kind, strategy=strategy.name, version=strategy.version, word=word,
        model_class=str(row.get("model_class") or ""),
        max_reasoning_tokens=int(budget) if budget else None, lowered_by=lowered_by,
    )


def decide_from_settings(question: str, **kw: Any) -> EffortDecision:
    """:func:`decide_effort` with the switch, the table and the ceiling read from settings.

    ``routing.effort.decide`` turns the kind-of-work rule on; ``routing.effort.kinds`` and
    ``routing.effort.ceiling`` hold the differences from the shipped table. A table that does not
    validate never costs a turn: the shipped table decides and the refusal is logged.
    """
    enabled, overrides = True, {}
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        store = SettingsStore()
        enabled = bool(store.get("routing.effort.decide", True))
        overrides = {
            "kinds": store.get("routing.effort.kinds", {}) or {},
            "ceiling": store.get("routing.effort.ceiling", "") or "",
        }
    except Exception:  # noqa: BLE001 - unreadable settings leave the shipped defaults
        pass
    try:
        strategy = load_strategy(overrides)
    except ValueError as exc:
        _log.warning("effort strategy from settings refused, the shipped table is used: %s", exc)
        strategy = load_strategy()
    return decide_effort(question, strategy=strategy, enabled=enabled, **kw)


__all__ = [
    "DECISION_TYPE",
    "DEFAULT_STRATEGY",
    "KINDS",
    "ROW_FIELDS",
    "RULES",
    "SEAT_ID",
    "EffortDecision",
    "EffortStrategy",
    "decide_effort",
    "decide_from_settings",
    "kind_of_work",
    "load_strategy",
]
