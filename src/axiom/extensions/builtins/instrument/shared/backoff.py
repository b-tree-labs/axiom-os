# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The reconnect back-off every kind's supervisor uses (ADR-275 D8)."""

from __future__ import annotations

import random
from collections.abc import Callable

BACKOFF_BASE_S = 1.0
BACKOFF_CAP_S = 60.0
BACKOFF_JITTER = 0.25


class Backoff:
    """Exponential back-off with jitter: ``min(cap, base·2ⁿ) · (1 + jitter·rng())``."""

    def __init__(
        self,
        *,
        base: float = BACKOFF_BASE_S,
        cap: float = BACKOFF_CAP_S,
        jitter: float = BACKOFF_JITTER,
        rng: Callable[[], float] = random.random,
    ) -> None:
        self.base, self.cap, self.jitter, self._rng = base, cap, jitter, rng
        self._attempt = 0

    def next_delay(self) -> float:
        delay = min(self.cap, self.base * (2**self._attempt))
        if delay < self.cap:
            self._attempt += 1
        return delay * (1.0 + self.jitter * min(1.0, max(0.0, self._rng())))

    def reset(self) -> None:
        self._attempt = 0


__all__ = ["BACKOFF_BASE_S", "BACKOFF_CAP_S", "BACKOFF_JITTER", "Backoff"]
