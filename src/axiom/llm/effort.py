# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Reasoning effort: one vocabulary, one record per model, one mapping (spec-routing-strategies C1, C2).

The route plan speaks five levels (:data:`LEVELS`). Models do not: one takes a word, another a
token budget, another a switch in its chat template, another a line in the system prompt, and some
cannot be turned off at all. So effort is mapped, never passed:

- :func:`to_level` reads a caller's or a setting's word into the plan's vocabulary.
- :class:`EffortCapability` says how one model takes effort. :func:`capability_for` reads it from
  the provider's config, else from :data:`MODEL_EFFORT_TABLE`, else answers "takes nothing".
- :func:`map_effort` turns a level and a capability into request fields, the level the model was
  actually given, and a note when the two differ.

Vendor facts change, so they are data in :data:`MODEL_EFFORT_TABLE` and in provider config, never
branches in code: a new model is a new row, and a new control is a new style.

This module is pure: no settings, no network, no clock.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

#: The plan's effort levels, least first (spec C1).
LEVELS = ("none", "low", "medium", "high", "max")

#: Words a caller or a setting may use that are not the plan's own, and the level each means.
_ALIASES = {"off": "none", "minimal": "low", "xhigh": "max"}

#: Every word a model may accept, least first, on one scale with the plan's levels, so the nearest
#: accepted word to a level can be found.
_WORD_RANK = {"none": 0, "off": 0, "minimal": 1, "low": 2, "medium": 3, "high": 4, "xhigh": 5, "max": 6}

#: How a model takes effort. ``none`` sends nothing.
STYLES = (
    "reasoning_effort",  # a top-level word: OpenAI Chat Completions and servers that follow it
    "anthropic_effort",  # output_config.effort, with adaptive thinking
    "anthropic_budget",  # thinking: {type: enabled, budget_tokens}
    "gemini_level",  # thinkingConfig.thinkingLevel
    "gemini_budget",  # thinkingConfig.thinkingBudget (0 off, -1 dynamic)
    "chat_template_kwargs",  # {enable_thinking: bool}, and thinking_token_budget when budgets are declared
    "thinking_toggle",  # thinking: {type: enabled | disabled}
    "think",  # think: bool, or a level word
    "openrouter",  # reasoning: {effort | max_tokens, enabled}
    "system_line",  # a line the shaper adds to the system prompt
    "none",
)

#: The pseudo-field :func:`map_effort` returns for the ``system_line`` style. It is not a request
#: field: the shaper takes it out and adds its text to the system prompt.
SYSTEM_LINE = "system_line"

#: The share of the output limit a level is expected to spend on reasoning, when the model's record
#: declares none. Used to hold an effort word to a token budget: an estimate, not a measurement.
DEFAULT_REASONING_SHARES: dict[str, float] = {"low": 0.1, "medium": 0.3, "high": 0.6, "max": 0.9}

#: The least thinking budget the Anthropic format accepts.
_ANTHROPIC_MIN_BUDGET = 1024

_DEFAULT_WORDS: dict[str, tuple[str, ...]] = {
    "reasoning_effort": ("none", "low", "medium", "high"),
    "anthropic_effort": ("low", "medium", "high", "max"),
    "gemini_level": ("minimal", "low", "medium", "high"),
    "openrouter": ("minimal", "low", "medium", "high", "xhigh"),
}
_DEFAULT_BUDGETS: dict[str, dict[str, int]] = {
    "anthropic_budget": {"low": 1024, "medium": 4096, "high": 16384, "max": 32768},
    "gemini_budget": {"low": 1024, "medium": 8192, "high": 24576},
}


def to_level(word: object) -> str:
    """The plan's level for a caller's word, or "" when it is absent or not a known word."""
    if not isinstance(word, str):
        return ""
    w = word.strip().lower()
    w = _ALIASES.get(w, w)
    return w if w in LEVELS else ""


def _multiplier_default() -> float:
    from axiom.llm.params import _THINKING_MODEL_TOKEN_MULTIPLIER

    return float(_THINKING_MODEL_TOKEN_MULTIPLIER)


@dataclass(frozen=True)
class EffortCapability:
    """How one model takes reasoning effort."""

    #: One of :data:`STYLES`.
    style: str = "none"
    #: The words the model accepts, least first. Empty: the style's usual words.
    levels: tuple[str, ...] = ()
    #: Whether reasoning can be turned fully off.
    can_disable: bool = True
    #: Reasoning tokens per level, for a budget style (and ``thinking_token_budget``). None: the style's usual.
    budgets: Mapping[str, int] | None = None
    #: Whether the model sizes its own thinking (Anthropic adaptive thinking; Gemini's dynamic budget).
    adaptive: bool = False
    #: The system-prompt line per level, for ``system_line``.
    templates: Mapping[str, str] | None = None
    #: Whether reasoning is paid for out of the output limit, so the limit must grow with effort (C2 rule 3).
    spends_output: bool = False
    #: What the output limit is multiplied by when reasoning is on and ``spends_output``.
    output_multiplier: float = field(default_factory=_multiplier_default)
    #: Expected reasoning per level as a share of the output limit, for holding a word to a token budget.
    shares: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_REASONING_SHARES))
    #: Whether changing the level between turns keeps this model's prompt cache. False (the default) means
    #: a level change on a model a conversation stays on is recorded as an expected cache break; the
    #: change is still made.
    cache_safe: bool = False
    #: Where the record came from: ``config``, ``table`` or ``unknown``.
    source: str = "unknown"


#: Model-name patterns and the record each gets when the provider's config is silent. First match
#: wins, so narrower patterns come first. Matched anywhere in the lowercased model name, so a
#: gateway prefix ("@slug/") does not hide a model. Checked against vendor documentation on
#: 2026-12-15; a fact that changes is a changed row. Model families whose control depends on the
#: server in front of them (a Qwen 3 model takes a word on one server and a template switch on
#: another) are left out on purpose: the provider declares them.
MODEL_EFFORT_TABLE: tuple[tuple[str, dict[str, Any]], ...] = (
    # OpenAI reasoning models. The o-series takes three words and cannot be turned off.
    (r"(?:^|/)o[134](?:$|[.\-:])", {"style": "reasoning_effort", "levels": ("low", "medium", "high"),
                                    "can_disable": False, "spends_output": True}),
    (r"(?:^|/)gpt-(?:5|6)(?:$|[.\-:])", {"style": "reasoning_effort",
                                         "levels": ("none", "minimal", "low", "medium", "high", "xhigh"),
                                         "spends_output": True}),
    # Anthropic. Adaptive thinking that is on by default and cannot be turned off.
    (r"claude-(?:fable|mythos|opus-5-5|sonnet-5-5)", {"style": "anthropic_effort",
                                                      "levels": ("low", "medium", "high", "xhigh", "max"),
                                                      "can_disable": False, "adaptive": True, "spends_output": True}),
    # Adaptive thinking on by default, and it can be turned off.
    (r"claude-(?:opus-5|haiku-5-5)", {"style": "anthropic_effort", "levels": ("low", "medium", "high", "xhigh", "max"),
                                      "adaptive": True, "spends_output": True}),
    # Effort is taken; thinking stays as the caller left it.
    (r"claude-(?:opus-4-[78]|sonnet-5)", {"style": "anthropic_effort", "levels": ("low", "medium", "high", "xhigh", "max"),
                                          "spends_output": True}),
    (r"claude-(?:opus|sonnet)-4-6", {"style": "anthropic_effort", "levels": ("low", "medium", "high", "max"),
                                     "spends_output": True}),
    (r"claude-", {"style": "anthropic_budget", "spends_output": True}),
    # Google.
    (r"gemini-3", {"style": "gemini_level", "levels": ("minimal", "low", "medium", "high"), "can_disable": False,
                   "spends_output": True}),
    (r"gemini-2\.5-pro", {"style": "gemini_budget", "can_disable": False, "adaptive": True, "spends_output": True}),
    (r"gemini-2\.5", {"style": "gemini_budget", "adaptive": True, "spends_output": True}),
    # xAI: a word, and often no way to turn it off.
    (r"grok-", {"style": "reasoning_effort", "levels": ("low", "medium", "high"), "can_disable": False,
                "spends_output": True}),
    (r"deepseek", {"style": "thinking_toggle", "spends_output": True}),
    (r"magistral", {"style": "reasoning_effort", "levels": ("none", "high"), "spends_output": True}),
    # Open-weight models steered by a line in the system prompt.
    (r"gpt-oss", {"style": "system_line", "can_disable": False, "spends_output": True,
                  "templates": {"low": "Reasoning: low", "medium": "Reasoning: medium", "high": "Reasoning: high"}}),
    (r"nemotron", {"style": "system_line", "spends_output": True,
                   "templates": {"none": "detailed thinking off", "low": "detailed thinking on"}}),
)

#: The model class each model-name pattern gets when the provider's config declares none (ADR-201
#: decision 9: ``simple``, ``standard``, ``smart``, ``smartest``). Read like the table above: first
#: match wins, matched anywhere in the lowercased model name. Only families whose name carries their
#: size are listed; an open-weight or site-named model is unclassified until its provider declares
#: ``model_class``. The class is a declared prior for ranking, never a permission.
MODEL_CLASS_TABLE: tuple[tuple[str, str], ...] = (
    (r"claude-(?:fable|mythos|opus)", "smartest"),
    (r"claude-sonnet", "smart"),
    (r"claude-haiku", "standard"),
    (r"(?:^|/)gpt-(?:5|6)[^/]*-nano", "simple"),
    (r"(?:^|/)gpt-(?:5|6)[^/]*-mini", "standard"),
    (r"(?:^|/)gpt-(?:5|6)[^/]*-pro", "smartest"),
    (r"(?:^|/)gpt-(?:5|6)(?:$|[.\-:])", "smart"),
    (r"(?:^|/)o[134]-mini", "standard"),
    (r"(?:^|/)o[134]-pro", "smartest"),
    (r"(?:^|/)o[134](?:$|[.\-:])", "smart"),
    (r"gemini-[\d.]+-flash-lite", "simple"),
    (r"gemini-[\d.]+-flash", "standard"),
    (r"gemini-[\d.]+-pro", "smart"),
)

_RECORD_FIELDS = (
    "style", "levels", "can_disable", "budgets", "adaptive", "templates", "spends_output", "output_multiplier",
    "shares", "cache_safe",
)


def _record(raw: Mapping[str, Any], source: str) -> EffortCapability:
    """A capability from a declared record, refused in words when it names something unknown."""
    unknown = sorted(set(raw) - set(_RECORD_FIELDS))
    if unknown:
        raise ValueError(f"reasoning record: unknown field {unknown[0]!r}; known fields: {', '.join(_RECORD_FIELDS)}")
    style = str(raw.get("style") or "none").strip()
    if style not in STYLES:
        raise ValueError(f"reasoning record: unknown style {style!r}; known styles: {', '.join(STYLES)}")
    levels = tuple(str(w).strip().lower() for w in (raw.get("levels") or ()))
    for w in levels:
        if w not in _WORD_RANK:
            raise ValueError(f"reasoning record: unknown level word {w!r}; known words: {', '.join(_WORD_RANK)}")
    for name in ("budgets", "templates", "shares"):
        for key in raw.get(name) or {}:
            if key not in LEVELS:
                raise ValueError(f"reasoning record: {name} names unknown effort level {key!r}; levels: {', '.join(LEVELS)}")
    kw: dict[str, Any] = {"style": style, "levels": tuple(sorted(levels, key=_WORD_RANK.__getitem__)), "source": source}
    for name in ("can_disable", "adaptive", "spends_output", "cache_safe"):
        if name in raw:
            kw[name] = bool(raw[name])
    if raw.get("budgets"):
        kw["budgets"] = {str(k): int(v) for k, v in raw["budgets"].items()}
    if raw.get("templates"):
        kw["templates"] = {str(k): str(v) for k, v in raw["templates"].items()}
    if raw.get("shares"):
        kw["shares"] = {str(k): float(v) for k, v in raw["shares"].items()}
    if raw.get("output_multiplier"):
        kw["output_multiplier"] = float(raw["output_multiplier"])
    return EffortCapability(**kw)


def capability_for(provider: Any) -> EffortCapability:
    """How ``provider``'s model takes effort: its config, else the table, else nothing.

    Config is the provider's ``reasoning`` table, or the older ``reasoning_param`` field, which
    names only the style. A model nothing describes gets style ``none``: an unknown field can fail
    a request, so nothing is sent.
    """
    declared = getattr(provider, "reasoning", None)
    param = (getattr(provider, "reasoning_param", "") or "").strip()
    if isinstance(declared, Mapping) and declared:
        raw = dict(declared)
        if "style" not in raw and param:
            raw["style"] = param
        return _record(raw, "config")
    if param:
        return _record({"style": param}, "config")
    model = str(getattr(provider, "model", "") or "").lower()
    for pattern, raw in MODEL_EFFORT_TABLE:
        if re.search(pattern, model):
            return _record(raw, "table")
    return EffortCapability()


def _rank(level: str) -> int:
    return _WORD_RANK[level]


def _nearest(level: str, words: tuple[str, ...]) -> str:
    """The accepted word nearest ``level``; the lower one on a tie, so a clamp never spends more."""
    want = _rank(level)
    return min(words, key=lambda w: (abs(_WORD_RANK[w] - want), _WORD_RANK[w]))


def _clamp_note(level: str, word: str, *, off_refused: bool) -> str:
    if off_refused:
        return f"clamped: this model cannot turn reasoning off; given its floor, {word}"
    return f"clamped: {level} is not a level this model accepts; given {word}"


def _words(cap: EffortCapability, level: str) -> tuple[str, str, str]:
    """For a style that takes a word: (the word sent or "" for off, the level applied, a note)."""
    words = cap.levels or _DEFAULT_WORDS.get(cap.style, ("none", "low", "medium", "high"))
    off_words = tuple(w for w in words if _WORD_RANK[w] == 0)
    on_words = tuple(w for w in words if _WORD_RANK[w] > 0)
    if level == "none":
        if cap.can_disable and (off_words or cap.style != "reasoning_effort"):
            return (off_words[0] if off_words else ""), "none", ""
        if not on_words:
            return "", "none", ""
        word = on_words[0]
        return word, to_level(word), _clamp_note(level, word, off_refused=True)
    if not on_words:
        return (off_words[0] if off_words else ""), "none", f"clamped: this model has no level above off; {level} not given"
    word = _nearest(level, on_words)
    applied = to_level(word)
    return word, applied, ("" if applied == level else _clamp_note(level, word, off_refused=False))


def _budget_for(cap: EffortCapability, level: str) -> tuple[int | None, str]:
    """The declared reasoning-token budget for ``level`` (None when none is declared), and the level it is for."""
    budgets = dict(cap.budgets or _DEFAULT_BUDGETS.get(cap.style, {}))
    budgets.pop("none", None)
    if not budgets:
        return None, level
    if level in budgets:
        return budgets[level], level
    at = _nearest(level, tuple(budgets))
    return budgets[at], at


def _join(*notes: str) -> str:
    return "; ".join(n for n in notes if n)


def _fit_words_to_budget(cap: EffortCapability, level: str, budget: int, max_tokens: int) -> tuple[str, str]:
    """The highest level at or below ``level`` whose expected reasoning fits ``budget``, and a note."""
    if not budget or not max_tokens or level == "none":
        return level, ""
    shares = cap.shares or DEFAULT_REASONING_SHARES
    for candidate in reversed(LEVELS[1 : LEVELS.index(level) + 1]):
        share = shares.get(candidate)
        if share is not None and share * max_tokens <= budget:
            if candidate == level:
                return level, ""
            return candidate, f"budget: {level} lowered to {candidate} to fit {budget} reasoning tokens"
    return "none", f"budget: {level} lowered to none; {budget} reasoning tokens fit no level"


def _cap_budget(n: int, budget: int, max_tokens: int) -> tuple[int, str]:
    """``n`` held to the caller's budget and strictly below the output limit, and a note for each."""
    notes = []
    if budget and n > budget or (budget and n < 0):
        n = budget
        notes.append(f"budget: reasoning held to {budget} tokens")
    if max_tokens and n >= max_tokens:
        n = max_tokens - 1
        notes.append(f"reasoning budget kept below the output limit, {max_tokens}")
    return n, _join(*notes)


def map_effort(
    level: str,
    capability: EffortCapability,
    *,
    word: str = "",
    max_tokens: int = 0,
    max_reasoning_tokens: int = 0,
) -> tuple[dict[str, Any], str, str]:
    """Request fields for ``level`` on a model with ``capability``: ``(fields, applied_level, note)``.

    ``applied_level`` is the level the model was actually given, "" when nothing was sent. ``note``
    is "" unless that differs from ``level`` or a budget shaped the result; it says why.

    ``word`` is the caller's own word when the level came from one: a model that accepts that exact
    word is sent it unchanged (``minimal`` stays ``minimal``). ``max_tokens`` is the request's output
    limit; a reasoning budget is kept strictly below it. ``max_reasoning_tokens`` is a ceiling on
    reasoning tokens: a budget style sends it, a word style is lowered to the highest level whose
    expected reasoning (``capability.shares`` of the output limit) fits.

    For ``system_line`` the only field is :data:`SYSTEM_LINE`, the text for the shaper to add to the
    system prompt. Pure: the same arguments give the same answer.
    """
    cap = capability
    style = cap.style
    budget = max(0, int(max_reasoning_tokens or 0))
    if style == "none" or style not in STYLES:
        return {}, "", "nothing sent: no effort control is declared for this model"
    if level not in LEVELS:
        raise ValueError(f"unknown effort level {level!r}; levels: {', '.join(LEVELS)}")

    if style in ("reasoning_effort", "anthropic_effort", "gemini_level"):
        fitted, budget_note = _fit_words_to_budget(cap, level, budget, max_tokens)
        sent, applied, note = _words(cap, fitted)
        accepted = cap.levels or ()
        w = (word or "").strip().lower()
        if style == "reasoning_effort" and w and fitted == level and (w in accepted or not accepted) and to_level(w) == level:
            sent, applied, note = w, level, ""
        note = _join(budget_note, note)
        if style == "reasoning_effort":
            return ({"reasoning_effort": sent} if sent else {}), applied, note
        if style == "gemini_level":
            return ({"thinkingConfig": {"thinkingLevel": sent}} if sent else {}), applied, note
        if applied == "none":
            return {"thinking": {"type": "disabled"}}, "none", note
        fields: dict[str, Any] = {"output_config": {"effort": sent}}
        if cap.adaptive:
            fields = {"thinking": {"type": "adaptive"}, **fields}
        return fields, applied, note

    off_refused = level == "none" and not cap.can_disable
    on_level = "low" if off_refused else level

    if style == "anthropic_budget":
        if on_level == "none":
            return {"thinking": {"type": "disabled"}}, "none", ""
        n, at = _budget_for(cap, on_level)
        n, why = _cap_budget(max(_ANTHROPIC_MIN_BUDGET, int(n or 0)), budget, max_tokens)
        if n < _ANTHROPIC_MIN_BUDGET:
            return {"thinking": {"type": "disabled"}}, "none", _join(
                why, f"thinking left off: the least budget is {_ANTHROPIC_MIN_BUDGET} tokens")
        return ({"thinking": {"type": "enabled", "budget_tokens": n}}, at,
                _join(_clamp_note(level, at, off_refused=True) if off_refused else "", why))

    if style == "gemini_budget":
        if on_level == "none":
            return {"thinkingConfig": {"thinkingBudget": 0}}, "none", ""
        declared = dict(cap.budgets or _DEFAULT_BUDGETS["gemini_budget"])
        if off_refused:
            at = min(declared, key=_rank)
            n = declared[at]
        elif on_level in declared or not cap.adaptive:
            n, at = _budget_for(cap, on_level)
        else:
            n, at = -1, on_level  # dynamic: the model sizes its own thinking
        n, why = _cap_budget(int(n), budget, max_tokens) if (n >= 0 or budget) else (n, "")
        return ({"thinkingConfig": {"thinkingBudget": n}}, at,
                _join(_clamp_note(level, at, off_refused=True) if off_refused else "", why))

    if style == "chat_template_kwargs":
        if on_level == "none":
            return {"chat_template_kwargs": {"enable_thinking": False}}, "none", ""
        fields = {"chat_template_kwargs": {"enable_thinking": True}}
        n, _at = _budget_for(cap, on_level) if cap.budgets else (None, on_level)
        why = ""
        if n is not None or budget:
            n, why = _cap_budget(int(n if n is not None else budget), budget, max_tokens)
            if n is not None and n > 0:
                fields["thinking_token_budget"] = n
            if budget and not why:
                why = f"budget: reasoning held to {budget} tokens"
        return fields, on_level, _join(_clamp_note(level, on_level, off_refused=True) if off_refused else "", why)

    if style == "thinking_toggle":
        if on_level == "none":
            return {"thinking": {"type": "disabled"}}, "none", ""
        return ({"thinking": {"type": "enabled"}}, on_level,
                _clamp_note(level, on_level, off_refused=True) if off_refused else "")

    if style == "think":
        if on_level == "none":
            return {"think": False}, "none", ""
        if cap.levels:
            sent, applied, note = _words(cap, level)
            return {"think": sent}, applied, note
        return {"think": True}, on_level, _clamp_note(level, on_level, off_refused=True) if off_refused else ""

    if style == "openrouter":
        if on_level == "none":
            return {"reasoning": {"enabled": False}}, "none", ""
        if cap.budgets or budget:
            n, at = _budget_for(cap, on_level) if cap.budgets else (budget, on_level)
            n, why = _cap_budget(int(n), budget, max_tokens)
            if budget and not why:
                why = f"budget: reasoning held to {budget} tokens"
            return ({"reasoning": {"max_tokens": n, "enabled": True}}, at,
                    _join(_clamp_note(level, at, off_refused=True) if off_refused else "", why))
        sent, applied, note = _words(cap, level)
        return {"reasoning": {"effort": sent, "enabled": True}}, applied, note

    # system_line
    templates = dict(cap.templates or {})
    if not templates:
        return {}, "", "nothing sent: no system-prompt line is declared for this model"
    if level == "none" and not (cap.can_disable and "none" in templates):
        on = tuple(k for k in templates if k != "none")
        if not on:
            return {SYSTEM_LINE: templates["none"]}, "none", ""
        at = min(on, key=_rank)
        return {SYSTEM_LINE: templates[at]}, at, _clamp_note(level, at, off_refused=True)
    if level in templates:
        return {SYSTEM_LINE: templates[level]}, level, ""
    choices = tuple(k for k in templates if (k == "none") == (level == "none")) or tuple(templates)
    at = _nearest(level, choices)
    return {SYSTEM_LINE: templates[at]}, at, _clamp_note(level, at, off_refused=False)


__all__ = [
    "DEFAULT_REASONING_SHARES",
    "LEVELS",
    "MODEL_CLASS_TABLE",
    "MODEL_EFFORT_TABLE",
    "STYLES",
    "SYSTEM_LINE",
    "EffortCapability",
    "capability_for",
    "map_effort",
    "to_level",
]
