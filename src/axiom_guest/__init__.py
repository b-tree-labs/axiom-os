# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What code that runs in an Axiom sandbox imports (ADR-20261207-1637 D7).

It ships with Axiom, has no dependency outside the standard library, never imports
``axiom``, and is mounted into every Python sandbox. A kit author writes ordinary functions
and registers them::

    from axiom_guest import normalizer, transform, DerivedEvent

    @normalizer("example/frame-v1")
    def rows(record): ...

    @transform("high_runs", version="1", roles=("level",))
    def derive(reader, start, end, state, params): ...

``reader`` is a proxy: its calls go to the node over the channel, and the node answers only
for what this session may see. The guest never names a site or holds a credential.
"""

from __future__ import annotations

from .registry import (
    Declined,
    DerivedEvent,
    GuestError,
    NotNow,
    Registry,
    deposit_normalizer,
    normalizer,
    registry,
    transform,
)

__all__ = [
    "Declined",
    "DerivedEvent",
    "GuestError",
    "NotNow",
    "Registry",
    "deposit_normalizer",
    "normalizer",
    "registry",
    "transform",
]
