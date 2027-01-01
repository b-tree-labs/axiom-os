# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan, phase C acceptance: the slim route plan (P1.3, slice 1).

docs/working/routing-build-plan-2026-11-12.md, section 5a; spec-routing-strategies C1. Every
selection records a ``RoutePlan``: the provider and model chosen, the rule that chose it, and for
every other provider the reason it was not chosen. The trace carries it under ``route``.

- R-A1: priority order chooses, and the providers it passed over say ``outranked``.
- R-A2: a provider the request's tier does not admit says ``posture``.
- R-A3: a provider with no key says ``unusable``; one not offered for the task says ``not_for_task``.
- R-A4: a pinned provider is the rule ``provider_override``; a request's ``prefer`` is ``prefer_request``.
- R-A5: nothing chosen is a plan too: no provider, rule ``none``, every reason given.
- R-A6: the plan is per turn; two turns on one gateway never see each other's.
- R-A7: both traced paths carry it as ``route``, and a failing selection record costs nothing.
- R-A8: the plan is plain data a dashboard can read: ``to_dict`` round-trips through JSON.

The provider call is a recorder; nothing reaches the network.
"""

from __future__ import annotations

import json
import threading
from unittest.mock import patch

import pytest

from axiom.infra.tracing.in_memory_provider import InMemoryTraceProvider
from axiom.llm import gateway as gw
from axiom.llm.route_plan import REASONS, RULES, RoutePlan
from tests.test_gateway import _gateway_with_providers, _make_provider

_MESSAGES = [{"role": "user", "content": "what is the power?"}]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    """No operator settings (a prefer chain would change the rule) and no classifier."""
    monkeypatch.setattr(
        "axiom.extensions.builtins.settings.store.SettingsStore.get",
        lambda self, key, default=None: default,
    )
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setenv("AXIOM_ACTOR", "@casey:site")


def _gw(monkeypatch, providers):
    return _gateway_with_providers(providers, monkeypatch)


def _plan(g, **kw) -> RoutePlan:
    kw.setdefault("task", "chat")
    chosen = g._select_provider(**kw)
    plan = g._turn_state().route
    assert plan is not None
    assert plan.provider == (chosen.name if chosen else "")
    return plan


def _reasons(plan: RoutePlan) -> dict[str, str]:
    return {r.option: r.reason for r in plan.removed}


def test_r_a1_priority_chooses_and_the_others_are_outranked(monkeypatch):
    g = _gw(
        monkeypatch,
        [
            _make_provider(name="a", priority=1, use_for=["chat"]),
            _make_provider(name="b", priority=2, use_for=["chat"]),
            _make_provider(name="c", priority=3, use_for=["chat"]),
        ],
    )
    plan = _plan(g)
    assert plan.provider == "a" and plan.model == "test-model"
    assert plan.rule == "priority"
    assert _reasons(plan) == {"b": "outranked", "c": "outranked"}


def test_r_a2_a_provider_the_tier_does_not_admit_says_posture(monkeypatch):
    g = _gw(
        monkeypatch,
        [
            _make_provider(name="cloud", priority=1, routing_tier="public", use_for=["chat"]),
            _make_provider(
                name="local",
                priority=2,
                routing_tier="export_controlled",
                api_key_env="",
                endpoint="http://localhost:11434/v1",
                placement="local",
                use_for=["chat"],
            ),
        ],
    )
    plan = _plan(g, routing_tier="export_controlled")
    assert plan.provider == "local"
    assert _reasons(plan) == {"cloud": "posture"}


def test_r_a3_no_key_is_unusable_and_the_wrong_task_is_not_for_task(monkeypatch):
    g = _gw(
        monkeypatch,
        [
            _make_provider(name="chosen", priority=1, use_for=["chat"]),
            _make_provider(
                name="nokey", priority=2, api_key_env="NOT_SET_ANYWHERE", use_for=["chat"]
            ),
            _make_provider(name="other", priority=3, use_for=["extraction"]),
        ],
    )
    plan = _plan(g)
    assert plan.provider == "chosen"
    assert _reasons(plan) == {"nokey": "unusable", "other": "not_for_task"}


def test_r_a4_a_pin_and_a_request_preference_name_their_rule(monkeypatch):
    g = _gw(
        monkeypatch,
        [
            _make_provider(name="a", priority=1, use_for=["chat"]),
            _make_provider(name="b", priority=2, use_for=["chat"]),
        ],
    )
    g.set_provider_override("b")
    plan = _plan(g)
    assert (plan.provider, plan.rule) == ("b", "provider_override")
    assert _reasons(plan) == {"a": "outranked"}

    g2 = _gw(
        monkeypatch,
        [
            _make_provider(name="a", priority=1, use_for=["chat"]),
            _make_provider(name="b", priority=2, use_for=["chat"]),
        ],
    )
    plan2 = _plan(g2, prefer="b")
    assert (plan2.provider, plan2.rule) == ("b", "prefer_request")


def test_r_a5_nothing_chosen_is_a_plan_with_every_reason(monkeypatch):
    g = _gw(
        monkeypatch,
        [_make_provider(name="cloud", priority=1, routing_tier="public", use_for=["chat"])],
    )
    plan = _plan(g, routing_tier="export_controlled")
    assert plan.provider == "" and plan.model == "" and plan.rule == "none"
    assert _reasons(plan) == {"cloud": "posture"}


def test_r_a6_two_turns_on_one_gateway_keep_their_own_plan(monkeypatch):
    g = _gw(
        monkeypatch,
        [
            _make_provider(name="a", priority=1, use_for=["chat"]),
            _make_provider(name="b", priority=2, use_for=["chat"]),
        ],
    )
    barrier = threading.Barrier(2)
    seen: dict[str, str] = {}

    def run(label: str, pin: str):
        with g.turn():
            g.set_provider_override(pin)
            g._select_provider("chat")
            barrier.wait(timeout=5)
            seen[label] = g._turn_state().route.provider

    ts = [
        threading.Thread(target=run, args=("one", "a")),
        threading.Thread(target=run, args=("two", "b")),
    ]
    [t.start() for t in ts]
    [t.join(timeout=10) for t in ts]
    assert seen == {"one": "a", "two": "b"}


def _traced(monkeypatch):
    monkeypatch.setenv("CA_FAKE_KEY", "sk-test-not-real")
    with patch.object(gw.Gateway, "_load_config", lambda self: None):
        g = gw.Gateway()
    g.providers = [
        gw.LLMProvider(
            name="site-model",
            endpoint="https://llm.example.internal/v1",
            model="m-1",
            uid="u1",
            api_key_env="CA_FAKE_KEY",
            priority=1,
            use_for=["chat", "fallback"],
            routing_tier="public",
        ),
        gw.LLMProvider(
            name="spare",
            endpoint="https://llm.example.internal/v2",
            model="m-2",
            uid="u2",
            api_key_env="CA_FAKE_KEY",
            priority=2,
            use_for=["chat", "fallback"],
            routing_tier="public",
        ),
    ]
    mem = InMemoryTraceProvider()
    g.set_tracer(mem)
    g._call_provider_with_tools = lambda p, m, s, t, mt, **kw: gw.CompletionResponse(
        text="ok", provider=p.name, model=p.model, success=True
    )

    def stream(p, m, s, t, mt, **kw):
        yield gw.StreamChunk(type="text", text="ok")
        yield gw.StreamChunk(type="done")

    g._stream_provider = stream
    return g, mem


def _route_of(mem):
    [trace] = mem.traces
    [gen] = mem.get_generations(trace["id"])
    return gen["metadata"]["route"]


def test_r_a7_both_traced_paths_carry_the_plan_as_route(monkeypatch):
    for path in ("stream", "complete"):
        g, mem = _traced(monkeypatch)
        with g.turn(surface="app"):
            if path == "stream":
                list(g.stream_with_tools(list(_MESSAGES), system="s", routing_tier="public"))
            else:
                g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="public")
        route = _route_of(mem)
        assert route["provider"] == "site-model" and route["model"] == "m-1", path
        assert route["rule"] == "priority", path
        assert route["removed"] == [{"option": "spare", "reason": "outranked"}], path


def test_r_a7b_a_turn_with_no_recorded_selection_still_carries_a_route(monkeypatch):
    g, mem = _traced(monkeypatch)
    with g.turn(surface="app"):
        g._turn_state().route = None
        g._select_provider = lambda *a, **k: g.providers[0]  # a selection that records nothing
        g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="public")
    from axiom.llm.route_plan import UNRECORDED

    route = _route_of(mem)
    assert route == UNRECORDED
    assert {k: route[k] for k in ("provider", "model", "rule", "removed")} == {
        "provider": "", "model": "", "rule": "unrecorded", "removed": [],
    }


def test_r_a8_the_plan_is_plain_data(monkeypatch):
    g = _gw(
        monkeypatch,
        [
            _make_provider(name="a", priority=1, use_for=["chat"]),
            _make_provider(name="b", priority=2, use_for=["chat"]),
        ],
    )
    d = _plan(g).to_dict()
    assert json.loads(json.dumps(d)) == d
    assert set(d) == {"provider", "model", "rule", "removed", "model_class", "effort", "model_fit", "applied"}


def test_the_codes_a_plan_can_carry_are_a_closed_set(monkeypatch):
    g = _gw(
        monkeypatch,
        [
            _make_provider(name="a", priority=1, use_for=["chat"]),
            _make_provider(name="b", priority=2, api_key_env="NOT_SET_ANYWHERE", use_for=["chat"]),
        ],
    )
    plan = _plan(g)
    assert plan.rule in RULES
    assert all(r.reason in REASONS for r in plan.removed)
