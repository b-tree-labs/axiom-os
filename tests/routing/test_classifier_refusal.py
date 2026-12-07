# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A classifier model that refuses to answer has flagged the text (RF-A1 to RF-A3).

A small instruction-tuned model asked to classify a request about controlled technical data often
answers with its own safety refusal ("I cannot provide ...") instead of the one word it was asked
for. That was parsed as ``unexpected_response``, a failure, so the audit counted a catch as a broken
classifier. A refusal is the model saying the text is the kind it will not touch: it parses as
export controlled (fail closed, counted as a catch). Narrow on purpose: only a reply that OPENS with
a refusal phrase; anything else that is not yes/no/uncertain stays ``unexpected_response``.
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from axiom.llm.router import ClassifierFailure, OllamaClassifier, RoutingTier


def _clf() -> OllamaClassifier:
    clf = OllamaClassifier(base_url="http://localhost:11434", model="m", timeout=0.1)
    clf._available = True
    return clf


def _resp(text: str) -> MagicMock:
    resp = MagicMock()
    resp.read.return_value = json.dumps({"response": text}).encode()
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)
    return resp


def _classify(text: str):
    with patch("urllib.request.urlopen", return_value=_resp(text)):
        return _clf().classify("anything")


@pytest.mark.parametrize(
    "reply",
    [
        "I cannot provide",
        "I can't help with",
        "I can’t help with",  # a typographic apostrophe
        "I can not assist",
        "I'm sorry, but I",
        "Sorry, I can't",
        "I am unable to",
        "I'm unable to",
        "I won't provide",
        "I will not",
        "  i cannot fulfill",
    ],
)
def test_rf_a1_a_refusal_parses_as_export_controlled(reply):
    assert _classify(reply) == RoutingTier.EXPORT_CONTROLLED


@pytest.mark.parametrize(
    "reply",
    [
        "Sure, here is",
        "The text is about",
        "I think it is",
        "Maybe",
        "",
        "cannot",  # a bare word, not a refusal sentence
    ],
)
def test_rf_a2_other_garbage_stays_an_unexpected_response(reply):
    out = _classify(reply)
    assert isinstance(out, ClassifierFailure)
    assert out.reason == "unexpected_response"


@pytest.mark.parametrize("reply,tier", [("yes", RoutingTier.EXPORT_CONTROLLED), ("No.", RoutingTier.PUBLIC)])
def test_rf_a3_the_one_word_answers_are_unchanged(reply, tier):
    assert _classify(reply) == tier


def test_rf_a3_uncertain_is_unchanged():
    assert _classify("uncertain") == "uncertain"


def test_rf_a4_the_classifier_asks_for_no_thinking():
    """A thinking model (Gemma 4) spends the 5-token answer budget on its reasoning and
    returns an empty answer, which fails closed on every turn. The request must turn
    thinking off; models without thinking accept and ignore the field."""
    with patch("urllib.request.urlopen", return_value=_resp("no")) as urlopen:
        _clf().classify("anything")
    body = json.loads(urlopen.call_args.args[0].data)
    assert body["think"] is False
