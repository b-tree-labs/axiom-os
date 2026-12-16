# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan, Phase 1 acceptance (docs/working/routing-build-plan-2026-11-12.md, section 4).

P1.1, one gateway per process (RS-P2, F11, F12), first slice: per-turn selection state.

The gateway carried four pieces of per-turn state on the instance: the provider override, the model
override, ``last_selected`` (what answered, for the reply stamp) and ``last_failure`` (the plain
sentence for a call that got no answer). The web route built a gateway per turn, so nothing was
shared; one gateway per process would have leaked one person's override and last selection into
another person's turn. These tests hold the state to its turn.

- P1.1-A1: two interleaved turns on one gateway, in threads, each see only their own overrides,
  their own ``last_selected`` and their own ``last_failure``.
- P1.1-A2: the same with two asyncio tasks.
- P1.1-A3: outside a turn the gateway behaves exactly as before (one caller, no change).
- P1.1-A4: the web chat route builds at most one gateway per process across N requests, and a
  turn's override does not reach the next request.
- P1.1-A5: local-only (ADR-293) still applies per turn on the shared gateway: a local-only turn
  answers locally while a concurrent ordinary turn answers from the cloud provider.

The network is never reached: the provider call is replaced by a recorder.
"""

from __future__ import annotations

import asyncio
import threading

import pytest

from axiom.llm.gateway import CompletionResponse, LLMGatewayError
from tests.test_gateway import _gateway_with_providers, _make_provider


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    """No classifier on this machine and no workspace declaration from the operator's settings."""
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)


def _shared_gateway(monkeypatch):
    gw = _gateway_with_providers(
        [
            _make_provider(name="cloud", routing_tier="public", priority=1),
            _make_provider(name="alpha", routing_tier="any", priority=2),
            _make_provider(name="beta", routing_tier="any", priority=3),
            _make_provider(
                name="local", routing_tier="export_controlled", priority=4, api_key_env="",
                endpoint="http://localhost:11434/v1", placement="local",
            ),
        ],
        monkeypatch,
    )

    def call(provider, messages, system, tools, max_tokens, **kw):
        if provider.name == "beta":
            raise LLMGatewayError("upstream said no", status=503, provider="beta")
        return CompletionResponse(text=f"from {provider.name}", provider=provider.name, model=provider.model)

    gw._call_provider_with_tools = call
    return gw


_MSGS = [{"role": "user", "content": "hello"}]


def _turn(gw, provider: str, model: str, gate, out: dict, key: str) -> None:
    """One turn: pin a provider and model, wait for the other turn, ask, wait again, read the state."""
    with gw.turn():
        gw.set_provider_override(provider)
        gw.set_model_override(model)
        gate()
        gw.complete_with_tools(_MSGS)
        gate()
        out[key] = {
            "provider_override": gw._provider_override,
            "model_override": gw._model_override,
            "last_selected": getattr(gw.last_selected, "name", None),
            "last_model": getattr(gw.last_selected, "model", None),
            "last_failure": gw.last_failure,
        }


def _assert_own_state(out: dict) -> None:
    a, b = out["a"], out["b"]
    assert (a["provider_override"], a["model_override"]) == ("alpha", "model-a")
    assert (b["provider_override"], b["model_override"]) == ("beta", "model-b")
    assert (a["last_selected"], a["last_model"]) == ("alpha", "model-a")
    assert a["last_failure"] is None, "turn A answered; turn B's failure is not A's"
    assert b["last_selected"] is None, "turn B got no answer; A's selection is not B's"
    assert b["last_failure"], "turn B's failure sentence is its own"


def test_p1_1_a1_interleaved_threads_each_see_only_their_own_turn_state(monkeypatch):
    gw = _shared_gateway(monkeypatch)
    barrier = threading.Barrier(2, timeout=10)
    out: dict = {}
    threads = [
        threading.Thread(target=_turn, args=(gw, "alpha", "model-a", barrier.wait, out, "a")),
        threading.Thread(target=_turn, args=(gw, "beta", "model-b", barrier.wait, out, "b")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    _assert_own_state(out)


def test_p1_1_a2_interleaved_asyncio_tasks_each_see_only_their_own_turn_state(monkeypatch):
    gw = _shared_gateway(monkeypatch)
    out: dict = {}

    async def turn(provider, model, key):
        with gw.turn():
            gw.set_provider_override(provider)
            gw.set_model_override(model)
            await asyncio.sleep(0)  # the other task runs here, between set and ask
            gw.complete_with_tools(_MSGS)
            await asyncio.sleep(0)  # and here, between ask and read
            out[key] = {
                "provider_override": gw._provider_override,
                "model_override": gw._model_override,
                "last_selected": getattr(gw.last_selected, "name", None),
                "last_model": getattr(gw.last_selected, "model", None),
                "last_failure": gw.last_failure,
            }

    async def main():
        await asyncio.gather(turn("alpha", "model-a", "a"), turn("beta", "model-b", "b"))

    asyncio.run(main())
    _assert_own_state(out)


def test_p1_1_a3_outside_a_turn_one_caller_sees_no_change(monkeypatch):
    gw = _shared_gateway(monkeypatch)
    assert gw.last_selected is None and gw.last_failure is None
    gw.set_provider_override("alpha")
    gw.complete_with_tools(_MSGS)
    assert gw._provider_override == "alpha" and gw.last_selected.name == "alpha"
    # Plain assignment still works for the callers and tests that write the attributes directly.
    gw._provider_override = "beta"
    gw.complete_with_tools(_MSGS)
    assert gw.last_selected is None and gw.last_failure
    # A turn starts from the gateway's own overrides (the CLI's --provider) and gives its changes back
    # to nobody: after it ends the gateway reads as it did before.
    with gw.turn():
        assert gw._provider_override == "beta"
        gw.set_provider_override("alpha")
        gw.complete_with_tools(_MSGS)
        assert gw.last_selected.name == "alpha" and gw.last_failure is None
    assert gw._provider_override == "beta" and gw.last_selected is None and gw.last_failure


def test_p1_1_a4_the_web_route_builds_one_gateway_per_process(monkeypatch):
    from axiom.extensions.builtins.chat import api, headless
    from axiom.llm import gateway as gw_mod

    built: list = []
    real_init = gw_mod.Gateway.__init__

    def counting_init(self, *a, **kw):
        built.append(self)
        real_init(self, *a, **kw)

    def no_config(self):
        self.providers = [_make_provider(name="alpha"), _make_provider(name="beta", priority=20)]

    monkeypatch.setenv("FAKE_KEY", "sk-test-fake-key")
    monkeypatch.setattr(gw_mod.Gateway, "__init__", counting_init)
    monkeypatch.setattr(gw_mod.Gateway, "_load_config", no_config)
    monkeypatch.setattr("axiom.extensions.builtins.chat.bound_model.apply_bound_model", lambda g, **k: None)
    api._reset_process_gateway()

    seen: list = []

    class FakeHeadless:
        def __init__(self, gateway, turn_deadline):
            self.gateway = gateway
            self.agent = type("A", (), {"set_render_provider": lambda s, r: None})()

        def new_scope(self, session=None, tenant_id=None):
            return type("S", (), {})()

        def turn(self, text, scope=None):
            # What a turn saw on entry, then a /model of its own that must not reach the next request.
            seen.append((self.gateway._provider_override, self.gateway.last_selected))
            self.gateway.set_provider_override("beta")
            self.gateway.last_selected = self.gateway.providers[0]
            return "ok"

    monkeypatch.setattr(headless, "HeadlessChat", FakeHeadless)
    try:
        for _ in range(5):
            assert api._default_turn_runner(object(), "hi", render=None) == "ok"
    finally:
        api._reset_process_gateway()
    assert len(built) == 1, f"the web route built {len(built)} gateways for 5 requests"
    assert seen == [(None, None)] * 5, "a turn's override or selection reached the next request"


def test_p1_1_a5_local_only_still_applies_per_turn_on_the_shared_gateway(monkeypatch):
    from axiom.llm.router import QueryRouter

    gw = _shared_gateway(monkeypatch)
    router = QueryRouter()
    barrier = threading.Barrier(2, timeout=10)
    out: dict = {}

    def turn(session_mode, key):
        with gw.turn():
            decision = None
            tier = "any"
            if session_mode == "local_only":
                decision = router.classify("an ordinary question", session_mode=session_mode)
                tier = getattr(decision.tier, "value", decision.tier)
            else:
                gw.set_provider_override("cloud")  # this pin must not reach the local-only turn
            barrier.wait()
            resp = gw.complete_with_tools(_MSGS, routing_tier=tier, routing_decision=decision, principal="@tester")
            barrier.wait()
            out[key] = (tier, resp.provider, getattr(gw.last_selected, "name", None))

    threads = [
        threading.Thread(target=turn, args=("local_only", "lo")),
        threading.Thread(target=turn, args=("ordinary", "pub")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert out["lo"] == ("export_controlled", "local", "local")
    assert out["pub"][1:] == ("cloud", "cloud")
