# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan P1.2, slice 1: one place shapes an OpenAI-format request (spec C2).

- H-A1: the OpenAI-format builders (tool call and stream) take their payload from
  ``axiom.llm.shaper`` and set no request field themselves (a static check on their source).
- H-A2: the shaped payload carries what the builders sent before: model, messages, the token-limit
  field the provider takes, the reasoning fields, tools, and for a stream, stream and usage.
- H-A3: a refusal that names the output limit lowers it to the limit it states, once.
- H-A4: a refusal that names no limit, or a limit not below what was sent, lowers nothing.
- H-A5: a call lowered after a refusal is retried once and the lowering is recorded
  (``shaper_adjusted``); a second refusal is the provider's failure.
"""

from __future__ import annotations

import inspect
from unittest.mock import MagicMock

import pytest

from axiom.llm import gateway as gw
from axiom.llm.shaper import Adjustment, lower_after_refusal, shape_openai
from tests.test_gateway import _make_provider

_MESSAGES = [{"role": "user", "content": "hi"}]


def test_h_a1_the_builders_set_no_request_field_themselves():
    for fn in (gw.Gateway._call_openai_with_tools, gw.Gateway._stream_openai):
        src = inspect.getsource(fn)
        assert "shape_openai(" in src, fn.__name__
        for forbidden in (
            "_openai_token_limit(",
            "_reasoning_fields(",
            '"stream_options"',
            '"max_tokens"',
        ):
            assert forbidden not in src, f"{fn.__name__} sets {forbidden} itself"


def test_h_a2_the_shaped_payload_carries_what_the_builders_sent():
    p = _make_provider(name="p", model="qwen")
    s = shape_openai(p, _MESSAGES, "sys", None, 100, stream=False, default_timeout=180)
    assert s.payload["model"] == "qwen" and s.payload["max_tokens"] == 100
    assert s.payload["messages"][0] == {"role": "system", "content": "sys"}
    assert "tools" not in s.payload and "stream" not in s.payload and s.timeout == 180

    tools = [{"type": "function", "function": {"name": "t"}}]
    st = shape_openai(p, _MESSAGES, "sys", tools, 100, stream=True, default_timeout=120)
    assert st.payload["tools"] == tools and st.payload["stream"] is True
    assert st.payload["stream_options"] == {"include_usage": True} and st.timeout == 120


def test_h_a2b_a_model_that_takes_max_completion_tokens_gets_that_field():
    p = _make_provider(name="p", model="gpt-5.6-terra")
    s = shape_openai(p, _MESSAGES, "", None, 100, stream=False, default_timeout=180)
    assert "max_completion_tokens" in s.payload and "max_tokens" not in s.payload


@pytest.mark.parametrize(
    "refusal",
    [
        "max_tokens must be less than or equal to 4096, but got 8192",
        "Invalid 'max_tokens': integer above maximum value. Expected a value <= 4096",
        "This model supports at most 4096 completion tokens, whereas you provided 8192.",
    ],
)
def test_h_a3_a_refusal_naming_the_output_limit_lowers_it_to_that_limit(refusal):
    p = _make_provider(name="p", model="qwen")
    s = shape_openai(p, _MESSAGES, "", None, 8192, stream=False, default_timeout=180)
    lowered = lower_after_refusal(s, refusal)
    assert lowered is not None and lowered.payload["max_tokens"] == 4096
    assert lowered.adjustments == (Adjustment("max_tokens", 8192, 4096, refusal[:160]),)
    assert s.payload["max_tokens"] == 8192  # the shaped request is not changed in place


@pytest.mark.parametrize(
    "refusal",
    [
        "invalid api key",
        "max_tokens must be a positive integer",
        "limit is 16384 tokens for max_tokens",
    ],
)
def test_h_a4_a_refusal_with_no_lower_limit_lowers_nothing(refusal):
    p = _make_provider(name="p", model="qwen")
    s = shape_openai(p, _MESSAGES, "", None, 8192, stream=False, default_timeout=180)
    assert lower_after_refusal(s, refusal) is None


class _Refused(Exception):
    def __init__(self, text, status=400):
        super().__init__(text)
        self.response = MagicMock(status_code=status, text=text)


def _gateway(monkeypatch, replies):
    from tests.test_gateway import _gateway_with_providers

    g = _gateway_with_providers(
        [_make_provider(name="p", model="qwen", priority=1, use_for=["chat"])], monkeypatch
    )
    sent: list[int] = []

    def post(requests_mod, url, payload, headers, *provider, **kw):
        sent.append(payload["max_tokens"])
        r = replies[min(len(sent) - 1, len(replies) - 1)]
        if isinstance(r, Exception):
            raise r
        return r

    monkeypatch.setattr(gw, "_post_with_affinity", post)
    monkeypatch.setattr(
        gw, "_post_with_rate_limit_retry", lambda m, u, p, h, *a, **kw: post(m, u, p, h, *a, **kw)
    )
    return g, sent


def _ok():
    resp = MagicMock()
    resp.json.return_value = {
        "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
        "usage": {},
    }
    return resp


def test_h_a5_a_lowered_call_is_retried_once_and_recorded(monkeypatch):
    g, sent = _gateway(
        monkeypatch, [_Refused("max_tokens must be less than or equal to 4096"), _ok()]
    )
    provider = g.providers[0]
    out = g._call_openai_with_tools(provider, list(_MESSAGES), "", None, 8192)
    assert out.text == "ok" and sent == [8192, 4096]
    assert g._turn_state().adjustments[0].field == "max_tokens"


def test_h_a5b_a_second_refusal_is_the_providers_failure(monkeypatch):
    refusal = _Refused("max_tokens must be less than or equal to 4096")
    g, sent = _gateway(monkeypatch, [refusal, refusal])
    with pytest.raises(Exception):  # noqa: B017 - the provider's own error surfaces
        g._call_openai_with_tools(g.providers[0], list(_MESSAGES), "", None, 8192)
    assert sent == [8192, 4096]


def test_h_a6_a_lowering_is_in_the_turns_trace(monkeypatch):
    from axiom.infra.tracing.in_memory_provider import InMemoryTraceProvider

    monkeypatch.setattr(
        "axiom.extensions.builtins.settings.store.SettingsStore.get",
        lambda self, key, default=None: default,
    )
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    g, sent = _gateway(
        monkeypatch, [_Refused("max_tokens must be less than or equal to 4096"), _ok()]
    )
    mem = InMemoryTraceProvider()
    g.set_tracer(mem)
    with g.turn(surface="app"):
        out = g.complete_with_tools(
            list(_MESSAGES), system="s", routing_tier="any", max_tokens=8192
        )
    assert out.text == "ok" and sent == [8192, 4096]
    [gen] = mem.generations
    assert gen["metadata"]["shaper_adjusted"] == [
        {
            "field": "max_tokens",
            "was": 8192,
            "now": 4096,
            "cause": "max_tokens must be less than or equal to 4096",
        }
    ]
