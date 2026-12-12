# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan P1.1: the prediction and the call select through one function (RS-P2).

``preview_provider`` (the footer, ``/where``) had its own shorter rule, so it could name a model
the next call would not use.

- S-A1: the prediction honours the task, as the call does.
- S-A2: it honours the preferred-provider setting.
- S-A3: it honours a pin and the request's tier.
- S-A4: predicting changes nothing: no last selection, no route plan, no network probe.
"""

from __future__ import annotations

import pytest

from tests.test_gateway import _gateway_with_providers, _make_provider


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)
    monkeypatch.setenv("AXIOM_ACTOR", "@casey:site")
    _settings(monkeypatch)


def _settings(monkeypatch, **values):
    monkeypatch.setattr(
        "axiom.extensions.builtins.settings.store.SettingsStore.get",
        lambda self, key, default=None: values.get(key, default),
    )


def _two(monkeypatch, **second):
    return _gateway_with_providers(
        [
            _make_provider(name="extract", priority=1, use_for=["extraction"]),
            _make_provider(name="chatter", priority=2, use_for=["chat"], **second),
        ],
        monkeypatch,
    )


def test_s_a1_the_prediction_honours_the_task(monkeypatch):
    g = _two(monkeypatch)
    assert g.preview_provider().name == "chatter" == g._select_provider("chat").name


def test_s_a2_the_prediction_honours_the_preferred_provider_setting(monkeypatch):
    g = _gateway_with_providers(
        [_make_provider(name="a", priority=1, use_for=["chat"]), _make_provider(name="b", priority=2, use_for=["chat"])],
        monkeypatch,
    )
    _settings(monkeypatch, **{"routing.prefer_provider": ["b"], "routing.prefer_when": "always"})
    assert g.preview_provider().name == "b" == g._select_provider("chat").name


def test_s_a3_the_prediction_honours_a_pin(monkeypatch):
    g = _two(monkeypatch)
    g.set_provider_override("extract")
    assert g.preview_provider().name == "extract" == g._select_provider("chat").name


def test_s_a4_predicting_changes_nothing_and_probes_nothing(monkeypatch):
    g = _two(monkeypatch, requires_vpn=True)
    _settings(monkeypatch, **{"routing.prefer_provider": ["chatter"], "routing.prefer_when": "reachable"})
    probed: list[str] = []
    g._check_vpn = lambda p: probed.append(p.name) or False
    assert g.preview_provider().name == "chatter"
    assert probed == []
    assert g.last_selected is None
    assert g._turn_state().route is None
