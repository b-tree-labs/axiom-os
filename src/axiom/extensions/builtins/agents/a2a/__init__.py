# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Agent-to-agent messaging through a swappable provider (ADR-276 amendment).

Callers use the agents skills. This package is the seam they stand on: the
neutral vocabulary, the provider contract, the gate, the store and the fake.
No provider is named here.
"""

from . import fake  # noqa: F401 - registers the in-memory provider
from .gate import Decider, Decision, axiom_decider
from .provider import AgentProvider, Capabilities, ProviderError
from .registry import SETTING, register_provider, resolve_provider
from .seam import AgentSeam, Received, Result, build_seam
from .store import A2AStore

__all__ = [
    "A2AStore",
    "AgentProvider",
    "AgentSeam",
    "Capabilities",
    "Decider",
    "Decision",
    "ProviderError",
    "Received",
    "Result",
    "SETTING",
    "axiom_decider",
    "build_seam",
    "register_provider",
    "resolve_provider",
]
