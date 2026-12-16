# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The trace contract: what every chat turn's trace says, whichever surface ran it.

Routing plan phase C. A dashboard that sets /app beside Open WebUI needs the same fields from
both, on every turn. The gateway is where every model call passes, so it writes them, and a
surface only says which surface it is (``Gateway.turn(surface=...)``) and what it grounded the
turn in (``Gateway.note_grounding``).

Every key in ``REQUIRED_KEYS`` is present on every traced turn. A value that does not apply is
``None``, never absent: ``ttft_ms`` is ``None`` for a reply that arrived whole, and
``cache_read_tokens`` is ``None`` when the server did not say (not reported is not zero,
ADR-272 D6). ``model`` is the generation record's own field; every other key is metadata on the
trace or its generation, and a reader merges the two. Adding a key bumps ``SCHEMA``; removing or renaming one is a new schema.
"""

from __future__ import annotations

from typing import Any

from axiom.llm.route_plan import UNRECORDED

SCHEMA = "axiom.trace/3"  # /2 adds ``route`` (the route plan); /3 adds its effort axis and model class

#: Known surfaces. Any other string is kept as given, so a new surface appears on the dashboard
#: before it appears here, but an empty one is recorded as ``"unknown"`` and shows as a gap.
#: What a trace holds in place of the text of a controlled turn (export controlled, local-only, an
#: enclave node, a labelled source). The metadata stays; the words never reach the trace backend.
WITHHELD = "[withheld: controlled turn]"

SURFACES = ("app", "openai-shim", "cli", "headless", "agent")

#: Written when the trace opens: who asked and what was asked of the router.
OPEN_KEYS = ("schema", "surface", "session_id", "task", "tier")

#: Written when the turn ends: what answered, how fast, at what cost, and how it went.
CLOSE_KEYS = (
    "provider",
    "model",
    "outcome",
    "ttft_ms",
    "total_ms",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "grounding",
    "route",
)

REQUIRED_KEYS = OPEN_KEYS + CLOSE_KEYS


def open_metadata(*, surface: str, session_id: str, task: str, tier: str) -> dict[str, Any]:
    """The keys written when a turn's trace opens."""
    return {
        "schema": SCHEMA,
        "surface": surface or "unknown",
        "session_id": session_id or "",
        "task": task,
        "tier": tier or "any",
    }


def grounding(retrieved: int = 0, corpora: list[str] | None = None) -> dict[str, Any]:
    """What a turn was grounded in. A turn that retrieved nothing says so: ``retrieved`` 0."""
    return {"retrieved": max(0, int(retrieved or 0)), "corpora": list(corpora or [])}


def close_metadata(
    *,
    provider: str,
    model: str,
    error: str | None,
    ttft_ms: int | None,
    total_ms: int,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int | None,
    cache_write_tokens: int | None,
    grounded: dict[str, Any] | None,
    route: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The keys written when a turn ends. ``error`` set means the turn failed."""
    return {
        "provider": provider or "",
        "model": model or "",
        "outcome": "error" if error else "ok",
        "ttft_ms": None if ttft_ms is None else max(0, int(ttft_ms)),
        "total_ms": max(0, int(total_ms)),
        "input_tokens": int(input_tokens or 0),
        "output_tokens": int(output_tokens or 0),
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "grounding": grounded if grounded is not None else grounding(),
        "route": route if route is not None else UNRECORDED,
    }
