# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The two node functions hosted work adds, and the rule about equipment (ADR-297 D6).

``capacity``: the node accepts hosted work under a declared cap. ``intake``:
the node runs intake adapters and admission for a pool. Both are off unless a
node declares them.

Both names are in the platform's closed function list
(``axiom.infra.node_functions.FUNCTIONS``, ADR-164 as amended), and this module
reads them from there: the names, which functions touch equipment, and the rule
that a node which acquires or controls equipment may not lend capacity all have
one home, ``node_functions``. Nothing is installed for either function yet.
"""

from __future__ import annotations

from collections.abc import Iterable

from axiom.extensions.builtins.workloads.fit import Refusal
from axiom.infra import node_functions as nf

#: The opt-in node functions, in the order the platform lists them.
WORKLOAD_FUNCTIONS: tuple[str, ...] = tuple(f for f in nf.FUNCTIONS if f in nf.OPT_IN_FUNCTIONS)
CAPACITY, INTAKE = WORKLOAD_FUNCTIONS

#: The ADR-164 functions of a node that reads from or commands equipment.
EQUIPMENT_FUNCTIONS: frozenset[str] = nf.EQUIPMENT_FUNCTIONS


class CapacityRefused(ValueError):
    """A set of node functions that may not include ``capacity``."""

    def __init__(self, refusals: tuple[Refusal, ...]) -> None:
        self.refusals = refusals
        super().__init__("; ".join(f"{r.why} Fix: {r.fix}" for r in refusals))


def lends_capacity(functions: Iterable[str]) -> bool:
    return CAPACITY in set(functions)


def runs_intake(functions: Iterable[str]) -> bool:
    return INTAKE in set(functions)


def check_node_functions(
    functions: Iterable[str], *, raise_on_refusal: bool = False
) -> tuple[Refusal, ...]:
    """Whether a node with these functions may hold them together.

    One rule: a node that acquires or controls equipment never lends capacity.
    ``intake`` beside equipment functions is not refused by ADR-297. The rule
    itself is ``node_functions.function_refusals``, the same one the node file
    and ``features`` enforce; this gives it the workload refusal shape.
    """
    refusals = tuple(
        Refusal(code=r.code, why=r.why, fix=r.fix) for r in nf.function_refusals(functions)
    )
    if refusals and raise_on_refusal:
        raise CapacityRefused(refusals)
    return refusals


__all__ = [
    "CAPACITY",
    "EQUIPMENT_FUNCTIONS",
    "INTAKE",
    "WORKLOAD_FUNCTIONS",
    "CapacityRefused",
    "check_node_functions",
    "lends_capacity",
    "runs_intake",
]
