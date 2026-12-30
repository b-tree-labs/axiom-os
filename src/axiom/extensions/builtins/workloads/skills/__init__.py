# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The workloads skills, declared once: ``workloads.list`` and ``workloads.show``.

Both only read, so a person can look at what was offered here and what was
decided. Nothing here offers, admits or cancels. Every surface routes through
the registry; ``axi skills emit-md --ext workloads`` turns these declarations
into the manifest block and each skill's SKILL.md.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from axiom.infra.skill_declarations import NextStep
from axiom.infra.skills import SkillRegistry, SkillSpec

from . import list as _list
from . import show as _show

_SURFACES = ("cli", "mcp", "agent_tool")


def _default_store() -> Any:
    from axiom.extensions.builtins.workloads.store_db import DbWorkloadStore

    return DbWorkloadStore()


_store_factory: Callable[[], Any] = _default_store


def set_store_factory(factory: Callable[[], Any]) -> None:
    """Bind where the skills read from (tests bind the in-memory store here)."""
    global _store_factory
    _store_factory = factory


def reset_store_factory() -> None:
    global _store_factory
    _store_factory = _default_store


def open_store() -> Any:
    return _store_factory()


SPECS = (
    SkillSpec(
        name="workloads.list",
        fn=_list.run,
        description=(
            "The workloads offered to this node and what became of each: working, queued, held "
            "for a person, refused, or finished, with its kind, who offered it and the target it "
            "was placed on. Filter by state or target. Answers 'what delegated work is here and "
            "what is waiting'. Reads only: it offers, admits and cancels nothing."
        ),
        inputs={
            "state": "only workloads in this state (submitted, working, completed, failed, canceled, rejected)",
            "target": "only workloads placed on this execution target",
            "limit": "at most this many, newest first (default 50)",
        },
        surfaces=_SURFACES,
        side_effects=False,
        idempotent=True,
        risk="read",
        requires=(),
        next_steps=(NextStep("workloads.show", "ok", "one workload's admission decision and history"),),
    ),
    SkillSpec(
        name="workloads.show",
        fn=_show.run,
        description=(
            "One workload in full: its record, what it needs, the admission decision with the "
            "answer to each of the three questions (may it be offered, can the node afford it, "
            "does a target fit), and its history of state changes, checked link by link. Answers "
            "'why was this refused' and 'what happened to this job'. Reads only."
        ),
        inputs={"id": "the workload id (wl_...), from workloads.list"},
        surfaces=_SURFACES,
        side_effects=False,
        idempotent=True,
        risk="read",
        requires=(),
    ),
)


def bind(registry: SkillRegistry) -> None:
    for spec in SPECS:
        if not registry.has(spec.name):
            registry.register_skill(spec, mutating=spec.side_effects is True)


def bind_default() -> SkillRegistry:
    from axiom.infra.skills import default_registry

    registry = default_registry()
    bind(registry)
    return registry


__all__ = ["SPECS", "bind", "bind_default", "open_store", "reset_store_factory", "set_store_factory"]
