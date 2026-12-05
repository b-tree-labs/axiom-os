# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The in-memory provider passes the shared conformance suite."""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.agents.a2a.conformance import Pair, ProviderConformance
from axiom.extensions.builtins.agents.a2a.fake import MemoryNetwork, MemoryProvider


class TestMemoryProvider(ProviderConformance):
    @pytest.fixture
    def pair(self):
        net = MemoryNetwork()
        yield Pair(
            a=MemoryProvider("@alpha:one", net),
            b=MemoryProvider("@beta:two", net),
            tamper=net.tamper,
            timeout=2,
        )


class TestMemoryProviderWithoutOptionalCapabilities(ProviderConformance):
    """The same suite with every optional capability off: it degrades, it does not break."""

    @pytest.fixture
    def pair(self):
        from axiom.extensions.builtins.agents.a2a.provider import Capabilities

        net = MemoryNetwork()
        bare = Capabilities()
        yield Pair(
            a=MemoryProvider("@alpha:one", net, bare),
            b=MemoryProvider("@beta:two", net, bare),
            timeout=2,
        )
