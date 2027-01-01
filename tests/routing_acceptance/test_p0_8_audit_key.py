# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan, phase A: a controlled request is refused when the node has no audit key (#2115).

Ben decided on 2026-11-18: each node that serves controlled requests sets the key first, then a
guard release refuses a controlled request on a node without one. Without a key the routing
record cannot be signed, so the request was served and nothing was written.

- K-A1: a controlled request with no audit key is refused before anything is sent, streamed and
  not; the reply is one sentence with the fix.
- K-A2: the same request with a key is served.
- K-A3: a public request with no key is served (the key is for controlled requests).
- K-A4: the refusal is a failure with a code a caller can tell apart.
"""

from __future__ import annotations

import pytest

from axiom.llm import gateway as gw
from axiom.llm.gateway import EC_AUDIT_KEY_MISSING
from tests.test_gateway import _gateway_with_providers, _make_provider

_MESSAGES = [{"role": "user", "content": "what is the power?"}]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setenv("AXIOM_ACTOR", "@casey:site")


def _gateway(monkeypatch, *, key: bool):
    monkeypatch.setattr("axiom.infra.audit_log.signing_key", lambda: "k" * 32 if key else None)
    g = _gateway_with_providers(
        [
            _make_provider(
                name="local",
                priority=1,
                routing_tier="export_controlled",
                api_key_env="",
                endpoint="http://localhost:11434/v1",
                placement="local",
                use_for=["chat"],
            ),
            _make_provider(name="cloud", priority=2, routing_tier="public", use_for=["chat"]),
        ],
        monkeypatch,
    )
    sent: list[str] = []

    def call(provider, messages, system, tools, max_tokens, **kw):
        sent.append(provider.name)
        return gw.CompletionResponse(text="250 kW", provider=provider.name, model="m", success=True)

    def stream(provider, messages, system, tools, max_tokens, **kw):
        sent.append(provider.name)
        yield gw.StreamChunk(type="text", text="250 kW")
        yield gw.StreamChunk(type="done")

    g._call_provider_with_tools = call
    g._stream_provider = stream
    return g, sent


def test_k_a1_a_controlled_request_with_no_key_is_refused_before_anything_is_sent(monkeypatch):
    g, sent = _gateway(monkeypatch, key=False)
    out = g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="export_controlled")
    assert not out.success and "audit key" in out.text and "setup audit-key" in out.text
    streamed = "".join(
        c.text
        for c in g.stream_with_tools(list(_MESSAGES), system="s", routing_tier="export_controlled")
        if c.type == "text"
    )
    assert "audit key" in streamed and "setup audit-key" in streamed
    assert sent == []


def test_k_a2_the_same_request_with_a_key_is_served(monkeypatch):
    g, sent = _gateway(monkeypatch, key=True)
    out = g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="export_controlled")
    assert out.success and out.text == "250 kW"
    assert sent == ["local"]


def test_k_a3_a_public_request_with_no_key_is_served(monkeypatch):
    g, sent = _gateway(monkeypatch, key=False)
    g.set_provider_override("cloud")
    out = g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="public")
    assert out.success and sent == ["cloud"]


def test_k_a4_the_refusal_has_its_own_code(monkeypatch):
    g, _sent = _gateway(monkeypatch, key=False)
    out = g.complete_with_tools(list(_MESSAGES), system="s", routing_tier="export_controlled")
    assert out.error == EC_AUDIT_KEY_MISSING
