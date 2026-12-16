# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan, phase C acceptance: the trace contract.

docs/working/routing-build-plan-2026-11-12.md, section 5a, phase C. Done when every /app turn
carries the trace metadata, so a dashboard can set time to first token, tokens and grounding for
/app beside Open WebUI. The contract is ``axiom.llm.trace_contract``.

- C-A1: a streamed turn's trace carries every required key, and the first-token time sits inside
  the total time.
- C-A2: a non-streamed tool turn is traced too, with every required key and no first-token time
  (a reply that arrives whole has none to report).
- C-A3: a turn that fails still carries every required key, and says it failed.
- C-A4: grounding set during the turn reaches the trace; a turn that retrieved nothing says 0.
- C-A5: the surface is the one the turn was opened for; two turns in two threads never mix.
- C-A6: a trace backend that raises costs the caller nothing.
- C-A7: the web chat route opens its turn as surface ``app``.

The provider is a recorder; nothing reaches the network.
"""

from __future__ import annotations

import threading
from unittest.mock import patch

from axiom.infra.tracing.in_memory_provider import InMemoryTraceProvider
from axiom.llm import gateway as gw
from axiom.llm.trace_contract import REQUIRED_KEYS, SCHEMA

_MESSAGES = [{"role": "user", "content": "what is the power?"}]


def _provider():
    return gw.LLMProvider(
        name="site-model",
        endpoint="https://llm.example.internal/v1",
        model="m-1",
        uid="uid-site",
        api_key_env="CA_FAKE_KEY",
        priority=1,
        use_for=["chat", "fallback"],
        routing_tier="public",
    )


def _gateway(monkeypatch, *, fail: bool = False):
    monkeypatch.setenv("CA_FAKE_KEY", "sk-test-not-real")
    monkeypatch.setenv("AXIOM_ACTOR", "@casey:site")
    with patch.object(gw.Gateway, "_load_config", lambda self: None):
        g = gw.Gateway()
    g.providers = [_provider()]
    mem = InMemoryTraceProvider()
    g.set_tracer(mem)

    def complete(provider, messages, system, tools, max_tokens, **kw):
        if fail:
            raise RuntimeError("boom")
        return gw.CompletionResponse(
            text="250 kW", provider=provider.name, model=provider.model, success=True
        )

    def stream(provider, messages, system, tools, max_tokens, **kw):
        if fail:
            raise RuntimeError("boom")
        yield gw.StreamChunk(type="text", text="250 ")
        yield gw.StreamChunk(type="text", text="kW")
        yield gw.StreamChunk(
            type="usage",
            input_tokens=30,
            output_tokens=5,
            cache_read_tokens=20,
            cache_reported=True,
        )
        yield gw.StreamChunk(type="done")

    g._call_provider_with_tools = complete
    g._stream_provider = stream
    return g, mem


def _drain(g, **kw):
    return list(g.stream_with_tools(list(_MESSAGES), system="s", routing_tier="public", **kw))


def _record(mem):
    """The one trace and its one generation, merged into the dict a dashboard would read."""
    assert len(mem.traces) == 1, mem.traces
    [trace] = mem.traces
    gens = mem.get_generations(trace["id"])
    assert len(gens) == 1, gens
    return {**trace["metadata"], **gens[0]["metadata"], "model": gens[0]["model"]}


def test_c_a1_a_streamed_turn_carries_every_required_key(monkeypatch):
    g, mem = _gateway(monkeypatch)
    with g.turn(surface="app"):
        _drain(g)
    rec = _record(mem)
    missing = [k for k in REQUIRED_KEYS if k not in rec]
    assert not missing, f"trace is missing {missing}"
    assert rec["schema"] == SCHEMA
    assert rec["outcome"] == "ok"
    assert rec["provider"] == "site-model" and rec["model"] == "m-1"
    assert rec["input_tokens"] == 30 and rec["output_tokens"] == 5
    assert rec["cache_read_tokens"] == 20
    assert rec["ttft_ms"] is not None and 0 <= rec["ttft_ms"] <= rec["total_ms"]


def test_c_a2_a_non_streamed_tool_turn_is_traced_without_a_first_token_time(monkeypatch):
    g, mem = _gateway(monkeypatch)
    with g.turn(surface="app"):
        g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="public")
    rec = _record(mem)
    assert not [k for k in REQUIRED_KEYS if k not in rec]
    assert rec["ttft_ms"] is None
    assert rec["outcome"] == "ok" and rec["total_ms"] >= 0


def test_c_a3_a_failed_turn_still_carries_every_key_and_says_it_failed(monkeypatch):
    g, mem = _gateway(monkeypatch, fail=True)
    with g.turn(surface="app"):
        try:
            _drain(g)
        except Exception:  # noqa: BLE001 - what the caller sees on failure is not this test's concern
            pass
    rec = _record(mem)
    assert not [k for k in REQUIRED_KEYS if k not in rec]
    assert rec["outcome"] == "error"
    assert rec["ttft_ms"] is None


def test_c_a4_grounding_reaches_the_trace(monkeypatch):
    g, mem = _gateway(monkeypatch)
    with g.turn(surface="app"):
        g.note_grounding(retrieved=4, corpora=["rag-org"])
        _drain(g)
    rec = _record(mem)
    assert rec["grounding"] == {"retrieved": 4, "corpora": ["rag-org"]}

    g2, mem2 = _gateway(monkeypatch)
    with g2.turn(surface="app"):
        _drain(g2)
    assert _record(mem2)["grounding"] == {"retrieved": 0, "corpora": []}


def test_c_a5_two_turns_in_two_threads_never_mix_surface_or_grounding(monkeypatch):
    g, mem = _gateway(monkeypatch)
    barrier = threading.Barrier(2)

    def run(surface: str, n: int):
        with g.turn(surface=surface):
            g.note_grounding(retrieved=n)
            barrier.wait(timeout=5)
            _drain(g)

    threads = [
        threading.Thread(target=run, args=("app", 3)),
        threading.Thread(target=run, args=("openai-shim", 0)),
    ]
    [t.start() for t in threads]
    [t.join(timeout=10) for t in threads]
    by_surface = {}
    for trace in mem.traces:
        gen = mem.get_generations(trace["id"])[0]
        by_surface[trace["metadata"]["surface"]] = gen["metadata"]["grounding"]["retrieved"]
    assert by_surface == {"app": 3, "openai-shim": 0}


def test_c_a6_a_failing_trace_backend_costs_the_caller_nothing(monkeypatch):
    g, _mem = _gateway(monkeypatch)

    class Exploding:
        def start_trace(self, *a, **k):
            raise RuntimeError("langfuse down")

        def log_generation(self, *a, **k):
            raise RuntimeError("langfuse down")

        def score(self, *a, **k):
            raise RuntimeError("langfuse down")

    g.set_tracer(Exploding())
    with g.turn(surface="app"):
        chunks = _drain(g)
        done = g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="public")
    assert "".join(c.text for c in chunks if c.type == "text") == "250 kW"
    assert done.success


def test_c_a7_the_web_chat_route_opens_its_turn_as_surface_app(monkeypatch):
    from axiom.extensions.builtins.chat import api

    seen: list[str] = []

    class _Gw:
        @staticmethod
        def turn(surface=""):
            import contextlib

            seen.append(surface)
            return contextlib.nullcontext()

    class _Headless:
        def __init__(self, **kw):
            self.agent = type("A", (), {"set_render_provider": lambda self, r: None})()

        def new_scope(self, **kw):
            return type("S", (), {})()

        def turn(self, text, scope=None):
            return "ok"

    from axiom.extensions.builtins.chat import headless

    monkeypatch.setattr(api, "_process_gateway", lambda: _Gw())
    monkeypatch.setattr(headless, "HeadlessChat", _Headless)
    api._default_turn_runner(type("Sess", (), {})(), "hi", lambda *a, **k: None)
    assert seen == ["app"]


def test_c_a8_the_open_webui_shim_builds_its_gateway_as_surface_openai_shim(monkeypatch):
    from axiom.extensions.builtins.http import chat_server

    agent = chat_server._build_agent(principal="@casey:site")
    assert agent.gateway.surface == "openai-shim"
    with agent.gateway.turn() as turn:
        assert turn.surface == "openai-shim"
