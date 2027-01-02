# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan, the model is chosen by kind of work (spec-routing-strategies C1, C10, C12;
ADR-234 parts 3 and 4; ADR-258 parts 5 and 6).

The kinds-of-work row names a model class. Among the providers the guard left, the ``model-fit``
seat's rule picks by that class.

- MK-1: a provider declares what it is: ``model_class``, ``good_for``, ``not_for``; config silent,
  the class comes from the table of model-name patterns; an unknown model is unclassified.
- MK-2: the guard goes first: only the providers the request's tier, tags, task and key left are ranked.
- MK-3: the row's class picks the model; ``good_for`` then priority order several; ``not_for`` removes.
- MK-4: the nearest class when none matches: up first, then down; an unclassified provider last.
- MK-5: an explicit choice (a pin, the request's model, the preference setting) wins over the row.
- MK-6: one model per user turn; a failure falls back, to the same class first.
- MK-7: the plan says ``applied``, and a content-free ``model-fit`` decision row is written.
- MK-8: a switch, and no change for an install that declares nothing.
- MK-9: strength is data: the row records what a later measure per site ranks on.
- MK-10: a conversation stays on its model unless the work needs more.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from axiom.infra.trace import session_scope
from axiom.infra.tracing.in_memory_provider import InMemoryTraceProvider
from axiom.llm import gateway as gw
from tests.test_gateway import _gateway_with_providers

_SETTINGS: dict[str, object] = {}

_QUESTIONS = {
    "conversation": "Good morning",
    "everyday_question": "What time does the library open?",
    "analysis": "Compare the two proposals and explain why one is better",
    "code": "Write a python function that parses a date",
    "hard_reasoning": "Prove the lemma step by step",
}


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    _SETTINGS.clear()
    monkeypatch.setattr(
        "axiom.extensions.builtins.settings.store.SettingsStore.get",
        lambda self, key, default=None: _SETTINGS.get(key, default),
    )
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setenv("AXIOM_ACTOR", "@casey:site")
    monkeypatch.setattr("axiom.infra.routing_audit._AUDIT_PATH", tmp_path / "routing_audit.jsonl")


def _p(
    name, cls="", priority=1, tier="public", good_for=(), not_for=(), model="", endpoint="", **kw
):
    return gw.LLMProvider(
        name=name,
        endpoint=endpoint or f"https://{name}.example.internal/v1",
        model=model or f"{name}-alias",
        uid=name,
        api_key_env="FAKE_KEY",
        priority=priority,
        use_for=kw.pop("use_for", ["chat", "fallback"]),
        routing_tier=tier,
        model_class=cls,
        good_for=list(good_for),
        not_for=list(not_for),
        **kw,
    )


def _ladder():
    """One provider per class; by priority alone the simple one would take every call."""
    return [
        _p("tiny", "simple", 1),
        _p("mid", "standard", 2),
        _p("big", "smart", 3),
        _p("top", "smartest", 4),
    ]


def _decide(kind):
    from axiom.llm.effort_seat import decide_effort

    d = decide_effort(
        _QUESTIONS[kind], question_kind="conversation" if kind == "conversation" else "documents"
    )
    assert d.kind == kind
    return d


def _pick(g, kind, tier="public", **kw):
    """Select for one user turn of ``kind``; returns (provider name, the plan as data)."""
    with g.effort(_decide(kind)):
        chosen = g._select_provider("chat", tier, by_kind=True, **kw)
        plan = g._turn_state().route.to_dict()
    return (chosen.name if chosen else None), plan


def _answering(monkeypatch, down=(), usage=None):
    """Replace the wire: hosts named in ``down`` refuse; the rest answer. Returns the list of calls sent."""
    sent: list[tuple[str, dict]] = []

    def post(requests_mod, url, payload, headers, *a, **kw):
        host = url.split("//")[1].split(".")[0]
        sent.append((host, payload))
        if host in down:
            raise ConnectionError("down")
        resp = MagicMock()
        resp.json.return_value = {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": usage or {"prompt_tokens": 11, "completion_tokens": 7},
        }
        return resp

    monkeypatch.setattr(gw, "_post_with_affinity", post)
    monkeypatch.setattr(
        gw, "_post_with_rate_limit_retry", lambda m, u, p, h, *a, **kw: post(m, u, p, h, *a, **kw)
    )
    return sent


def _ask(g, kind, decision=None, tier="public"):
    with g.turn(surface="app"), g.effort(decision or _decide(kind)):
        out = g.complete_with_tools(
            [{"role": "user", "content": _QUESTIONS[kind]}], system="s", routing_tier=tier
        )
        plan = g._turn_state().route.to_dict()
    return out, plan


def _rows(seat="model-fit"):
    from axiom.infra import routing_audit

    path = routing_audit.audit_path()
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    return [
        r
        for r in map(json.loads, lines)
        if r.get("record") == "decision" and r.get("seat_id") == seat
    ]


# ---------------------------------------------------------------------------
# MK-1
# ---------------------------------------------------------------------------


def test_mk_1_a_provider_declares_what_it_is(tmp_path, monkeypatch):
    from axiom.infra.agent_declaration import MODEL_CLASSES
    from axiom.llm.effort import MODEL_CLASS_TABLE
    from axiom.llm.effort_seat import KINDS
    from axiom.llm.model_fit import class_of, validate_declaration

    # the ladder is the one a declaration already uses (ADR-201 decision 9); none is invented here
    assert MODEL_CLASSES == ("simple", "standard", "smart", "smartest")
    # declared in config
    declared = _p("site", "smart", good_for=["code"], not_for=["conversation"], model="site-alias")
    assert (class_of(declared), declared.good_for, declared.not_for) == (
        "smart",
        ["code"],
        ["conversation"],
    )
    # config silent: the table of model-name patterns, data beside the effort table; first match wins
    assert isinstance(MODEL_CLASS_TABLE, tuple) and {cls for _pat, cls in MODEL_CLASS_TABLE} <= set(
        MODEL_CLASSES
    )

    def named(model):
        return class_of(_p("p", model=model))

    assert named("claude-opus-5-5") == "smartest" and named("@slug/claude-sonnet-5") == "smart"
    assert named("claude-haiku-4-5") == "standard"
    assert (
        named("gpt-5.4-nano") == "simple"
        and named("gpt-5.4-mini") == "standard"
        and named("gpt-5.4") == "smart"
    )
    assert named("gemini-3-flash") == "standard" and named("gemini-3-pro") == "smart"
    # config wins over the table, and an unknown model is unclassified
    assert class_of(_p("p", "simple", model="claude-opus-5-5")) == "simple"
    assert named("site-alias") == "" and named("") == ""
    # a provider that says nothing is what it was
    plain = gw.LLMProvider(name="p", endpoint="http://x/v1", model="m", api_key_env="")
    assert (plain.model_class, plain.good_for, plain.not_for) == ("", [], [])

    # refused in words, naming the provider, the value and the allowed set
    with pytest.raises(
        ValueError, match=r"'site'.*model_class.*'genius'.*simple, standard, smart, smartest"
    ):
        validate_declaration("site", "genius", [], [])
    with pytest.raises(ValueError, match=r"'site'.*good_for.*'poetry'.*" + KINDS[0]):
        validate_declaration("site", "smart", ["poetry"], [])
    with pytest.raises(ValueError, match=r"'site'.*not_for.*'poetry'"):
        validate_declaration("site", "", [], ["poetry"])
    with pytest.raises(ValueError, match=r"'site'.*'code'.*both"):
        validate_declaration("site", "smart", ["code"], ["code"])
    with pytest.raises(ValueError, match="good_for.*list"):
        validate_declaration("site", "smart", "code", [])

    # read from llm-providers.toml, and validated when it loads
    import socket

    real = socket.create_connection
    monkeypatch.setattr(
        socket,
        "create_connection",
        lambda addr, *a, **k: (
            (_ for _ in ()).throw(OSError("no local model in tests"))
            if tuple(addr)[1] == 8080
            else real(addr, *a, **k)
        ),
    )
    body = (
        '[[gateway.providers]]\nname = "site"\nendpoint = "http://localhost:8000/v1"\nmodel = "site-alias"\n'
        'model_class = "{cls}"\ngood_for = ["code", "analysis"]\nnot_for = ["conversation"]\n'
    )
    (tmp_path / "llm-providers.toml").write_text(body.format(cls="smart"), encoding="utf-8")
    site = next(p for p in gw.Gateway(config_dir=tmp_path).providers if p.name == "site")
    assert (site.model_class, site.good_for, site.not_for) == (
        "smart",
        ["code", "analysis"],
        ["conversation"],
    )
    (tmp_path / "llm-providers.toml").write_text(body.format(cls="genius"), encoding="utf-8")
    damaged = gw.Gateway(config_dir=tmp_path)
    assert (
        damaged.providers == []
        and "genius" in damaged.config_problem
        and "model_class" in damaged.config_problem
    )


# ---------------------------------------------------------------------------
# MK-2
# ---------------------------------------------------------------------------


def test_mk_2_the_guard_goes_first(monkeypatch):
    # hard reasoning asks for the smartest class, and only the public provider has it
    cleared = _p(
        "cleared", "simple", 2, tier="export_controlled", endpoint="http://localhost:8000/v1"
    )
    cloud = _p("cloud", "smartest", 1)
    g = _gateway_with_providers([cleared, cloud], monkeypatch)
    name, plan = _pick(g, "hard_reasoning", tier="export_controlled")
    assert name == "cleared"
    assert {r["option"]: r["reason"] for r in plan["removed"]} == {"cloud": "posture"}
    fit = plan["model_fit"]
    assert (fit["class_asked"], fit["class_served"], fit["reason"]) == (
        "smartest",
        "simple",
        "class_unavailable",
    )
    assert fit["options"] == ["cleared"]  # the seat was only ever shown what the guard left
    # the same request on the public tier does get the class
    assert _pick(g, "hard_reasoning")[0] == "cloud"
    # no cleared provider at all: nothing is sent, whatever the row asked for
    only_cloud = _gateway_with_providers([_p("cloud", "smartest", 1)], monkeypatch)
    assert _pick(only_cloud, "hard_reasoning", tier="export_controlled")[0] is None

    # tags, task and a missing key remove a provider before the row is read
    tagged = _p("tagged", "simple", 1, routing_tags=["internal"])
    untagged = _p("untagged", "smartest", 2)
    other_task = _p("other-task", "smartest", 3, routing_tags=["internal"], use_for=["embedding"])
    keyless = gw.LLMProvider(
        name="keyless",
        endpoint="https://keyless.example.internal/v1",
        model="k",
        api_key_env="MK_UNSET_KEY",
        priority=4,
        use_for=["chat"],
        model_class="smartest",
        routing_tags=["internal"],
    )
    g = _gateway_with_providers([tagged, untagged, other_task, keyless], monkeypatch)
    name, plan = _pick(g, "hard_reasoning", required_tags={"internal"})
    assert name == "tagged"
    assert {r["option"]: r["reason"] for r in plan["removed"]} == {
        "untagged": "tags_missing",
        "other-task": "not_for_task",
        "keyless": "unusable",
    }
    assert plan["model_fit"]["options"] == ["tagged"]


# ---------------------------------------------------------------------------
# MK-3
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind, expected",
    [
        ("conversation", "tiny"),
        ("everyday_question", "mid"),
        ("analysis", "big"),
        ("code", "big"),
        ("hard_reasoning", "top"),
    ],
)
def test_mk_3_the_rows_class_picks_the_model(kind, expected, monkeypatch):
    g = _gateway_with_providers(_ladder(), monkeypatch)
    name, plan = _pick(g, kind)
    assert name == expected and plan["rule"] == "kind_of_work"
    fit = plan["model_fit"]
    assert fit["kind"] == kind and fit["class_asked"] == fit["class_served"] and fit["reason"] == ""
    assert {r["reason"] for r in plan["removed"]} == {"outranked"}


def test_mk_3_good_for_then_priority_order_several_and_not_for_removes(monkeypatch):
    from axiom.llm.route_plan import REASONS

    general = _p("general", "smart", 1)
    coder = _p("coder", "smart", 2, good_for=["code"])
    third = _p("third", "smart", 3)
    g = _gateway_with_providers([general, coder, third], monkeypatch)
    name, plan = _pick(g, "code")
    assert name == "coder" and plan["model_fit"]["good_for"] is True
    name, plan = _pick(g, "analysis")  # nobody declares analysis: the existing priority
    assert name == "general" and plan["model_fit"]["good_for"] is False

    # not_for removes the provider for that kind, and the plan says so with a code
    assert "not_for_kind" in REASONS
    g = _gateway_with_providers(
        [_p("general", "smart", 1, not_for=["code"]), coder, third], monkeypatch
    )
    name, plan = _pick(g, "code")
    assert name == "coder"
    assert {r["option"]: r["reason"] for r in plan["removed"]} == {
        "general": "not_for_kind",
        "third": "outranked",
    }
    assert "general" not in plan["model_fit"]["options"]
    assert _pick(g, "analysis")[0] == "general"  # only for that kind
    # declared as must not serve: with nothing else left, nothing is sent
    alone = _gateway_with_providers([_p("general", "smart", 1, not_for=["code"])], monkeypatch)
    name, plan = _pick(alone, "code")
    assert name is None and plan["rule"] == "none"
    assert {r["option"]: r["reason"] for r in plan["removed"]} == {"general": "not_for_kind"}


# ---------------------------------------------------------------------------
# MK-4
# ---------------------------------------------------------------------------


def test_mk_4_the_nearest_class_when_none_matches(monkeypatch):
    from axiom.llm.model_fit import class_order

    # the rule as data: the class asked, then each class above it nearest first, then below nearest first
    assert class_order("standard") == ("standard", "smart", "smartest", "simple")
    assert class_order("smartest") == ("smartest", "smart", "standard", "simple")
    assert class_order("simple") == ("simple", "standard", "smart", "smartest")
    assert class_order("smart") == ("smart", "smartest", "standard", "simple")

    # everyday asks for standard; none: the next class up, not the one below
    g = _gateway_with_providers(
        [_p("tiny", "simple", 1), _p("big", "smart", 2), _p("top", "smartest", 3)], monkeypatch
    )
    name, plan = _pick(g, "everyday_question")
    fit = plan["model_fit"]
    assert name == "big" and plan["rule"] == "kind_of_work"
    assert (fit["class_asked"], fit["class_served"], fit["reason"]) == (
        "standard",
        "smart",
        "class_unavailable",
    )
    assert plan["model_class"] == "standard"
    # nothing above: down, nearest first
    g = _gateway_with_providers([_p("tiny", "simple", 1), _p("mid", "standard", 2)], monkeypatch)
    name, plan = _pick(g, "hard_reasoning")
    assert name == "mid" and plan["model_fit"]["class_served"] == "standard"

    # an unclassified provider is used only when no classified one survived, whatever its priority
    g = _gateway_with_providers([_p("unknown", "", 1), _p("tiny", "simple", 2)], monkeypatch)
    name, plan = _pick(g, "hard_reasoning")
    assert name == "tiny" and plan["model_fit"]["reason"] == "class_unavailable"
    g = _gateway_with_providers(
        [_p("unknown", "", 1, good_for=["code"]), _p("also", "", 2)], monkeypatch
    )
    name, plan = _pick(g, "hard_reasoning")
    fit = plan["model_fit"]
    assert name == "unknown" and (fit["class_asked"], fit["class_served"], fit["reason"]) == (
        "smartest",
        "",
        "unclassified",
    )
    assert plan["applied"]["model_class"] == "requested"


# ---------------------------------------------------------------------------
# MK-5
# ---------------------------------------------------------------------------


def test_mk_5_explicit_choices_win_over_the_row(monkeypatch):
    from axiom.llm.route_plan import RULES

    assert {"kind_of_work", "kept_for_conversation"} <= set(RULES)
    assert (
        RULES.index("provider_override")
        < RULES.index("prefer_request")
        < RULES.index("prefer_setting")
        < RULES.index("kept_for_conversation")
        < RULES.index("kind_of_work")
        < RULES.index("priority")
    )

    def explicit(plan, rule):
        fit = plan["model_fit"]
        assert plan["rule"] == rule and plan["applied"]["model_class"] == "requested"
        assert (fit["class_asked"], fit["reason"], fit["applied"]) == (
            "smartest",
            "explicit_choice",
            False,
        )

    # the row alone would take the smartest
    g = _gateway_with_providers(_ladder(), monkeypatch)
    assert _pick(g, "hard_reasoning")[0] == "top"
    # a pin
    g.set_provider_override("tiny")
    name, plan = _pick(g, "hard_reasoning")
    assert name == "tiny"
    explicit(plan, "provider_override")
    # the request names a model
    g = _gateway_with_providers(_ladder(), monkeypatch)
    name, plan = _pick(g, "hard_reasoning", prefer="mid")
    assert name == "mid"
    explicit(plan, "prefer_request")
    # the standing preference
    _SETTINGS["routing.prefer_provider"] = ["big"]
    name, plan = _pick(g, "hard_reasoning")
    assert name == "big"
    explicit(plan, "prefer_setting")
    # the three together keep their order: the pin, then the request, then the setting
    assert _pick(g, "hard_reasoning", prefer="mid")[1]["rule"] == "prefer_request"
    g.set_provider_override("tiny")
    assert _pick(g, "hard_reasoning", prefer="mid")[1]["rule"] == "provider_override"
    _SETTINGS.clear()
    # a model named for whichever provider is selected is an explicit choice too: the row does not move it
    g = _gateway_with_providers(_ladder(), monkeypatch)
    g.set_model_override("some-model")
    name, plan = _pick(g, "hard_reasoning")
    assert name == "tiny" and plan["model"] == "some-model"
    explicit(plan, "priority")


# ---------------------------------------------------------------------------
# MK-6
# ---------------------------------------------------------------------------


def test_mk_6_one_model_per_user_turn_and_a_failure_falls_back_to_the_same_class(monkeypatch):
    def provider(name, cls, priority, **reasoning):
        return _p(name, cls, priority, reasoning=reasoning)

    first = provider("first", "smart", 1, style="chat_template_kwargs")
    small = provider("small", "simple", 2, style="chat_template_kwargs")
    second = provider(
        "second", "smart", 3, style="reasoning_effort", levels=["low", "medium", "high"]
    )
    g = _gateway_with_providers([first, small, second], monkeypatch)
    mem = InMemoryTraceProvider()
    g.set_tracer(mem)
    sent = _answering(monkeypatch, down=("first",))
    decision = _decide("analysis")
    messages = [{"role": "user", "content": _QUESTIONS["analysis"]}]
    with g.turn(surface="app"), g.effort(decision):
        out = g.complete_with_tools(list(messages), system="s", routing_tier="public")
        plan = g._turn_state().route.to_dict()
    # the fallback is the other provider of the same class, not the next by priority
    assert out.success and out.provider == "second"
    assert [host for host, _payload in sent] == ["first", "second"]
    # the effort is mapped again for the model that took the call (EF-9)
    assert sent[0][1]["chat_template_kwargs"] == {"enable_thinking": True}
    assert sent[1][1]["reasoning_effort"] == "medium" and "chat_template_kwargs" not in sent[1][1]
    fit = plan["model_fit"]
    assert plan["provider"] == "first" and fit["fallback"] is True and fit["served_by"] == "second"
    assert (fit["class_asked"], fit["class_served"]) == ("smart", "smart")
    assert plan["effort"]["model"] == "second-alias"

    # a later round of the same user turn (a tool result going back) stays on the model that answered:
    # switching back mid-turn would lose its tool and reasoning state and its prompt cache
    sent.clear()
    later = [
        *messages,
        {"role": "assistant", "content": "calling a tool"},
        {"role": "user", "content": "tool result: Good morning"},
    ]
    with g.turn(surface="app"), g.effort(decision):
        out = g.complete_with_tools(later, system="s", routing_tier="public")
        plan = g._turn_state().route.to_dict()
    assert out.provider == "second" and [host for host, _payload in sent] == ["second"]
    assert plan["rule"] == "kind_of_work" and plan["model_fit"]["continuity"] == "same_turn"
    # the next user message is decided afresh
    sent.clear()
    with g.turn(surface="app"), g.effort(_decide("conversation")):
        out = g.complete_with_tools(
            [{"role": "user", "content": "Good morning"}], system="s", routing_tier="public"
        )
    assert out.provider == "small"

    # the streamed path selects the same way
    g = _gateway_with_providers(_ladder(), monkeypatch)
    seen: list[str] = []
    monkeypatch.setattr(
        g,
        "_stream_provider",
        lambda provider, *a, **kw: (
            seen.append(provider.name),
            iter([gw.StreamChunk(type="text", text="ok"), gw.StreamChunk(type="done")]),
        )[1],
    )
    with g.turn(surface="app"), g.effort(_decide("hard_reasoning")):
        list(
            g.stream_with_tools(
                [{"role": "user", "content": "x"}], system="s", routing_tier="public"
            )
        )
    assert seen == ["top"]


# ---------------------------------------------------------------------------
# MK-7
# ---------------------------------------------------------------------------


def test_mk_7_the_plan_says_applied_and_a_content_free_row_is_written(monkeypatch):
    from axiom.llm.route_plan import MODEL_FIT_REASONS, EffortAxis, ModelAxis, RoutePlan

    assert {
        "",
        "class_unavailable",
        "unclassified",
        "explicit_choice",
        "switch_off",
        "undeclared",
        "guard_relaxed",
    } == set(MODEL_FIT_REASONS)
    honoured = RoutePlan(
        "p",
        "m",
        "kind_of_work",
        effort=EffortAxis(model_class="smart"),
        model_fit=ModelAxis(kind="code", class_asked="smart", class_served="smart", applied=True),
    )
    assert (
        honoured.to_dict()["applied"]["model_class"] == "applied"
        and honoured.to_dict()["model_class"] == "smart"
    )
    asked_only = RoutePlan(
        "p",
        "m",
        "priority",
        effort=EffortAxis(model_class="smart"),
        model_fit=ModelAxis(kind="code", class_asked="smart", reason="switch_off"),
    )
    assert asked_only.to_dict()["applied"]["model_class"] == "requested"
    assert asked_only.to_dict()["model_fit"]["reason"] == "switch_off"

    g = _gateway_with_providers(_ladder(), monkeypatch)
    mem = InMemoryTraceProvider()
    g.set_tracer(mem)
    _answering(monkeypatch)
    out, plan = _ask(g, "hard_reasoning")
    assert out.provider == "top" and plan["applied"]["model_class"] == "applied"
    route = mem.get_generations(mem.traces[-1]["id"])[0]["metadata"]["route"]
    assert (
        route["applied"]["model_class"] == "applied"
        and route["model_fit"]["class_served"] == "smartest"
    )

    [row] = _rows()
    # the same record shape the effort seat writes (spec-decision-providers D1, D2, D4, D5)
    [effort_row] = _rows("effort")
    shared = {
        "timestamp",
        "record",
        "decision_id",
        "session_id",
        "seat_id",
        "decision_type",
        "options",
        "option",
        "decider",
        "confidence",
        "distribution",
        "evidence_refs",
        "standing",
        "candidates",
        "disagreements",
        "strategy",
        "outcome",
    }
    assert shared <= set(row) and shared <= set(effort_row)
    assert (row["seat_id"], row["decision_type"]) == ("model-fit", "choose")
    assert row["options"] == ["tiny", "mid", "big", "top"] and row["option"] == "top"
    assert row["decider"] == {"provider_id": "rule", "rule": "kind_of_work", "model_version": ""}
    assert row["standing"] == {"mode": "active", "gate_version": ""} and row["outcome"] is None
    assert row["confidence"] is None and row["distribution"] is None and row["evidence_refs"] == []
    assert row["strategy"] == {"name": "balanced", "version": "1"}
    text = json.dumps(row).lower()
    for word in ("prove", "lemma", "step by step"):
        assert word not in text
    # a call nobody decided for, and a call an explicit choice took, leave no model-fit row
    g.complete_with_tools([{"role": "user", "content": "hi"}], system="s", routing_tier="public")
    with g.turn(surface="app"), g.effort(_decide("hard_reasoning")):
        g.complete_with_tools(
            [{"role": "user", "content": "x"}], system="s", routing_tier="public", prefer="mid"
        )
    assert len(_rows()) == 1


# ---------------------------------------------------------------------------
# MK-8
# ---------------------------------------------------------------------------


def test_mk_8_a_switch_and_no_change_for_an_install_that_declares_nothing(monkeypatch):
    from axiom.extensions.builtins.settings.store import _DEFAULTS

    assert _DEFAULTS["routing.model.by_kind"] is True and _DEFAULTS["routing.effort.decide"] is True

    # off: the existing priority, and the plan keeps the class as asked for, with the reason
    g = _gateway_with_providers(_ladder(), monkeypatch)
    _SETTINGS["routing.model.by_kind"] = False
    name, plan = _pick(g, "hard_reasoning")
    assert name == "tiny" and plan["rule"] == "priority"
    assert (
        plan["applied"]["model_class"] == "requested"
        and plan["model_fit"]["reason"] == "switch_off"
    )
    _SETTINGS.clear()
    assert _pick(g, "hard_reasoning")[0] == "top"

    # nobody declares anything and no model name is in the table: today's selection, switch on or off
    def undeclared():
        return _gateway_with_providers(
            [
                _p("a", "", 2),
                _p("b", "", 1),
                _p("c", "", 3, tier="export_controlled", endpoint="http://localhost:8000/v1"),
                _p("d", "", 4, use_for=["embedding"]),
            ],
            monkeypatch,
        )

    def today(g, tier, **kw):
        chosen = g._select_provider("chat", tier, **kw)
        plan = g._turn_state().route.to_dict()
        return (chosen.name if chosen else None, plan["rule"], plan["removed"])

    for switch in (True, False):
        _SETTINGS["routing.model.by_kind"] = switch
        for kind in _QUESTIONS:
            for tier in ("any", "public", "export_controlled"):
                for kw in ({}, {"prefer": "a"}, {"required_tags": {"missing"}}):
                    before = today(undeclared(), tier, **kw)
                    name, plan = _pick(undeclared(), kind, tier=tier, **kw)
                    assert (name, plan["rule"], plan["removed"]) == before, (switch, kind, tier, kw)
                    assert plan["applied"]["model_class"] == "requested"

    # model names the table knows do not move an install by themselves: the operator's priority stands
    def named():
        return _gateway_with_providers(
            [
                _p("local", "", 1, model="site-alias"),
                _p("small", "", 2, model="claude-haiku-4-5"),
                _p("large", "", 3, model="claude-opus-5-5"),
            ],
            monkeypatch,
        )

    _SETTINGS.clear()
    for kind in _QUESTIONS:
        name, plan = _pick(named(), kind)
        assert (name, plan["rule"], plan["model_fit"]["reason"]) == (
            "local",
            "priority",
            "undeclared",
        ), kind
    # once one provider's config declares what it is, the table supplies the class of the others
    g = named()
    g.providers[0].model_class = "simple"
    picked = [_pick(g, kind)[0] for kind in ("conversation", "everyday_question", "hard_reasoning")]
    assert picked == ["local", "small", "large"]
    # and the fallback order is today's
    g = undeclared()
    with g.effort(_decide("hard_reasoning")):
        primary = g._select_provider("chat", "public", by_kind=True)
        assert [p.name for p in g._ordered_candidates(primary, routing_tier="public")] == [
            "b",
            "a",
            "c",
            "d",
        ]
    # a call that is not a chat turn's tool or stream call is never moved by a row
    g = _gateway_with_providers(_ladder(), monkeypatch)
    with g.effort(_decide("hard_reasoning")):
        assert g._select_provider("chat", "public").name == "tiny"


# ---------------------------------------------------------------------------
# MK-9
# ---------------------------------------------------------------------------


def test_mk_9_the_row_records_what_a_later_measure_ranks_on(monkeypatch):
    coder = _p("coder", "smart", 2, good_for=["code"])
    g = _gateway_with_providers(
        [_p("general", "smart", 1), coder, _p("top", "smartest", 3)], monkeypatch
    )
    _answering(monkeypatch)
    _ask(g, "code")
    _ask(g, "everyday_question")
    code, everyday = _rows()
    assert (
        code["kind"],
        code["class_asked"],
        code["class_served"],
        code["provider"],
        code["model"],
    ) == ("code", "smart", "smart", "coder", "coder-alias")
    assert code["good_for_matched"] is True and code["reason"] == ""
    assert (
        everyday["kind"],
        everyday["class_asked"],
        everyday["class_served"],
        everyday["provider"],
    ) == ("everyday_question", "standard", "smart", "general")
    assert everyday["good_for_matched"] is False and everyday["reason"] == "class_unavailable"
    # the declared prior is all there is: no measured strength, no confidence, no second opinion
    for row in (code, everyday):
        assert (
            row["decider"]["provider_id"] == "rule"
            and row["confidence"] is None
            and row["candidates"] == []
        )
        assert row["outcome"] is None


# ---------------------------------------------------------------------------
# MK-10
# ---------------------------------------------------------------------------


def _converse(g, kinds, session="conversation-1"):
    """One user turn per kind in one conversation; returns [(provider, rule, continuity)]."""
    seen = []
    with session_scope(session):
        for kind in kinds:
            out, plan = _ask(g, kind)
            seen.append((out.provider, plan["rule"], plan["model_fit"]["continuity"]))
    return seen


def test_mk_10_a_conversation_stays_on_its_model_unless_the_work_needs_more(monkeypatch):
    from axiom.extensions.builtins.settings.store import _DEFAULTS

    assert _DEFAULTS["routing.model.sticky"] is True
    g = _gateway_with_providers(_ladder(), monkeypatch)
    _answering(monkeypatch)
    # (a) kept while its class is at or above what the row asks, though a cheaper class would do;
    # (b) switched only up
    assert _converse(
        g, ["analysis", "conversation", "everyday_question", "hard_reasoning", "conversation"]
    ) == [
        ("big", "kind_of_work", "new_conversation"),
        ("big", "kept_for_conversation", "kept"),
        ("big", "kept_for_conversation", "kept"),
        ("top", "kind_of_work", "switched_up"),
        ("top", "kept_for_conversation", "kept"),
    ]
    # a new conversation starts fresh, and one with no conversation bound keeps nothing
    assert _converse(g, ["conversation"], session="conversation-2") == [
        ("tiny", "kind_of_work", "new_conversation")
    ]
    assert [_ask(g, kind)[0].provider for kind in ("hard_reasoning", "conversation")] == [
        "top",
        "tiny",
    ]

    # the row records kept or switched, why, and the cache tokens the provider reported
    rows = [r for r in _rows() if r["session_id"] == "conversation-1"]
    assert [(r["continuity"], r["decider"]["rule"]) for r in rows] == [
        ("new_conversation", "kind_of_work"),
        ("kept", "kept_for_conversation"),
        ("kept", "kept_for_conversation"),
        ("switched_up", "kind_of_work"),
        ("kept", "kept_for_conversation"),
    ]
    assert rows[1]["class_asked"] == "simple" and rows[1]["class_served"] == "smart"
    assert (
        rows[0]["cached_input_tokens"] is None and rows[0]["cache_write_tokens"] is None
    )  # not reported
    assert len(rows[0]["affinity_key"]) == 32 and rows[0]["affinity_key"] == rows[1]["affinity_key"]
    assert rows[3]["affinity_key"] != rows[0]["affinity_key"]  # another model, another cache

    # off: each turn is ranked for its own kind
    _SETTINGS["routing.model.sticky"] = False
    assert [s[0] for s in _converse(g, ["analysis", "conversation"], session="conversation-3")] == [
        "big",
        "tiny",
    ]
    _SETTINGS.clear()


def test_mk_10_a_kept_model_is_left_when_it_is_no_longer_a_survivor_or_must_not_serve_the_kind(
    monkeypatch,
):
    big = _p("big", "smart", 2, not_for=["conversation"])
    g = _gateway_with_providers(
        [
            _p("tiny", "simple", 1),
            big,
            _p(
                "cleared",
                "simple",
                3,
                tier="export_controlled",
                endpoint="http://localhost:8000/v1",
            ),
        ],
        monkeypatch,
    )
    _answering(monkeypatch)
    with session_scope("c"):
        assert _ask(g, "analysis")[0].provider == "big"
        out, plan = _ask(g, "conversation")  # big must not serve small talk
        assert (out.provider, plan["model_fit"]["continuity"]) == ("tiny", "switched_not_for_kind")
        out, plan = _ask(
            g, "conversation", tier="export_controlled"
        )  # the guard removed the kept model
        assert (out.provider, plan["model_fit"]["continuity"]) == (
            "cleared",
            "switched_not_a_survivor",
        )
    # nothing higher survives: the kept model stays rather than moving sideways or down
    g = _gateway_with_providers(
        [
            _p("mid", "standard", 2),
            _p("other", "standard", 1, good_for=["hard_reasoning"]),
            _p("tiny", "simple", 3),
        ],
        monkeypatch,
    )
    with session_scope("d"):
        g_first = _ask(g, "everyday_question")[0].provider
        out, plan = _ask(g, "hard_reasoning")
    assert g_first == "other" and out.provider == "other"
    with session_scope("e"):
        g._conversation_served("e", "chat", "mid", "")
        out, plan = _ask(g, "hard_reasoning")
    assert (out.provider, plan["rule"], plan["model_fit"]["continuity"]) == (
        "mid",
        "kept_for_conversation",
        "kept_nothing_higher",
    )
    # (c) an explicit choice still wins over the kept model, and the conversation then stays where it was served
    g = _gateway_with_providers(_ladder(), monkeypatch)
    with session_scope("f"):
        assert _ask(g, "hard_reasoning")[0].provider == "top"
        with g.turn(surface="app"), g.effort(_decide("conversation")):
            out = g.complete_with_tools(
                [{"role": "user", "content": "x"}], system="s", routing_tier="public", prefer="mid"
            )
            plan = g._turn_state().route.to_dict()
        assert (out.provider, plan["rule"], plan["model_fit"]["continuity"]) == (
            "mid",
            "prefer_request",
            "explicit_choice",
        )
        assert _ask(g, "conversation")[0].provider == "mid"


def test_mk_10_an_effort_change_on_a_kept_model_is_recorded_as_a_cache_cost_not_suppressed(
    monkeypatch,
):
    from axiom.llm.effort import capability_for

    words = {"style": "reasoning_effort", "levels": ["none", "low", "medium", "high"]}
    unsafe = _p("big", "smart", 1, reasoning=dict(words))
    assert (
        capability_for(unsafe).cache_safe is False
    )  # the default: a level change is taken to break the cache
    assert capability_for(_p("p", reasoning={**words, "cache_safe": True})).cache_safe is True
    g = _gateway_with_providers([unsafe], monkeypatch)
    sent = _answering(
        monkeypatch,
        usage={
            "prompt_tokens": 100,
            "completion_tokens": 7,
            "prompt_tokens_details": {"cached_tokens": 60, "cache_write_tokens": 5},
        },
    )
    with session_scope("c"):
        _out, first = _ask(g, "analysis")
        _out, second = _ask(g, "conversation")
        _out, third = _ask(g, "conversation")
    # the level still changes per turn
    assert [payload["reasoning_effort"] for _host, payload in sent] == ["medium", "none", "none"]
    assert [p["model_fit"]["effort_change_breaks_cache"] for p in (first, second, third)] == [
        False,
        True,
        False,
    ]
    assert second["model_fit"]["previous_effort"] == "medium"
    rows = _rows()
    assert [r["effort_change_breaks_cache"] for r in rows] == [False, True, False]
    assert [(r["cached_input_tokens"], r["cache_write_tokens"]) for r in rows] == [(60, 5)] * 3
    # a model that declares the change safe is not flagged
    safe = _gateway_with_providers(
        [_p("big", "smart", 1, reasoning={**words, "cache_safe": True})], monkeypatch
    )
    with session_scope("d"):
        _ask(safe, "analysis")
        assert _ask(safe, "conversation")[1]["model_fit"]["effort_change_breaks_cache"] is False


def test_mk_10_the_request_prefix_does_not_change_with_the_kind(monkeypatch):
    from axiom.llm.shaper import shape_openai

    tools = [
        {"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}},
        {"type": "function", "function": {"name": "chart", "parameters": {"type": "object"}}},
    ]
    messages = [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"}]
    plain = _p(
        "big",
        "smart",
        reasoning={"style": "reasoning_effort", "levels": ["none", "low", "medium", "high"]},
    )
    shaped = [
        shape_openai(plain, messages, "the system prompt", tools, 512, effort=_decide(kind)).payload
        for kind in ("conversation", "analysis", "hard_reasoning")
    ]
    assert (
        len({json.dumps(p["messages"]) for p in shaped}) == 1
        and len({json.dumps(p["tools"]) for p in shaped}) == 1
    )
    # a model steered by a system line gets it after everything else in the system content, never ahead of it
    lined = _p("oss", "smart", model="gpt-oss:20b")
    for kind in ("analysis", "hard_reasoning"):
        system = shape_openai(
            lined, messages, "the system prompt", tools, 512, effort=_decide(kind)
        ).payload["messages"][0]
        assert system["role"] == "system" and system["content"].startswith("the system prompt\n\n")
        assert system["content"].rsplit("\n\n", 1)[1].startswith("Reasoning: ")
