# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What a sub-agent is started with, so its prompt cache is read and not re-paid (ADR-233 part 1;
spec-routing-strategies C22 rule 4; ADR-272 D2).

A provider's prompt cache belongs to one model and one exact prefix. A spawn that ignores that pays
full price for a prefix the parent, or a sibling, has just paid for. :func:`plan_spawn` is the rule
every spawn goes through; it is pure:

(a) every sub-agent of a type starts from one byte-identical prefix: its system text and its tool
    definitions in one order (sorted by name), so a second spawn reads the cache the first wrote;
(b) a fork that inherits its parent's context on the parent's model keeps the parent's system text,
    tools and messages byte for byte and appends, so it reads the parent's cache;
(c) a sub-agent on another model gets a brief (``axiom.llm.lanes.build_brief``), never the parent's
    history: that model has no cache of it, and the history may not be its to read;
(d) the model class and the effort come from the kinds-of-work table, decided at spawn and held
    for the run;
(e) siblings that share a prefix start after the first one's cache write completes, or after a
    short bounded wait (:class:`PrefixGate`), so they do not each pay full price for it.

The expert lane of a conversation is rule (c) applied to the conversation itself.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

#: How a spawn's context was made.
CONTEXTS = ("fresh", "fork", "brief")

#: Why a context is not what was asked for.
REASONS = ("", "another_model")

#: The longest a sibling waits for the first call's cache write, in seconds.
SIBLING_WAIT_S = 2.0


def _tool_name(tool: Any) -> str:
    if isinstance(tool, dict):
        return str((tool.get("function") or {}).get("name") or tool.get("name") or "")
    return ""


def ordered_tools(tools: Sequence[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Tool definitions in the one order a type always sends them: by name."""
    return sorted((dict(t) for t in tools or ()), key=_tool_name)


def prefix_sha256(
    system: str, tools: Sequence[dict[str, Any]] | None, *, ordered: bool = True
) -> str:
    """The hash of a request prefix: the system text and the tool definitions as they will be sent."""
    listed = ordered_tools(tools) if ordered else [dict(t) for t in tools or ()]
    blob = json.dumps(
        {"system": system, "tools": listed},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ParentContext:
    """What the parent's own requests are made of, as it last sent them."""

    model: str
    system: str
    tools: list[dict[str, Any]] = field(default_factory=list)
    messages: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class SpawnPlan:
    """What a sub-agent's first request is, decided once at spawn and held for its run."""

    type: str
    model: str
    #: One of :data:`CONTEXTS`.
    context: str
    system: str
    tools: list[dict[str, Any]]
    messages: list[dict[str, Any]]
    prefix_sha256: str
    #: The kind of work, and the model class and effort its row gives (rule d).
    kind: str = ""
    model_class: str = ""
    effort: str = ""
    #: One of :data:`REASONS`.
    reason: str = ""
    #: What a ``brief`` context was given, by reference (``lanes.Brief.record``), or None.
    brief: dict[str, Any] | None = None


def plan_spawn(
    type: str,  # noqa: A002 - ADR-233's name for the persona
    prompt: str,
    *,
    model: str,
    system: str = "",
    tools: Sequence[dict[str, Any]] | None = None,
    parent: ParentContext | None = None,
    fork: bool = False,
    question_kind: str = "",
    strategy: Any = None,
) -> SpawnPlan:
    """The first request of a sub-agent of ``type`` asked ``prompt``, on ``model``.

    ``system`` and ``tools`` are the type's own. ``fork`` asks for the parent's context: it is kept
    byte for byte on the parent's model, and becomes a brief on any other.
    """
    from axiom.llm.effort_seat import decide_effort

    decision = decide_effort(prompt, question_kind=question_kind, strategy=strategy)
    held = {"kind": decision.kind, "model_class": decision.model_class, "effort": decision.level}
    asked = {"role": "user", "content": prompt}
    if fork and parent is not None and parent.model == model:
        return SpawnPlan(
            type=type,
            model=model,
            context="fork",
            system=parent.system,
            tools=[dict(t) for t in parent.tools],
            messages=[*(dict(m) for m in parent.messages), asked],
            prefix_sha256=prefix_sha256(parent.system, parent.tools, ordered=False),
            **held,
        )
    listed = ordered_tools(tools)
    digest = prefix_sha256(system, listed)
    if fork and parent is not None:
        from axiom.llm.lanes import build_brief

        brief = build_brief([*parent.messages, asked])
        return SpawnPlan(
            type=type,
            model=model,
            context="brief",
            system=system,
            tools=listed,
            messages=[brief.message],
            prefix_sha256=digest,
            reason="another_model",
            brief=brief.record,
            **held,
        )
    return SpawnPlan(
        type=type,
        model=model,
        context="fresh",
        system=system,
        tools=listed,
        messages=[asked],
        prefix_sha256=digest,
        **held,
    )


def held(plan: SpawnPlan, message: str = "") -> tuple[str, str]:
    """The class and effort of every later call of the run: what was decided at spawn, whatever
    ``message`` asks."""
    return plan.model_class, plan.effort


@dataclass
class Ticket:
    """One sub-agent's place at the gate."""

    #: True for the first caller of a (model, prefix): it writes the cache the others read.
    leader: bool
    waited_s: float = 0.0
    #: The wait ended because the bound passed, not because the write completed.
    timed_out: bool = False
    _release: Callable[[], None] | None = None

    def done(self) -> None:
        """The first call's cache write has completed (its first response arrived): release the siblings."""
        if self._release is not None:
            self._release()


class PrefixGate:
    """Holds the siblings of a (model, prefix) until the first call's cache write completes (rule e).

    The first caller goes at once and calls :meth:`Ticket.done` when its response starts. A sibling
    that arrives meanwhile waits for that, or for ``max_wait_s``, whichever is first, and then goes:
    a slow or failed first call never holds the others longer than the bound.
    """

    def __init__(
        self, *, max_wait_s: float = SIBLING_WAIT_S, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._max_wait_s = max_wait_s
        self._clock = clock
        self._lock = threading.Lock()
        self._writes: dict[tuple[str, str], threading.Event] = {}

    def enter(self, model: str, prefix: str) -> Ticket:
        key = (model, prefix)
        with self._lock:
            event = self._writes.get(key)
            if event is None:
                event = self._writes[key] = threading.Event()
                return Ticket(leader=True, _release=event.set)
        if event.is_set():
            return Ticket(leader=False)
        start = self._clock()
        arrived = event.wait(self._max_wait_s)
        return Ticket(leader=False, waited_s=self._clock() - start, timed_out=not arrived)

    def forget(self, model: str, prefix: str) -> None:
        """The prefix is no longer warm (its cache lifetime passed): the next caller leads again."""
        with self._lock:
            self._writes.pop((model, prefix), None)


__all__ = [
    "CONTEXTS",
    "REASONS",
    "SIBLING_WAIT_S",
    "ParentContext",
    "PrefixGate",
    "SpawnPlan",
    "Ticket",
    "held",
    "ordered_tools",
    "plan_spawn",
    "prefix_sha256",
]
