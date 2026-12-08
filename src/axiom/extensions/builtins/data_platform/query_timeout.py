# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Say which data verb hit the statement timeout, and how long it ran (#2683).

A timed-out query used to come back to the caller as "the data query timed out" and leave
nothing in the node's log naming which query it was, so the slow one had to be inferred from
its shape. Every data verb that runs SQL logs a WARNING here when the database cancels it.
"""

from __future__ import annotations

import logging

log = logging.getLogger("axiom.data_platform.query_timeout")

#: How a statement or lock timeout reads, whichever driver raised it.
_TIMEOUT_NAMES = ("QueryCanceled", "QueryCanceledError", "LockNotAvailable")
_TIMEOUT_TEXT = ("statement timeout", "lock timeout", "canceling statement")


def is_timeout(exc: BaseException) -> bool:
    """Whether *exc* is the database cancelling a statement for running too long."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if type(current).__name__ in _TIMEOUT_NAMES:
            return True
        text = str(current).lower()
        if any(t in text for t in _TIMEOUT_TEXT):
            return True
        current = getattr(current, "orig", None) or current.__cause__
    return False


def note_if_timeout(exc: BaseException, *, verb: str, elapsed_s: float, source: str | None = None) -> bool:
    """Log a WARNING naming *verb* and its elapsed time when *exc* is a timeout. Returns whether it was."""
    if not is_timeout(exc):
        return False
    log.warning(
        "data verb %s timed out after %.1f s%s: %s",
        verb,
        elapsed_s,
        f" (reading {source})" if source else "",
        type(exc).__name__,
    )
    return True
