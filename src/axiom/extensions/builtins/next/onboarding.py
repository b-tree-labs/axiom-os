# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Onboarding as a sequence of cards (``chat.onboarding.steps``), not a page.

A product declares its steps under the ``axiom.chat_onboarding_steps`` entry-point group: a
callable returning :class:`Step` objects (or mappings with the same keys), in order. With none
declared, a bare install uses :data:`DEFAULT_STEPS`. The next unfinished step takes one card slot
on the chat home; the rules that retire a step or the whole sequence live in :mod:`.home`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

log = logging.getLogger(__name__)

ENTRY_POINT_GROUP = "axiom.chat_onboarding_steps"


@dataclass(frozen=True)
class Step:
    """One onboarding card: its id, the words on it, the prompt it fills, and how it is done.

    A step is done when its own card was sent, or when the reader ran any command named in
    ``done_when`` (how it is known to be done).
    """

    id: str
    label: str
    prompt: str
    done_when: tuple[str, ...] = ()


#: A bare install's sequence: generic first questions any site can answer.
DEFAULT_STEPS: tuple[Step, ...] = (
    Step(id="ask", label="Ask what this site can do", prompt="What can you help me with here?"),
    Step(
        id="chart", label="Make a first chart", prompt="Make me a chart of the latest readings",
        done_when=("charts.render", "charts.saved"),
    ),
    Step(
        id="upload", label="Add a document to ask about", prompt="How do I add a document so I can ask about it?",
        done_when=("library.upload",),
    ),
)


def _coerce(raw: Any) -> Step | None:
    if isinstance(raw, Step):
        return raw
    if isinstance(raw, Mapping) and raw.get("id") and raw.get("label") and raw.get("prompt"):
        return Step(
            id=str(raw["id"]), label=str(raw["label"]), prompt=str(raw["prompt"]),
            done_when=tuple(str(x) for x in raw.get("done_when") or ()),
        )
    return None


def declared_steps() -> tuple[Step, ...]:
    """The product's declared steps, else the platform default. A broken declaration is logged
    and skipped, never fatal."""
    steps: list[Step] = []
    try:
        from importlib.metadata import entry_points

        for ep in entry_points(group=ENTRY_POINT_GROUP):
            try:
                found: Iterable[Any] = ep.load()()
                steps.extend(s for s in (_coerce(r) for r in found) if s is not None)
            except Exception as exc:  # noqa: BLE001 - one broken product hook never blocks the home
                log.warning("onboarding steps %s failed to load: %s", ep.name, exc)
    except Exception:  # noqa: BLE001
        pass
    return tuple(steps) or DEFAULT_STEPS


__all__ = ["DEFAULT_STEPS", "ENTRY_POINT_GROUP", "Step", "declared_steps"]
