# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan P1.1: a non-streamed turn falls back as a streamed one does (RS-P2).

The streamed path hands a failed request to the next usable provider; the non-streamed path
(``complete_with_tools``, which the agent's final round and every non-streaming surface use)
returned the first provider's failure. They now share one rule.

- F-A1: a transient failure on the chosen provider hands over to the next, and the next's reply is
  the answer; the reply is stamped with the provider that answered.
- F-A2: a failure that is the request's fault (a rejected key, a bad model) surfaces at once.
- F-A3: when every provider fails, the reply is the first provider's failure in words, and each
  provider was tried once.
- F-A4: a provider the person pinned is never replaced silently, on either path.
- F-A5: a controlled request never falls back to a provider that is not local.
- F-A6: an empty answer from the chosen provider hands over to the next.
"""

from __future__ import annotations

import pytest

from axiom.llm import gateway as gw
from axiom.llm.gateway import EMPTY_ANSWER, PersistentLLMError, TransientLLMError
from tests.test_gateway import _gateway_with_providers, _make_provider

_MESSAGES = [{"role": "user", "content": "what was the peak power?"}]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr(
        "axiom.extensions.builtins.settings.store.SettingsStore.get",
        lambda self, key, default=None: default,
    )
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setenv("AXIOM_ACTOR", "@casey:site")
    monkeypatch.setenv("AXIOM_AUDIT_HMAC_KEY", "k" * 32)  # a controlled request needs the node's audit key (#2115)


def _providers(*specs):
    return [
        _make_provider(name=n, priority=i + 1, use_for=["chat"], **kw)
        for i, (n, kw) in enumerate(specs)
    ]


def _gateway(monkeypatch, providers, behaviour):
    """``behaviour[name]`` is a reply, or an exception to raise, for that provider."""
    g = _gateway_with_providers(providers, monkeypatch)
    tried: list[str] = []

    def call(provider, messages, system, tools, max_tokens, **kw):
        tried.append(provider.name)
        b = behaviour[provider.name]
        if isinstance(b, Exception):
            raise b
        return b

    def stream(provider, messages, system, tools, max_tokens, **kw):
        tried.append(provider.name)
        b = behaviour[provider.name]
        if isinstance(b, Exception):
            raise b
        yield gw.StreamChunk(type="text", text=b.text)
        yield gw.StreamChunk(type="done")

    g._call_provider_with_tools = call
    g._stream_provider = stream
    return g, tried


def _ok(name, text="Peak power was 250 kW."):
    return gw.CompletionResponse(text=text, provider=name, model="m", success=True)


def _ask(g, tier="any"):
    return g.complete_with_tools(list(_MESSAGES), system="s", routing_tier=tier)


def test_f_a1_a_transient_failure_hands_over_and_the_reply_is_stamped_with_the_answerer(
    monkeypatch,
):
    g, tried = _gateway(
        monkeypatch,
        _providers(("a", {}), ("b", {})),
        {"a": TransientLLMError("a timed out"), "b": _ok("b")},
    )
    out = _ask(g)
    assert out.success and out.text == "Peak power was 250 kW."
    assert tried == ["a", "b"]
    assert g.last_selected is not None and g.last_selected.name == "b"


def test_f_a2_a_failure_that_is_the_requests_fault_surfaces_at_once(monkeypatch):
    g, tried = _gateway(
        monkeypatch,
        _providers(("a", {}), ("b", {})),
        {"a": PersistentLLMError("401 bad key"), "b": _ok("b")},
    )
    out = _ask(g)
    assert not out.success
    assert tried == ["a"]


def test_f_a3_when_every_provider_fails_the_first_failure_is_the_reply_and_each_was_tried_once(
    monkeypatch,
):
    g, tried = _gateway(
        monkeypatch,
        _providers(("a", {}), ("b", {})),
        {"a": TransientLLMError("a timed out"), "b": TransientLLMError("b refused the connection")},
    )
    out = _ask(g)
    assert not out.success
    assert tried == ["a", "b"]
    assert "a" in out.text and g.last_failure == out.text


@pytest.mark.parametrize("path", ["complete", "stream"])
def test_f_a4_a_pinned_provider_is_never_replaced_silently(monkeypatch, path):
    g, tried = _gateway(
        monkeypatch,
        _providers(("a", {}), ("b", {})),
        {"a": TransientLLMError("a timed out"), "b": _ok("b")},
    )
    g.set_provider_override("a")
    if path == "complete":
        out = _ask(g)
        assert not out.success
    else:
        list(g.stream_with_tools(list(_MESSAGES), system="s", routing_tier="any"))
    assert tried == ["a"]


def test_f_a5_a_controlled_request_never_falls_back_to_a_provider_that_is_not_local(monkeypatch):
    providers = [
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
    ]
    g, tried = _gateway(
        monkeypatch,
        providers,
        {"local": TransientLLMError("local timed out"), "cloud": _ok("cloud")},
    )
    out = _ask(g, tier="export_controlled")
    assert not out.success
    assert tried == ["local"]


def test_f_a6_an_empty_answer_hands_over_to_the_next_provider(monkeypatch):
    empty = gw.CompletionResponse(text="", provider="a", model="m", success=True)
    g, tried = _gateway(monkeypatch, _providers(("a", {}), ("b", {})), {"a": empty, "b": _ok("b")})
    out = _ask(g)
    assert out.success and out.text == "Peak power was 250 kW."
    assert tried == ["a", "a", "b"]  # a's one retry for an empty reply, then b


def test_the_codes_exist():
    assert EMPTY_ANSWER == "EMPTY_ANSWER"
