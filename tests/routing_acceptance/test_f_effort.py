# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan, the effort axis (spec-routing-strategies C1, C2, C10, C12; ADR-258).

Reasoning effort is decided per question and mapped to each model's own control.

- EF-1: one vocabulary. The plan's effort is one of five levels; a caller's word maps in.
- EF-2: a capability record per model, from the provider's config, else a table of model-name
  patterns; an unknown model takes nothing.
- EF-3: effort is mapped, not passed: one pure function, one payload per style, clamps noted.
- EF-4: the effort seat is a rule: an explicit choice wins, else the kind of work; one level for
  the whole user turn.
- EF-5: the policy is data: a kinds-of-work table and a ceiling, validated, overridable.
- EF-6: the plan records the effort axis, and the trace's ``route`` carries it.
- EF-7: a thinking model gets room, never above the provider's declared maximum.
- EF-8: each decision leaves a content-free row, in the typed-decision record's own terms
  (spec-decision-providers D1, D2, D4, D5), so a classifier or a gate reads it unchanged later.
- EF-9: the mapping depends on the model: the row names a model class, effort is mapped after the
  model is chosen, and a fallback to another model is mapped again.
- EF-10: a token budget is an input: it sets a budget-style control, lowers an effort-word one, and
  stays strictly below the output limit.
"""

from __future__ import annotations

import inspect
import json
from unittest.mock import MagicMock, patch

import pytest

from axiom.infra.tracing.in_memory_provider import InMemoryTraceProvider
from axiom.llm import gateway as gw
from tests.test_gateway import _gateway_with_providers

_MESSAGES = [{"role": "user", "content": "hi"}]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "axiom.extensions.builtins.settings.store.SettingsStore.get",
        lambda self, key, default=None: default,
    )
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setenv("AXIOM_ACTOR", "@casey:site")
    monkeypatch.setattr("axiom.infra.routing_audit._AUDIT_PATH", tmp_path / "routing_audit.jsonl")


def _cap(**kw):
    from axiom.llm.effort import EffortCapability

    return EffortCapability(**kw)


def _decision(level, rule="strategy_kind", kind="analysis", word=""):
    from axiom.llm.effort_seat import EffortDecision

    return EffortDecision(level=level, rule=rule, kind=kind, strategy="balanced", version="1", word=word)


# ---------------------------------------------------------------------------
# EF-1
# ---------------------------------------------------------------------------


def test_ef_1_the_plan_speaks_five_levels_and_a_callers_word_maps_in():
    from axiom.llm.effort import LEVELS, to_level
    from axiom.llm.reasoning import reasoning_effort_of

    assert LEVELS == ("none", "low", "medium", "high", "max")
    assert [to_level(w) for w in ("minimal", "xhigh", "off", "OFF", " High ")] == [
        "low", "max", "none", "none", "high",
    ]
    assert [to_level(w) for w in LEVELS] == list(LEVELS)
    assert to_level("") == "" and to_level("loud") == "" and to_level(None) == ""
    # every value a request could send before is still accepted, and the plan's own words are too
    for word in ("none", "minimal", "low", "medium", "high", "xhigh", "max", "off"):
        assert reasoning_effort_of(word) == (word, None), word
    assert reasoning_effort_of("loud")[1]


# ---------------------------------------------------------------------------
# EF-2
# ---------------------------------------------------------------------------


def test_ef_2_a_capability_record_comes_from_config_then_the_table_then_nothing(tmp_path, monkeypatch):
    from axiom.llm.effort import MODEL_EFFORT_TABLE, STYLES, EffortCapability, capability_for

    # declared in the provider's config: the record's own table
    p = gw.LLMProvider(
        name="p", endpoint="http://localhost:8000/v1", model="site-alias", api_key_env="",
        reasoning={"style": "chat_template_kwargs", "can_disable": True, "budgets": {"low": 512, "high": 4096},
                   "spends_output": True, "output_multiplier": 3},
    )
    cap = capability_for(p)
    assert isinstance(cap, EffortCapability) and cap.source == "config"
    assert (cap.style, cap.can_disable, cap.budgets, cap.spends_output, cap.output_multiplier) == (
        "chat_template_kwargs", True, {"low": 512, "high": 4096}, True, 3.0,
    )
    # the older field still declares the style
    legacy = gw.LLMProvider(name="p", endpoint="http://x/v1", model="site-alias", api_key_env="",
                            reasoning_param="reasoning_effort")
    assert capability_for(legacy).style == "reasoning_effort" and capability_for(legacy).source == "config"
    assert capability_for(gw.LLMProvider(name="p", endpoint="http://x/v1", model="gpt-5.4", api_key_env="",
                                         reasoning_param="none")).style == "none"
    # config silent: the table, keyed on model-name patterns, is data in one module
    assert isinstance(MODEL_EFFORT_TABLE, tuple) and all(isinstance(row[1], dict) for row in MODEL_EFFORT_TABLE)
    assert {row[1]["style"] for row in MODEL_EFFORT_TABLE} <= set(STYLES)

    def named(model):
        return capability_for(gw.LLMProvider(name="p", endpoint="http://x/v1", model=model, api_key_env=""))

    assert (named("gpt-5.4").style, named("gpt-5.4").source) == ("reasoning_effort", "table")
    assert named("@slug/gpt-6-luna").style == "reasoning_effort"
    assert named("o3-mini").can_disable is False
    assert named("claude-opus-5-5").style == "anthropic_effort" and named("claude-opus-5-5").can_disable is False
    assert named("claude-haiku-4-5").style == "anthropic_budget"
    assert named("gpt-oss:20b").style == "system_line" and named("gpt-oss:20b").can_disable is False
    assert named("deepseek-chat").style == "thinking_toggle"
    assert named("gemini-3-pro").style == "gemini_level"
    # an unknown model takes nothing
    unknown = named("site-alias")
    assert (unknown.style, unknown.source) == ("none", "unknown")
    # a record that names an unknown style or level is refused in words
    with pytest.raises(ValueError, match="style"):
        capability_for(gw.LLMProvider(name="p", endpoint="http://x/v1", model="m", api_key_env="",
                                      reasoning={"style": "telepathy"}))

    # and the table is read from llm-providers.toml
    import socket

    real = socket.create_connection
    monkeypatch.setattr(socket, "create_connection",
                        lambda addr, *a, **k: (_ for _ in ()).throw(OSError("no local model in tests"))
                        if tuple(addr)[1] == 8080 else real(addr, *a, **k))
    (tmp_path / "llm-providers.toml").write_text(
        '[[gateway.providers]]\nname = "site"\nendpoint = "http://localhost:8000/v1"\nmodel = "site-alias"\n'
        'max_output_tokens = 8192\n[gateway.providers.reasoning]\nstyle = "reasoning_effort"\n'
        'levels = ["low", "medium", "high"]\ncan_disable = false\n', encoding="utf-8")
    site = next(p for p in gw.Gateway(config_dir=tmp_path).providers if p.name == "site")
    assert site.max_output_tokens == 8192
    assert (capability_for(site).levels, capability_for(site).can_disable) == (("low", "medium", "high"), False)


# ---------------------------------------------------------------------------
# EF-3
# ---------------------------------------------------------------------------

_OPENAI_WORDS = ("none", "minimal", "low", "medium", "high", "xhigh")
_HARMONY = {"low": "Reasoning: low", "medium": "Reasoning: medium", "high": "Reasoning: high"}

EF3_CASES = [
    # (id, level, capability, fields, applied, a word the note must hold or "")
    ("openai", "medium", dict(style="reasoning_effort", levels=_OPENAI_WORDS), {"reasoning_effort": "medium"}, "medium", ""),
    ("openai-max-is-xhigh", "max", dict(style="reasoning_effort", levels=_OPENAI_WORDS), {"reasoning_effort": "xhigh"}, "max", ""),
    ("openai-max-clamps-to-high", "max", dict(style="reasoning_effort", levels=("low", "medium", "high")),
     {"reasoning_effort": "high"}, "high", "clamped"),
    ("openai-no-off-gets-the-floor", "none", dict(style="reasoning_effort", levels=("minimal", "low", "medium", "high"),
                                                   can_disable=False), {"reasoning_effort": "minimal"}, "low", "off"),
    ("xai-floor", "none", dict(style="reasoning_effort", levels=("low", "medium", "high"), can_disable=False),
     {"reasoning_effort": "low"}, "low", "off"),
    ("mistral-two-words", "medium", dict(style="reasoning_effort", levels=("none", "high")),
     {"reasoning_effort": "high"}, "high", "clamped"),
    ("anthropic-effort", "high", dict(style="anthropic_effort", levels=("low", "medium", "high", "xhigh", "max"), adaptive=True),
     {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}, "high", ""),
    ("anthropic-effort-max", "max", dict(style="anthropic_effort", levels=("low", "medium", "high", "xhigh", "max")),
     {"output_config": {"effort": "max"}}, "max", ""),
    ("anthropic-effort-off", "none", dict(style="anthropic_effort", levels=("low", "medium", "high", "max")),
     {"thinking": {"type": "disabled"}}, "none", ""),
    ("anthropic-effort-cannot-disable", "none", dict(style="anthropic_effort", levels=("low", "medium", "high"),
                                                      can_disable=False), {"output_config": {"effort": "low"}}, "low", "off"),
    ("anthropic-budget", "medium", dict(style="anthropic_budget", budgets={"low": 1024, "medium": 4096, "high": 16000}),
     {"thinking": {"type": "enabled", "budget_tokens": 4096}}, "medium", ""),
    ("anthropic-budget-min", "low", dict(style="anthropic_budget", budgets={"low": 200}),
     {"thinking": {"type": "enabled", "budget_tokens": 1024}}, "low", ""),
    ("anthropic-budget-off", "none", dict(style="anthropic_budget"), {"thinking": {"type": "disabled"}}, "none", ""),
    ("gemini-level", "low", dict(style="gemini_level", levels=("minimal", "low", "medium", "high")),
     {"thinkingConfig": {"thinkingLevel": "low"}}, "low", ""),
    ("gemini-level-no-off", "none", dict(style="gemini_level", levels=("minimal", "low", "medium", "high"),
                                         can_disable=False), {"thinkingConfig": {"thinkingLevel": "minimal"}}, "low", "off"),
    ("gemini-budget", "medium", dict(style="gemini_budget", budgets={"low": 1024, "medium": 8192, "high": 24576}),
     {"thinkingConfig": {"thinkingBudget": 8192}}, "medium", ""),
    ("gemini-budget-off", "none", dict(style="gemini_budget", budgets={"low": 1024}),
     {"thinkingConfig": {"thinkingBudget": 0}}, "none", ""),
    ("gemini-budget-no-off", "none", dict(style="gemini_budget", budgets={"low": 128, "high": 8192}, can_disable=False),
     {"thinkingConfig": {"thinkingBudget": 128}}, "low", "off"),
    ("gemini-budget-dynamic", "max", dict(style="gemini_budget", budgets={"low": 1024, "high": 8192}, adaptive=True),
     {"thinkingConfig": {"thinkingBudget": -1}}, "max", ""),
    ("template-off", "none", dict(style="chat_template_kwargs"), {"chat_template_kwargs": {"enable_thinking": False}}, "none", ""),
    ("template-on", "high", dict(style="chat_template_kwargs"), {"chat_template_kwargs": {"enable_thinking": True}}, "high", ""),
    ("template-budget", "low", dict(style="chat_template_kwargs", budgets={"low": 512, "high": 4096}),
     {"chat_template_kwargs": {"enable_thinking": True}, "thinking_token_budget": 512}, "low", ""),
    ("toggle-on", "medium", dict(style="thinking_toggle"), {"thinking": {"type": "enabled"}}, "medium", ""),
    ("toggle-off", "none", dict(style="thinking_toggle"), {"thinking": {"type": "disabled"}}, "none", ""),
    ("think-bool", "medium", dict(style="think"), {"think": True}, "medium", ""),
    ("think-off", "none", dict(style="think"), {"think": False}, "none", ""),
    ("think-word", "max", dict(style="think", levels=("low", "medium", "high")), {"think": "high"}, "high", "clamped"),
    ("openrouter-effort", "medium", dict(style="openrouter"), {"reasoning": {"effort": "medium", "enabled": True}}, "medium", ""),
    ("openrouter-budget", "high", dict(style="openrouter", budgets={"low": 1024, "high": 8000}),
     {"reasoning": {"max_tokens": 8000, "enabled": True}}, "high", ""),
    ("openrouter-off", "none", dict(style="openrouter"), {"reasoning": {"enabled": False}}, "none", ""),
    ("system-line", "medium", dict(style="system_line", templates=_HARMONY, can_disable=False),
     {"system_line": "Reasoning: medium"}, "medium", ""),
    ("system-line-no-off", "none", dict(style="system_line", templates=_HARMONY, can_disable=False),
     {"system_line": "Reasoning: low"}, "low", "off"),
    ("system-line-switch", "none", dict(style="system_line", templates={"none": "/no_think", "low": "/think"}),
     {"system_line": "/no_think"}, "none", ""),
    ("system-line-switch-on", "high", dict(style="system_line", templates={"none": "detailed thinking off",
                                                                          "low": "detailed thinking on"}),
     {"system_line": "detailed thinking on"}, "low", "clamped"),
    ("none", "high", dict(style="none"), {}, "", "nothing"),
]


@pytest.mark.parametrize("level, cap, fields, applied, noted", [c[1:] for c in EF3_CASES], ids=[c[0] for c in EF3_CASES])
def test_ef_3_effort_is_mapped_to_the_models_own_control(level, cap, fields, applied, noted):
    from axiom.llm.effort import map_effort

    got_fields, got_applied, note = map_effort(level, _cap(**cap))
    assert got_fields == fields
    assert got_applied == applied
    assert (noted in note) if noted else note == "", note


def test_ef_3_the_mapping_is_pure_and_a_budget_stays_below_the_output_limit():
    from axiom.llm.effort import map_effort

    cap = _cap(style="anthropic_budget", budgets={"high": 16000})
    assert map_effort("high", cap) == map_effort("high", cap)
    fields, applied, note = map_effort("high", cap, max_tokens=4096)
    assert fields == {"thinking": {"type": "enabled", "budget_tokens": 4095}} and applied == "high" and "below" in note
    # no room for the least budget: thinking stays off, and the note says so
    fields, applied, note = map_effort("low", cap, max_tokens=1000)
    assert fields == {"thinking": {"type": "disabled"}} and applied == "none" and note


def test_ef_3_the_shaper_uses_the_mapping_and_records_the_clamp(monkeypatch):
    from axiom.llm import shaper

    assert "map_effort(" in inspect.getsource(shaper)
    p = gw.LLMProvider(name="p", endpoint="http://x/v1", model="site-alias", api_key_env="",
                       reasoning={"style": "reasoning_effort", "levels": ["low", "medium", "high"], "can_disable": False})
    s = shaper.shape_openai(p, _MESSAGES, "sys", None, 100, effort=_decision("none", kind="conversation"))
    assert s.payload["reasoning_effort"] == "low"
    assert (s.effort.level, s.effort.applied, s.effort.kind) == ("none", "low", "conversation")
    assert "off" in s.effort.note
    # a system line is added to the system prompt by the shaper, nowhere else
    oss = gw.LLMProvider(name="p", endpoint="http://x/v1", model="gpt-oss:20b", api_key_env="")
    s = shaper.shape_openai(oss, _MESSAGES, "sys", None, 100, effort=_decision("high"))
    assert s.payload["messages"][0] == {"role": "system", "content": "sys\n\nReasoning: high"}
    assert "reasoning_effort" not in s.payload
    # a style this wire format cannot carry sends nothing and says so
    claude = gw.LLMProvider(name="p", endpoint="http://proxy/v1", model="claude-opus-5-5", api_key_env="")
    s = shaper.shape_openai(claude, _MESSAGES, "sys", None, 100, effort=_decision("high"))
    assert not ({"thinking", "output_config", "reasoning_effort"} & set(s.payload))
    assert s.effort.applied == "" and "wire" in s.effort.note
    # the Anthropic format carries its own style
    fields, max_tokens, axis = shaper.anthropic_effort(
        gw.LLMProvider(name="c", endpoint="https://api.anthropic.com/v1", model="claude-opus-5-5", api_key_env=""),
        4096, _decision("none", kind="conversation"),
    )
    assert fields == {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}}
    assert axis.applied == "low" and max_tokens == 4096


def test_ef_3_with_no_decision_the_request_is_shaped_as_before():
    from axiom.llm.shaper import shape_openai

    p = gw.LLMProvider(name="p", endpoint="http://x/v1", model="gpt-5.4", api_key_env="", reasoning_effort="minimal")
    assert shape_openai(p, _MESSAGES, "", None, 100).payload["reasoning_effort"] == "minimal"
    assert shape_openai(p, _MESSAGES, "", None, 100, reasoning_effort="high").payload["reasoning_effort"] == "high"
    q = gw.LLMProvider(name="p", endpoint="http://x/v1", model="qwen3.6", api_key_env="")
    assert "reasoning_effort" not in shape_openai(q, _MESSAGES, "", None, 100, reasoning_effort="low").payload


# ---------------------------------------------------------------------------
# EF-4
# ---------------------------------------------------------------------------

EF4_CASES = [
    ("Good morning", "conversation", "conversation", "none"),
    ("thanks!", "conversation", "conversation", "none"),
    ("show the average temperature for last week", "data", "data_lookup", "none"),
    ("what does the handbook say about leave?", "documents", "everyday_question", "low"),
    ("which room is the meeting in", "documents", "everyday_question", "low"),
    ("compare the two vendor proposals and give the trade-offs", "documents", "analysis", "medium"),
    ("explain why the second run was slower than the first", "documents", "analysis", "medium"),
    ("write a python function that merges two sorted lists", "documents", "code", "medium"),
    ("why does this traceback happen when I call load()?", "documents", "code", "medium"),
    ("prove that the sum of two even numbers is even", "documents", "hard_reasoning", "high"),
    ("derive the closed form of this recurrence step by step", "documents", "hard_reasoning", "high"),
    ("plan a three-phase migration of the service with a rollback at each step", "documents", "hard_reasoning", "high"),
    ("show a chart of load versus time", "data", "data_lookup", "none"),
]


@pytest.mark.parametrize("question, question_kind, kind, level", EF4_CASES)
def test_ef_4_the_kind_of_work_decides_the_level(question, question_kind, kind, level):
    from axiom.llm.effort_seat import decide_effort

    d = decide_effort(question, question_kind=question_kind)
    assert (d.kind, d.level, d.rule) == (kind, level, "strategy_kind")


def test_ef_4_a_long_question_with_many_constraints_is_analysis():
    from axiom.llm.effort_seat import decide_effort

    long = ("We need a venue that seats forty, is within ten minutes of the station, has step-free access, "
            "costs under two thousand for the day, allows outside catering, and is free on either the third "
            "or the tenth; it must also have two breakout rooms and parking for six. Which of the options fits?")
    assert decide_effort(long, question_kind="documents").kind == "analysis"


def test_ef_4_an_explicit_choice_always_wins_and_no_model_is_called():
    from axiom.llm import effort_seat
    from axiom.llm.effort_seat import decide_effort

    d = decide_effort("Good morning", question_kind="conversation", request="xhigh")
    assert (d.level, d.rule, d.word, d.kind) == ("max", "request", "xhigh", "conversation")
    d = decide_effort("prove it", question_kind="documents", session="off")
    assert (d.level, d.rule) == ("none", "session")
    d = decide_effort("prove it", question_kind="documents", request="low", session="high")
    assert (d.level, d.rule) == ("low", "request")
    # off: only an explicit choice is a decision; otherwise the provider's own default stands
    d = decide_effort("prove it", question_kind="documents", enabled=False)
    assert (d.level, d.rule, d.kind) == ("", "provider_default", "hard_reasoning")
    assert decide_effort("prove it", enabled=False, request="high").rule == "request"
    src = inspect.getsource(effort_seat)
    assert "gateway" not in src and "complete(" not in src and "requests" not in src


def test_ef_4_a_tool_result_round_keeps_the_user_turns_level(monkeypatch):
    """One decision per user turn: a later round of the same turn sends the same effort."""
    g = _gateway_with_providers([gw.LLMProvider(
        name="p", endpoint="http://x/v1", model="site-alias", api_key_env="", use_for=["chat"],
        reasoning={"style": "reasoning_effort", "levels": ["none", "low", "medium", "high"]})], monkeypatch)
    sent: list[dict] = []

    def post(requests_mod, url, payload, headers, *a, **kw):
        sent.append(payload)
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
        return resp

    monkeypatch.setattr(gw, "_post_with_affinity", post)
    first = [{"role": "user", "content": "Good morning"}]
    later = [*first, {"role": "assistant", "content": "calling a tool"},
             {"role": "user", "content": "tool result: prove and derive and plan a migration step by step"}]
    with g.effort(_decision("none", kind="conversation")):
        g._call_openai_with_tools(g.providers[0], first, "", None, 64)
        g._call_openai_with_tools(g.providers[0], later, "", None, 64)
    assert [p["reasoning_effort"] for p in sent] == ["none", "none"]
    # outside the turn's calls nothing is carried over
    g._call_openai_with_tools(g.providers[0], first, "", None, 64)
    assert "reasoning_effort" not in sent[-1]

    # and the chat agent decides once, where the user turn opens, then hands every model call that decision
    from axiom.extensions.builtins.chat import agent

    src = inspect.getsource(agent.ChatAgent)
    assert src.count("self._decide_effort(") == 1
    import re

    for call in ("_streaming_turn", "_non_streaming_turn", "_raw_turn"):
        held = rf"with self\._with_effort\(scope=scope\):\n\s+(?:response = |return )self\.{call}\("
        assert re.search(held, src), call


# ---------------------------------------------------------------------------
# EF-5
# ---------------------------------------------------------------------------


def test_ef_5_the_policy_is_a_validated_table_and_a_ceiling_only_lowers():
    from axiom.llm.effort import LEVELS
    from axiom.llm.effort_seat import DEFAULT_STRATEGY, KINDS, decide_effort, load_strategy

    # shipped as data
    assert DEFAULT_STRATEGY["name"] and DEFAULT_STRATEGY["version"]
    assert set(DEFAULT_STRATEGY["kinds"]) == set(KINDS)
    assert all(row["effort"] in LEVELS for row in DEFAULT_STRATEGY["kinds"].values())
    from axiom.infra.agent_declaration import MODEL_CLASSES

    assert all(row["model_class"] in MODEL_CLASSES for row in DEFAULT_STRATEGY["kinds"].values())
    shipped = load_strategy()
    assert shipped.effort_for("conversation") == "none" and shipped.effort_for("hard_reasoning") == "high"

    # overridable by settings: only the differences are stored
    custom = load_strategy({"kinds": {"everyday_question": "medium"}, "ceiling": "medium"})
    assert custom.effort_for("everyday_question") == "medium"
    assert custom.effort_for("conversation") == "none"
    d = decide_effort("prove that 2 is prime", question_kind="documents", strategy=custom)
    assert (d.level, d.kind) == ("medium", "hard_reasoning")  # the ceiling lowered high
    assert decide_effort("Good morning", question_kind="conversation", strategy=custom).level == "none"  # never raises
    assert decide_effort("hi", question_kind="conversation", request="max", strategy=custom).level == "medium"
    assert (d.strategy, d.version) == (custom.name, custom.version) and custom.name != shipped.name

    # an unknown kind or level is refused, in words
    with pytest.raises(ValueError, match="unknown kind of work 'poetry'"):
        load_strategy({"kinds": {"poetry": "low"}})
    with pytest.raises(ValueError, match="unknown effort level 'loud'"):
        load_strategy({"kinds": {"analysis": "loud"}})
    with pytest.raises(ValueError, match="unknown effort level 'loud'"):
        load_strategy({"ceiling": "loud"})
    with pytest.raises(ValueError, match="unknown model class 'genius'"):
        load_strategy({"kinds": {"analysis": {"model_class": "genius"}}})
    with pytest.raises(ValueError, match="unknown field 'colour'"):
        load_strategy({"kinds": {"analysis": {"colour": "red"}}})
    # a row may change only part of the shipped row
    part = load_strategy({"kinds": {"analysis": {"max_reasoning_tokens": 2000}}})
    assert part.row("analysis") == {"model_class": "smart", "effort": "medium", "max_reasoning_tokens": 2000}


def test_ef_5_the_switch_and_the_table_are_settings_and_the_providers_default_still_stands(monkeypatch):
    from axiom.extensions.builtins.settings.store import _DEFAULTS
    from axiom.llm.effort_seat import decide_from_settings
    from axiom.llm.shaper import shape_openai

    assert _DEFAULTS["routing.effort.decide"] is True
    assert _DEFAULTS["routing.effort.kinds"] == {} and _DEFAULTS["routing.effort.ceiling"] == ""

    values = {"routing.effort.decide": False}
    monkeypatch.setattr("axiom.extensions.builtins.settings.store.SettingsStore.get",
                        lambda self, key, default=None: values.get(key, default))
    off = decide_from_settings("prove it step by step", question_kind="documents")
    assert (off.level, off.rule) == ("", "provider_default")
    # with no strategy row applied, the provider's static setting is sent exactly as before
    p = gw.LLMProvider(name="p", endpoint="http://x/v1", model="qwen3.6", api_key_env="",
                       reasoning_param="chat_template_kwargs", reasoning_effort="none")
    s = shape_openai(p, _MESSAGES, "", None, 100, effort=off)
    assert s.payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert (s.effort.rule, s.effort.level, s.effort.applied) == ("provider_default", "none", "none")

    values.update({"routing.effort.decide": True, "routing.effort.kinds": {"hard_reasoning": "max"}})
    assert decide_from_settings("prove it step by step", question_kind="documents").level == "max"
    # a table that does not validate never costs a turn: the shipped table decides, and the reason is logged
    values["routing.effort.kinds"] = {"poetry": "low"}
    assert decide_from_settings("prove it step by step", question_kind="documents").level == "high"


# ---------------------------------------------------------------------------
# EF-6
# ---------------------------------------------------------------------------


def _traced(monkeypatch, reply_usage=None):
    monkeypatch.setenv("CA_FAKE_KEY", "sk-test-not-real")
    with patch.object(gw.Gateway, "_load_config", lambda self: None):
        g = gw.Gateway()
    g.providers = [gw.LLMProvider(
        name="site-model", endpoint="https://llm.example.internal/v1", model="site-alias", uid="u1",
        api_key_env="CA_FAKE_KEY", priority=1, use_for=["chat", "fallback"], routing_tier="public",
        reasoning={"style": "reasoning_effort", "levels": ["low", "medium", "high"], "can_disable": False},
    )]
    mem = InMemoryTraceProvider()
    g.set_tracer(mem)

    def post(requests_mod, url, payload, headers, *a, **kw):
        resp = MagicMock()
        resp.json.return_value = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": reply_usage or {"prompt_tokens": 11, "completion_tokens": 7},
        }
        return resp

    monkeypatch.setattr(gw, "_post_with_affinity", post)
    monkeypatch.setattr(gw, "_post_with_rate_limit_retry", lambda m, u, p, h, *a, **kw: post(m, u, p, h, *a, **kw))
    return g, mem


def test_ef_6_the_plan_records_the_effort_axis_and_the_trace_carries_it(monkeypatch):
    from axiom.llm.route_plan import EFFORT_RULES, UNRECORDED, EffortAxis, RoutePlan
    from axiom.llm.trace_contract import close_metadata

    assert set(EFFORT_RULES) >= {"request", "session", "strategy_kind", "provider_default", "none", "unrecorded"}
    axis = EffortAxis(level="none", rule="strategy_kind", kind="conversation", applied="low",
                      note="clamped", strategy="balanced", strategy_version="1", model="m", model_class="simple")
    plan = RoutePlan("p", "m", "priority", effort=axis).to_dict()
    assert plan["effort"] == {
        "level": "none", "rule": "strategy_kind", "kind": "conversation", "applied": "low", "note": "clamped",
        "lowered_by": "", "max_reasoning_tokens": None, "model": "m", "strategy": {"name": "balanced", "version": "1"},
    }
    # the row's model class is on the plan (C1), and the plan says it was asked for, not applied (C14)
    assert plan["model_class"] == "simple" and plan["applied"] == {"effort": "applied", "model_class": "requested"}
    assert RoutePlan("p", "m", "priority").to_dict()["effort"]["rule"] == "unrecorded"
    assert UNRECORDED["effort"] == {"level": "", "rule": "unrecorded", "kind": "", "applied": "", "note": "",
                                    "lowered_by": "", "max_reasoning_tokens": None, "model": "",
                                    "strategy": {"name": "", "version": ""}}
    assert UNRECORDED["model_class"] == "" and UNRECORDED["applied"] == {}
    blank = close_metadata(provider="", model="", error=None, ttft_ms=None, total_ms=0, input_tokens=0,
                           output_tokens=0, cache_read_tokens=None, cache_write_tokens=None, grounded=None)
    assert blank["route"]["effort"]["rule"] == "unrecorded"

    g, mem = _traced(monkeypatch)
    with g.turn(surface="app"), g.effort(_decision("none", kind="conversation")):
        g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="public")
    [trace] = mem.traces
    [gen] = mem.get_generations(trace["id"])
    effort = gen["metadata"]["route"]["effort"]
    assert effort["level"] == "none" and effort["applied"] == "low" and effort["rule"] == "strategy_kind"
    assert effort["kind"] == "conversation" and effort["strategy"] == {"name": "balanced", "version": "1"}
    assert "off" in effort["note"]
    assert gen["metadata"]["route"]["provider"] == "site-model"


def test_ef_6_the_turn_timings_line_names_the_effort():
    from axiom.extensions.builtins.chat.turn_timings import summary_line

    line = summary_line({"model": 20, "model_calls": 1, "total": 25}, "s1", effort="low")
    assert line == "chat turn timings: model=20ms model_calls=1 effort=low total=25ms session=s1"
    assert "effort" not in summary_line({"model": 20, "total": 25}, "s1")


# ---------------------------------------------------------------------------
# EF-7
# ---------------------------------------------------------------------------


def test_ef_7_a_thinking_model_gets_room_up_to_the_declared_maximum():
    from axiom.llm.shaper import shape_openai

    def provider(maximum, **reasoning):
        return gw.LLMProvider(
            name="p", endpoint="http://x/v1", model="site-alias", api_key_env="", max_output_tokens=maximum,
            reasoning={"style": "chat_template_kwargs", "spends_output": True, "output_multiplier": 3, **reasoning})

    assert shape_openai(provider(16000), _MESSAGES, "", None, 4096, effort=_decision("medium")).payload["max_tokens"] == 12288
    # never above the provider's declared maximum
    assert shape_openai(provider(8192), _MESSAGES, "", None, 4096, effort=_decision("medium")).payload["max_tokens"] == 8192
    # effort none: no reasoning to make room for
    assert shape_openai(provider(16000), _MESSAGES, "", None, 4096, effort=_decision("none")).payload["max_tokens"] == 4096
    # a model whose reasoning does not spend output tokens keeps its limit
    assert shape_openai(provider(16000, spends_output=False), _MESSAGES, "", None, 4096,
                        effort=_decision("high")).payload["max_tokens"] == 4096
    # no declared maximum: the limit is not raised, and the record says why
    s = shape_openai(provider(0), _MESSAGES, "", None, 4096, effort=_decision("high"))
    assert s.payload["max_tokens"] == 4096 and "maximum" in s.effort.note
    # the multiplier params.py already holds is the default
    from axiom.llm import params
    from axiom.llm.effort import capability_for

    p = gw.LLMProvider(name="p", endpoint="http://x/v1", model="m", api_key_env="",
                       reasoning={"style": "thinking_toggle", "spends_output": True})
    assert capability_for(p).output_multiplier == params._THINKING_MODEL_TOKEN_MULTIPLIER


# ---------------------------------------------------------------------------
# EF-8
# ---------------------------------------------------------------------------


def test_ef_8_each_decision_leaves_a_content_free_row(monkeypatch, tmp_path):
    from axiom.infra import routing_audit
    from axiom.llm.effort import LEVELS
    from axiom.llm.effort_seat import decide_effort

    question = "prove that the zebra-crossing lemma holds for every quokka"
    g, _mem = _traced(monkeypatch)
    with g.turn(surface="app"), g.effort(decide_effort(question, question_kind="documents")):
        g.complete_with_tools([{"role": "user", "content": question}], system="s", routing_tier="public")

    def rows():
        lines = routing_audit.audit_path().read_text(encoding="utf-8").splitlines()
        return [r for r in map(json.loads, lines) if r.get("record") == "decision"]

    [row] = rows()
    # the typed-decision record's own terms (spec-decision-providers D1, D2, D4, D5)
    assert (row["seat_id"], row["decision_type"], row["options"]) == ("effort", "choose", list(LEVELS))
    assert row["option"] == "high" and row["option"] in row["options"]
    assert row["decider"] == {"provider_id": "rule", "rule": "strategy_kind", "model_version": ""}
    assert row["confidence"] is None and row["distribution"] is None and row["evidence_refs"] == []
    assert row["standing"] == {"mode": "active", "gate_version": ""}
    assert row["candidates"] == [] and row["disagreements"] == []
    assert row["strategy"] == {"name": "balanced", "version": "1"}
    # what this seat adds: the kind of work, the row's class, what the model was sent, the tokens
    assert (row["kind"], row["model_class"], row["applied"], row["note"]) == ("hard_reasoning", "smartest", "high", "")
    assert (row["provider"], row["model"]) == ("site-model", "site-alias")
    assert (row["input_tokens"], row["output_tokens"]) == (11, 7)
    assert row["lowered_by"] == "" and row["max_reasoning_tokens"] is None
    # a graded outcome is attached later by the decision's id; none is claimed now
    assert row["outcome"] is None and len(row["decision_id"]) >= 16
    assert set(row) == {
        "timestamp", "record", "decision_id", "session_id", "seat_id", "decision_type", "options", "option",
        "decider", "confidence", "distribution", "evidence_refs", "standing", "candidates", "disagreements",
        "strategy", "kind", "model_class", "applied", "note", "lowered_by", "max_reasoning_tokens", "provider",
        "model", "input_tokens", "output_tokens", "outcome",
    }
    text = json.dumps(row).lower()
    for word in ("zebra", "quokka", "lemma", "prove"):
        assert word not in text
    # a call nobody made a decision for leaves no row
    g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="public")
    assert len(rows()) == 1
    # an outcome graded later joins by the id and changes no earlier line
    assert routing_audit.log_decision_outcome(row["decision_id"], "redo", seat_id="effort") is True
    lines = [json.loads(x) for x in routing_audit.audit_path().read_text(encoding="utf-8").splitlines()]
    assert lines[-1]["record"] == "decision_outcome" and lines[-1]["decision_id"] == row["decision_id"]
    assert lines[-1]["outcome"] == "redo" and rows() == [row]


# ---------------------------------------------------------------------------
# EF-9
# ---------------------------------------------------------------------------


def test_ef_9_the_same_decision_maps_differently_on_each_model_and_again_on_a_fallback(monkeypatch):
    from axiom.llm.effort_seat import decide_effort
    from axiom.llm.shaper import shape_openai

    d = decide_effort("Good morning", question_kind="conversation")
    assert (d.kind, d.model_class, d.level) == ("conversation", "simple", "none")
    assert decide_effort("prove it step by step", question_kind="documents").model_class == "smartest"
    # the decision names no model: the same decision is mapped against whichever model is chosen
    assert not hasattr(d, "model") and not hasattr(d, "provider")

    def provider(name, **reasoning):
        return gw.LLMProvider(name=name, endpoint=f"https://{name}.example.internal/v1", model=f"{name}-alias",
                              uid=name, api_key_env="FAKE_KEY", priority=1 if name == "first" else 2,
                              use_for=["chat", "fallback"], routing_tier="public", reasoning=reasoning)

    first = provider("first", style="chat_template_kwargs")
    second = provider("second", style="reasoning_effort", levels=["low", "medium", "high"], can_disable=False)
    a, b = (shape_openai(p, _MESSAGES, "", None, 64, effort=d) for p in (first, second))
    assert a.payload["chat_template_kwargs"] == {"enable_thinking": False} and a.effort.applied == "none"
    assert b.payload["reasoning_effort"] == "low" and b.effort.applied == "low" and "off" in b.effort.note
    assert (a.effort.model, b.effort.model) == ("first-alias", "second-alias")
    assert a.effort.model_class == b.effort.model_class == "simple"

    # a fallback mid-turn: the first model fails, the second answers, and the effort is mapped again for it
    g = _gateway_with_providers([first, second], monkeypatch)
    mem = InMemoryTraceProvider()
    g.set_tracer(mem)
    sent: list[tuple[str, dict]] = []

    def post(requests_mod, url, payload, headers, *a, **kw):
        sent.append((url, payload))
        if "first" in url:
            raise ConnectionError("down")
        resp = MagicMock()
        resp.json.return_value = {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": {}}
        return resp

    monkeypatch.setattr(gw, "_post_with_affinity", post)
    monkeypatch.setattr(gw, "_post_with_rate_limit_retry", lambda m, u, p, h, *a, **kw: post(m, u, p, h, *a, **kw))
    with g.turn(surface="app"), g.effort(d):
        out = g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="public")
        axis = g._turn_state().route.effort
    assert out.success and out.provider == "second"
    by_host = {("first" if "first" in url else "second"): payload for url, payload in sent}
    assert by_host["first"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert by_host["second"]["reasoning_effort"] == "low" and "chat_template_kwargs" not in by_host["second"]
    # the clamp on the fallback is what the plan and the trace record
    assert (axis.model, axis.applied, axis.level) == ("second-alias", "low", "none") and "off" in axis.note
    efforts = [mem.get_generations(t["id"])[0]["metadata"]["route"]["effort"] for t in mem.traces]
    assert [(e["model"], e["applied"]) for e in efforts] == [("first-alias", "none"), ("second-alias", "low")]
    # the class is recorded as asked for; this slice builds no selector for it
    route = mem.get_generations(mem.traces[-1]["id"])[0]["metadata"]["route"]
    assert route["model_class"] == "simple" and route["applied"]["model_class"] == "requested"


# ---------------------------------------------------------------------------
# EF-10
# ---------------------------------------------------------------------------

EF10_CASES = [
    # (id, level, capability, budget, max_tokens, fields, applied)
    ("anthropic-budget", "high", dict(style="anthropic_budget", budgets={"high": 16000}), 3000, 8192,
     {"thinking": {"type": "enabled", "budget_tokens": 3000}}, "high"),
    ("anthropic-budget-under-the-minimum", "high", dict(style="anthropic_budget", budgets={"high": 16000}), 500, 8192,
     {"thinking": {"type": "disabled"}}, "none"),
    ("gemini-budget", "high", dict(style="gemini_budget", budgets={"high": 24576}), 2048, 8192,
     {"thinkingConfig": {"thinkingBudget": 2048}}, "high"),
    ("template-budget-declared", "high", dict(style="chat_template_kwargs", budgets={"high": 4096}), 1500, 8192,
     {"chat_template_kwargs": {"enable_thinking": True}, "thinking_token_budget": 1500}, "high"),
    ("template-budget-undeclared", "medium", dict(style="chat_template_kwargs"), 1500, 8192,
     {"chat_template_kwargs": {"enable_thinking": True}, "thinking_token_budget": 1500}, "medium"),
    ("openrouter", "medium", dict(style="openrouter"), 2000, 8192,
     {"reasoning": {"max_tokens": 2000, "enabled": True}}, "medium"),
    # effort words: the level is lowered to the highest one whose expected reasoning fits the budget
    ("words-lowered", "high", dict(style="reasoning_effort", levels=("none", "low", "medium", "high"),
                                   shares={"low": 0.1, "medium": 0.3, "high": 0.6}), 1500, 4000,
     {"reasoning_effort": "medium"}, "medium"),
    ("words-fit", "high", dict(style="reasoning_effort", levels=("none", "low", "medium", "high"),
                               shares={"low": 0.1, "medium": 0.3, "high": 0.6}), 2400, 4000,
     {"reasoning_effort": "high"}, "high"),
    ("words-nothing-fits", "medium", dict(style="reasoning_effort", levels=("none", "low", "medium", "high"),
                                          shares={"low": 0.1, "medium": 0.3, "high": 0.6}), 100, 4000,
     {"reasoning_effort": "none"}, "none"),
    ("anthropic-effort-lowered", "max", dict(style="anthropic_effort", levels=("low", "medium", "high", "max"),
                                             shares={"low": 0.1, "medium": 0.3, "high": 0.6, "max": 0.9}), 1300, 4000,
     {"output_config": {"effort": "medium"}}, "medium"),
]


@pytest.mark.parametrize("level, cap, budget, max_tokens, fields, applied", [c[1:] for c in EF10_CASES],
                         ids=[c[0] for c in EF10_CASES])
def test_ef_10_a_reasoning_token_budget_sets_or_lowers_the_effort(level, cap, budget, max_tokens, fields, applied):
    from axiom.llm.effort import map_effort

    got, got_applied, note = map_effort(level, _cap(**cap), max_tokens=max_tokens, max_reasoning_tokens=budget)
    assert got == fields and got_applied == applied
    # a budget that shaped the result is noted; one the level already fits is not
    assert ("budget" in note) if (got_applied != level or "budget" in cap["style"] or "shares" not in cap) else note == ""


def test_ef_10_the_shares_are_data_and_the_budget_stays_below_the_output_limit():
    from axiom.llm.effort import DEFAULT_REASONING_SHARES, LEVELS, capability_for, map_effort
    from axiom.llm.shaper import shape_openai

    assert set(DEFAULT_REASONING_SHARES) == set(LEVELS) - {"none"}
    shares = list(DEFAULT_REASONING_SHARES[k] for k in LEVELS[1:])
    assert shares == sorted(shares) and all(0 < s < 1 for s in shares)
    p = gw.LLMProvider(name="p", endpoint="http://x/v1", model="m", api_key_env="",
                       reasoning={"style": "reasoning_effort", "shares": {"low": 0.2}})
    assert capability_for(p).shares == {"low": 0.2}
    assert capability_for(gw.LLMProvider(name="p", endpoint="http://x/v1", model="gpt-5.4", api_key_env="")).shares \
        == DEFAULT_REASONING_SHARES

    # a budget at or above the output limit is brought strictly below it
    fields, _applied, note = map_effort("high", _cap(style="gemini_budget", budgets={"high": 24576}),
                                        max_tokens=4096, max_reasoning_tokens=9000)
    assert fields == {"thinkingConfig": {"thinkingBudget": 4095}} and "below" in note

    # through the shaper: the room (EF-7) is given first, never above the declared maximum, and the reasoning
    # budget sent is strictly below the output limit sent
    site = gw.LLMProvider(name="p", endpoint="http://x/v1", model="site-alias", api_key_env="", max_output_tokens=6000,
                          reasoning={"style": "chat_template_kwargs", "spends_output": True, "output_multiplier": 3})
    from dataclasses import replace

    d = replace(_decision("high"), max_reasoning_tokens=50_000)
    s = shape_openai(site, _MESSAGES, "", None, 4096, effort=d)
    assert s.payload["max_tokens"] == 6000 and s.payload["thinking_token_budget"] == 5999
    assert s.payload["thinking_token_budget"] < s.payload["max_tokens"] <= site.max_output_tokens
    assert s.effort.max_reasoning_tokens == 5999


def test_ef_10_what_remains_of_a_budget_lowers_the_level_and_the_plan_says_budget():
    from axiom.llm.effort_seat import decide_effort, load_strategy

    q = "prove it step by step"
    roomy = decide_effort(q, question_kind="documents", remaining_tokens=100_000, output_limit=4096)
    assert (roomy.level, roomy.lowered_by) == ("high", "")
    # high expects 0.6 of the limit in reasoning plus the reply: 6554 tokens; medium 5325; low 4506
    tight = decide_effort(q, question_kind="documents", remaining_tokens=5500, output_limit=4096)
    assert (tight.level, tight.lowered_by, tight.kind) == ("medium", "budget", "hard_reasoning")
    spent = decide_effort(q, question_kind="documents", remaining_tokens=10, output_limit=4096)
    assert (spent.level, spent.lowered_by) == ("none", "budget")
    # an explicit choice is held to the same budget; a budget never raises
    asked = decide_effort("hi", question_kind="conversation", request="max", remaining_tokens=5500, output_limit=4096)
    assert (asked.level, asked.rule, asked.lowered_by) == ("medium", "request", "budget")
    assert decide_effort("hi", question_kind="conversation", remaining_tokens=10**9).level == "none"
    # the ceiling is recorded the same way
    capped = decide_effort(q, question_kind="documents", strategy=load_strategy({"ceiling": "low"}))
    assert (capped.level, capped.lowered_by) == ("low", "ceiling")
    # a row's own reasoning budget rides on the decision
    row = load_strategy({"kinds": {"hard_reasoning": {"max_reasoning_tokens": 2000}}})
    assert decide_effort(q, question_kind="documents", strategy=row).max_reasoning_tokens == 2000
    assert decide_effort(q, question_kind="documents", max_reasoning_tokens=900, strategy=row).max_reasoning_tokens == 900
