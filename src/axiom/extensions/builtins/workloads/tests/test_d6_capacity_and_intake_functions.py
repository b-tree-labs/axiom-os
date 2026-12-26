# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""ADR-297 D6: two node functions, off unless declared; an equipment node never lends capacity."""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.workloads import (
    CAPACITY,
    EQUIPMENT_FUNCTIONS,
    INTAKE,
    WORKLOAD_FUNCTIONS,
    CapacityRefused,
    check_node_functions,
    lends_capacity,
    runs_intake,
)
from axiom.infra import node_functions as nf


def test_d6_the_two_functions_have_the_names_the_owner_chose():
    assert (CAPACITY, INTAKE) == ("capacity", "intake")
    assert WORKLOAD_FUNCTIONS == ("capacity", "intake")


def test_d6_the_equipment_functions_are_the_platforms_own_names():
    """If ADR-164's list renames either, this fails here and not on a node."""
    assert EQUIPMENT_FUNCTIONS == frozenset({"acquire", "control"})
    assert EQUIPMENT_FUNCTIONS <= set(nf.FUNCTIONS)


def test_d6_both_are_off_unless_declared():
    assert not lends_capacity(()) and not runs_intake(())
    assert not lends_capacity(("front_end", "assistant"))
    assert lends_capacity(("front_end", "capacity")) and not runs_intake(("front_end", "capacity"))
    assert runs_intake(("intake",)) and not lends_capacity(("intake",))
    # An undeclared (general) install is not a capacity node.
    assert not lends_capacity(nf.NodeConfig().active_functions)


@pytest.mark.parametrize(
    "functions",
    [
        ("capacity",),
        ("intake",),
        ("capacity", "intake"),
        ("front_end", "assistant", "data_platform", "ingest", "capacity"),
        ("acquire", "transmit"),
        ("acquire", "control", "intake"),
    ],
)
def test_d6_these_declarations_are_allowed(functions):
    assert check_node_functions(functions) == ()


@pytest.mark.parametrize(
    ("functions", "named"),
    [
        (("acquire", "capacity"), ("acquire",)),
        (("control", "capacity"), ("control",)),
        (("acquire", "transmit", "control", "capacity", "intake"), ("acquire", "control")),
    ],
)
def test_d6_a_node_that_acquires_or_controls_equipment_may_not_lend_capacity(functions, named):
    refusals = check_node_functions(functions)
    assert [r.code for r in refusals] == ["capacity_on_an_equipment_node"]
    assert all(n in refusals[0].why for n in named)
    assert refusals[0].fix
    with pytest.raises(CapacityRefused) as exc:
        check_node_functions(functions, raise_on_refusal=True)
    assert exc.value.refusals == refusals


def test_d6_the_platforms_closed_list_holds_both_names():
    """The owner added them to ADR-164's list (2026-12-01); before that A0 held the names alone."""
    assert CAPACITY in nf.FUNCTIONS and INTAKE in nf.FUNCTIONS
    assert len(nf.FUNCTIONS) == 9
    assert nf.FUNCTIONS[:7] == (
        "acquire", "transmit", "control", "ingest", "data_platform", "front_end", "assistant",
    )


def test_d6_the_names_and_the_rule_come_from_the_platform_not_a_second_copy():
    assert WORKLOAD_FUNCTIONS == tuple(f for f in nf.FUNCTIONS if f in nf.OPT_IN_FUNCTIONS)
    assert EQUIPMENT_FUNCTIONS is nf.EQUIPMENT_FUNCTIONS
    for functions in (("acquire", "capacity"), ("control", "capacity", "intake"), ("acquire", "intake"), ()):
        ours = [(r.code, r.why, r.fix) for r in check_node_functions(functions)]
        theirs = [(r.code, r.why, r.fix) for r in nf.function_refusals(functions)]
        assert ours == theirs


def test_d6_a_general_install_has_neither_function_in_force():
    assert not lends_capacity(nf.functions_in_force(nf.NodeConfig()))
    assert not runs_intake(nf.functions_in_force(nf.NodeConfig()))
