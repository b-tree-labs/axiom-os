# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan, phase C: a controlled turn's trace holds no text.

A trace backend (Langfuse) is a second store for what a turn said. A controlled turn (export
controlled, local-only, an enclave node, an export-control-labelled source in the turn) keeps its
metadata (route, timing, tokens) and nothing it said.

- B-A1: a controlled turn's prompt and reply are replaced by a marker, streamed and not.
- B-A2: the error text of a failed controlled turn is its class name only (provider errors can echo the prompt).
- B-A3: the metadata a dashboard needs is still there on a controlled turn.
- B-A4: a public turn's trace keeps its text.
- B-A5: local-only mode (ADR-293) blanks a turn that asked for ``any``.
"""

from __future__ import annotations

import pytest

from axiom.infra.tracing.in_memory_provider import InMemoryTraceProvider
from axiom.llm import gateway as gw
from axiom.llm.trace_contract import REQUIRED_KEYS, WITHHELD
from tests.test_gateway import _gateway_with_providers, _make_provider

_SECRET = "the enrichment of the fuel is classified-looking text"
_MESSAGES = [{"role": "user", "content": _SECRET}]


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setenv("AXIOM_ACTOR", "@casey:site")
    monkeypatch.setenv("AXIOM_AUDIT_HMAC_KEY", "k" * 32)  # a controlled request needs the node's audit key (#2115)


def _gateway(monkeypatch, *, fail: bool = False):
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
    mem = InMemoryTraceProvider()
    g.set_tracer(mem)

    def complete(provider, messages, system, tools, max_tokens, **kw):
        if fail:
            raise RuntimeError(f"upstream said: could not process {_SECRET}")
        return gw.CompletionResponse(
            text=_SECRET + " (reply)", provider=provider.name, model=provider.model
        )

    def stream(provider, messages, system, tools, max_tokens, **kw):
        if fail:
            raise RuntimeError(f"upstream said: could not process {_SECRET}")
        yield gw.StreamChunk(type="text", text=_SECRET + " (reply)")
        yield gw.StreamChunk(type="usage", input_tokens=9, output_tokens=4)
        yield gw.StreamChunk(type="done")

    g._call_provider_with_tools = complete
    g._stream_provider = stream
    return g, mem


def _run(g, path: str, tier: str):
    try:
        if path == "stream":
            list(g.stream_with_tools(list(_MESSAGES), system="s", routing_tier=tier))
        else:
            g.complete_with_tools(list(_MESSAGES), system="s", routing_tier=tier)
    except Exception:  # noqa: BLE001 - what the caller sees on failure is not this file's concern
        pass


def _everything_sent(mem) -> str:
    return repr((mem.traces, mem.generations, mem.retrievals, mem.scores))


@pytest.mark.parametrize("path", ["stream", "complete"])
def test_b_a1_a_controlled_turn_keeps_no_text(monkeypatch, path):
    g, mem = _gateway(monkeypatch)
    with g.turn(surface="app"):
        _run(g, path, "export_controlled")
    [gen] = mem.generations
    assert gen["prompt"] == WITHHELD and gen["output"] == WITHHELD
    assert "enrichment" not in _everything_sent(mem)


@pytest.mark.parametrize("path", ["stream", "complete"])
def test_b_a2_a_failed_controlled_turn_keeps_only_the_error_class(monkeypatch, path):
    g, mem = _gateway(monkeypatch, fail=True)
    with g.turn(surface="app"):
        _run(g, path, "export_controlled")
    [gen] = mem.generations
    assert gen["metadata"]["error"] == "RuntimeError"
    assert gen["metadata"]["outcome"] == "error"
    assert "enrichment" not in _everything_sent(mem)


def test_b_a3_the_metadata_a_dashboard_needs_is_kept(monkeypatch):
    g, mem = _gateway(monkeypatch)
    with g.turn(surface="app"):
        _run(g, "stream", "export_controlled")
    [trace] = mem.traces
    [gen] = mem.generations
    rec = {**trace["metadata"], **gen["metadata"], "model": gen["model"]}
    assert not [k for k in REQUIRED_KEYS if k not in rec]
    assert (
        rec["provider"] == "local"
        and rec["input_tokens"] == 9
        and rec["tier"] == "export_controlled"
    )
    assert rec["route"]["provider"] == "local"


@pytest.mark.parametrize("path", ["stream", "complete"])
def test_b_a4_a_public_turn_keeps_its_text(monkeypatch, path):
    g, mem = _gateway(monkeypatch)
    g.set_provider_override("cloud")
    with g.turn(surface="app"):
        _run(g, path, "public")
    [gen] = mem.generations
    assert gen["prompt"] == _SECRET
    assert _SECRET in gen["output"]


def test_b_a5_local_only_mode_blanks_a_turn_that_asked_for_any(monkeypatch):
    monkeypatch.setattr("axiom.llm.local_only.active", lambda: True)
    g, mem = _gateway(monkeypatch)
    with g.turn(surface="app"):
        _run(g, "stream", "any")
    [gen] = mem.generations
    assert gen["prompt"] == WITHHELD and gen["output"] == WITHHELD


def test_b_a6_a_failed_public_turn_records_its_error_text(monkeypatch):
    """The error text of an ordinary failure reaches the trace (it was dropped before this change)."""
    g, mem = _gateway(monkeypatch, fail=True)
    g.set_provider_override("cloud")
    with g.turn(surface="app"):
        _run(g, "complete", "public")
    [gen] = mem.generations
    assert "could not process" in gen["metadata"]["error"]
