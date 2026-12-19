# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Routing build plan P1.1: the chat names its model through the selector, not the first list entry.

``Gateway.active_provider`` is the first usable provider and ignores a pin, the preferred-provider
setting and the tier, so the banner, ``/status`` and the image-attachment format could name a model
the next call would not use. The chat code asks ``predicted_provider`` instead.

- U-A1: with a pin, ``predicted_provider`` is the pinned provider, not the first entry.
- U-A2: an object that is not a Gateway (a test double, a remote stub) keeps answering ``active_provider``.
- U-A3: no chat or served-chat module reads ``.active_provider`` any more (a static check).
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from axiom.llm.gateway import predicted_provider
from tests.test_gateway import _gateway_with_providers, _make_provider


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr(
        "axiom.extensions.builtins.settings.store.SettingsStore.get",
        lambda self, key, default=None: default,
    )
    monkeypatch.setattr("axiom.llm.router.OllamaClassifier._check_available", lambda self: False)
    monkeypatch.setattr("axiom.llm.router._workspace_local_only", lambda: False)


def test_u_a1_a_pin_is_the_predicted_provider(monkeypatch):
    g = _gateway_with_providers(
        [
            _make_provider(name="first", priority=1, use_for=["chat"]),
            _make_provider(name="pinned", priority=2, use_for=["chat"]),
        ],
        monkeypatch,
    )
    g.set_provider_override("pinned")
    assert g.active_provider.name == "first"
    assert predicted_provider(g).name == "pinned"


def test_u_a2_a_double_that_is_not_a_gateway_keeps_answering_active_provider():
    provider = SimpleNamespace(name="x", model="m")
    assert predicted_provider(SimpleNamespace(active_provider=provider)) is provider
    assert predicted_provider(SimpleNamespace()) is None


def test_u_a2b_a_mock_with_a_gateway_spec_is_not_a_gateway():
    from unittest.mock import MagicMock

    from axiom.llm.gateway import Gateway

    double = MagicMock(spec=Gateway)
    double.active_provider = SimpleNamespace(name="test")
    assert predicted_provider(double).name == "test"


_CHAT_ROOTS = (
    "src/axiom/extensions/builtins/chat",
    "src/axiom/extensions/builtins/http/chat_server.py",
    "src/axiom/extensions/builtins/whoami",
)


def test_u_a3_no_chat_module_reads_active_provider():
    root = Path(__file__).resolve().parents[2]
    offenders = []
    for rel in _CHAT_ROOTS:
        base = root / rel
        files = [base] if base.is_file() else sorted(base.rglob("*.py"))
        for f in files:
            if "/tests/" in f.as_posix():
                continue
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("#", 1)[0]
                if (
                    re.search(r"\.active_provider\b|\"active_provider\"", code)
                    and "``active_provider``" not in line
                ):
                    offenders.append(f"{f.relative_to(root)}:{n}: {line.strip()}")
    assert not offenders, "\n".join(offenders)
