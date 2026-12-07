# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The function list gains ``capacity`` and ``intake``, and both are off unless declared.

ADR-297 D6 amends ADR-164's closed list: a node may say it lends capacity for
hosted work, and that it runs intake and admission for a pool. Neither comes
with a general install. A node that acquires or controls equipment never lends
capacity. Nothing is installed for either function yet, and turning one on
says so instead of pretending.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from axiom.infra import node_functions as nf

SEVEN = ("acquire", "transmit", "control", "ingest", "data_platform", "front_end", "assistant")

COMMANDS = {
    "daq": {"functions": ["acquire", "transmit"], "description": "collector"},
    "chat": {"functions": ["assistant"], "description": "chat"},
    "data": {"functions": ["data_platform"], "description": "platform"},
    "bench": {"functions": [], "description": "a command no function owns"},
    "status": {"functions": [], "description": "status"},
}

#: A later version: one command each function owns. Not shipped by this change.
PROVIDED = {
    **COMMANDS,
    "lend": {"functions": ["capacity"], "description": "hosted work on this node"},
    "pool": {"functions": ["intake"], "description": "intake for a pool"},
}


@pytest.fixture
def cfg_path(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "node.toml"
    monkeypatch.setenv(nf.CONFIG_ENV, str(path))
    return path


def _rows(cfg, commands=COMMANDS):
    return {r.name: r for r in nf.feature_rows(cfg, commands)}


# ---------------------------------------------------------------- 1. the list


def test_nf1_the_list_is_the_seven_then_capacity_and_intake():
    assert nf.FUNCTIONS == SEVEN + ("capacity", "intake")


def test_nf1_each_new_function_has_one_plain_line():
    assert set(nf.OPT_IN_FUNCTIONS) == {"capacity", "intake"}
    for name, line in nf.OPT_IN_FUNCTIONS.items():
        assert line and "\n" not in line and len(line) < 120, name


# ------------------------------------------------- 2. off unless declared


def test_nf2_an_undeclared_install_has_neither_function(cfg_path):
    cfg = nf.load()
    assert not cfg.confined
    assert nf.functions_in_force(cfg) == frozenset(SEVEN)
    rows = _rows(cfg)
    for name in ("capacity", "intake"):
        assert not rows[name].enabled and rows[name].source == "", name
    # The seven are exactly as before: on, because a general install shows everything.
    assert all(rows[f].enabled and rows[f].source == "always" for f in SEVEN)


def test_nf2_a_role_that_does_not_list_them_has_neither(cfg_path):
    cfg = nf.apply(role="collector", functions=["acquire", "transmit"])
    rows = _rows(cfg)
    assert not rows["capacity"].enabled and not rows["intake"].enabled
    assert nf.functions_in_force(cfg) == frozenset({"acquire", "transmit"})


def test_nf2_a_role_that_lists_them_has_them(cfg_path):
    cfg = nf.apply(role="lender", functions=["capacity", "intake"])
    rows = _rows(cfg)
    assert rows["capacity"].enabled and rows["capacity"].source == "role"
    assert rows["intake"].enabled and rows["intake"].source == "role"
    assert nf.load().functions == ("capacity", "intake")


def test_nf2_a_command_only_an_opt_in_function_owns_is_hidden_on_an_undeclared_install(cfg_path):
    cfg = nf.load()
    assert all(nf.allowed(cfg, n, i) for n, i in COMMANDS.items())  # unchanged
    assert not nf.allowed(cfg, "lend", PROVIDED["lend"])
    assert not nf.allowed(cfg, "pool", PROVIDED["pool"])


def test_nf2_the_default_is_one_set_not_a_name_checked_in_several_places():
    """Every opt-in function is in the list, and nothing else decides the default."""
    assert set(nf.OPT_IN_FUNCTIONS) <= set(nf.FUNCTIONS)
    assert nf.functions_in_force(nf.NodeConfig()) == frozenset(nf.FUNCTIONS) - set(nf.OPT_IN_FUNCTIONS)


# ------------------------------------------------- 3. the equipment rule


@pytest.mark.parametrize("equipment", ["acquire", "control"])
def test_nf3_a_role_with_equipment_and_capacity_is_refused(cfg_path, equipment):
    functions = ["acquire", "transmit", "capacity"] if equipment == "acquire" else ["control", "capacity"]
    with pytest.raises(nf.FunctionsRefused) as exc:
        nf.apply(role="both", functions=functions)
    message = str(exc.value)
    assert equipment in message and "capacity" in message
    assert "Fix:" in message
    assert not cfg_path.exists()  # a refusal writes nothing


def test_nf3_intake_beside_acquire_is_allowed(cfg_path):
    cfg = nf.apply(role="collector", functions=["acquire", "transmit", "intake"])
    assert cfg.functions == ("acquire", "transmit", "intake")
    assert nf.function_refusals(["acquire", "control", "intake"]) == ()


def test_nf3_capacity_without_equipment_is_allowed(cfg_path):
    assert nf.function_refusals(["capacity"]) == ()
    assert nf.function_refusals(["front_end", "assistant", "data_platform", "ingest", "capacity", "intake"]) == ()


@pytest.mark.parametrize("equipment", ["acquire", "control"])
def test_nf3_turning_capacity_on_beside_equipment_is_refused(cfg_path, equipment):
    functions = ["acquire", "transmit"] if equipment == "acquire" else ["acquire", "transmit", "control"]
    nf.apply(role="collector", functions=functions)
    with pytest.raises(nf.FunctionsRefused) as exc:
        nf.enable("capacity", known=PROVIDED)
    assert equipment in str(exc.value) and "Fix:" in str(exc.value)
    assert nf.load().features == ()


def test_nf3_turning_an_equipment_function_on_beside_capacity_is_refused(cfg_path):
    nf.apply(role="lender", functions=["capacity"])
    with pytest.raises(nf.FunctionsRefused):
        nf.enable("acquire", known=PROVIDED)
    assert nf.load().features == ()


def test_nf3_an_install_with_no_role_has_the_equipment_functions_so_capacity_is_refused(cfg_path):
    """A general install shows acquire and control, so it is not a node that may lend."""
    with pytest.raises(nf.FunctionsRefused) as exc:
        nf.enable("capacity", known=PROVIDED)
    assert "role" in str(exc.value)
    cfg = nf.enable("intake", known=PROVIDED)  # intake is not refused beside equipment
    assert "intake" in nf.functions_in_force(cfg)


def test_nf3_a_hand_written_file_that_breaks_the_rule_reads_without_capacity_and_says_so(cfg_path):
    cfg_path.write_text(
        '[node]\nrole = "both"\nfunctions = ["acquire", "transmit", "capacity"]\nfeatures = []\n',
        encoding="utf-8",
    )
    cfg = nf.load()
    assert cfg.confined and cfg.functions == ("acquire", "transmit")  # nobody is locked out
    assert "capacity" not in nf.functions_in_force(cfg)
    assert "acquire" in cfg.problem and "capacity" in cfg.problem and "Fix:" in cfg.problem


def test_nf3_a_hand_written_capacity_feature_on_a_general_install_reads_as_off(cfg_path):
    cfg_path.write_text('[node]\nfunctions = []\nfeatures = ["capacity"]\n', encoding="utf-8")
    cfg = nf.load()
    assert "capacity" not in cfg.features and "capacity" not in nf.functions_in_force(cfg)
    assert cfg.problem


def test_nf3_the_rule_refusal_carries_a_code_a_reason_and_a_fix():
    (refusal,) = nf.function_refusals(["acquire", "control", "capacity"])
    assert refusal.code == "capacity_on_an_equipment_node"
    assert "acquire" in refusal.why and "control" in refusal.why
    assert refusal.fix


# ------------------------------------ 4. nothing behind them yet, and it says so


@pytest.mark.parametrize("name", ["capacity", "intake"])
def test_nf4_turning_one_on_is_refused_while_nothing_provides_it(cfg_path, name):
    nf.apply(role="host", functions=["data_platform", "front_end"])
    with pytest.raises(nf.NothingProvides) as exc:
        nf.enable(name, known=COMMANDS)
    assert name in str(exc.value) and "nothing" in str(exc.value).lower()
    assert nf.load().features == ()


@pytest.mark.parametrize("name", ["capacity", "intake"])
def test_nf4_it_turns_on_once_something_on_the_node_provides_it(cfg_path, name):
    nf.apply(role="host", functions=["data_platform", "front_end"])
    cfg = nf.enable(name, known=PROVIDED)
    assert name in cfg.features and name in nf.functions_in_force(cfg)
    assert _rows(cfg, PROVIDED)[name].source == "feature"


def test_nf4_a_role_given_through_the_switchboard_is_refused_the_same_way(cfg_path):
    with pytest.raises(nf.NothingProvides):
        nf.apply(role="lender", functions=["capacity"], known=COMMANDS)
    assert not cfg_path.exists()
    cfg = nf.apply(role="lender", functions=["capacity"], known=PROVIDED)
    assert cfg.functions == ("capacity",)


def test_nf4_the_seven_turn_on_as_before_with_no_command_behind_them(cfg_path):
    """Negative control: the provider check is for opt-in functions only."""
    nf.apply(role="host", functions=["data_platform"])
    cfg = nf.enable("control", known={})
    assert "control" in cfg.features


def test_nf4_unprovided_names_what_is_declared_with_nothing_behind_it(cfg_path):
    cfg = nf.apply(role="lender", functions=["capacity", "intake"])
    assert nf.unprovided(cfg, COMMANDS) == ("capacity", "intake")
    assert nf.unprovided(cfg, PROVIDED) == ()
    assert nf.unprovided(nf.NodeConfig(), COMMANDS) == ()


# ------------------------------------------- 5. the database and agents


def test_nf5_intake_keeps_a_store_so_it_needs_the_database_and_capacity_alone_does_not(cfg_path):
    assert not nf.needs_database(nf.NodeConfig(role="lender", functions=("capacity",)))
    assert nf.needs_database(nf.NodeConfig(role="pool", functions=("intake",)))
    assert nf.needs_database(nf.NodeConfig(role="both", functions=("capacity", "intake")))


def test_nf5_the_existing_answers_do_not_move(cfg_path):
    assert nf.needs_database(nf.NodeConfig())
    assert not nf.needs_database(nf.NodeConfig(role="collector", functions=("acquire", "transmit")))
    assert not nf.needs_database(nf.NodeConfig(role="c", functions=("acquire", "transmit", "control")))
    for fn in ("ingest", "data_platform", "front_end", "assistant"):
        assert nf.needs_database(nf.NodeConfig(role="r", functions=(fn,)))
    assert nf.DATABASE_FUNCTIONS - {"intake"} == {"ingest", "data_platform", "front_end", "assistant"}


def test_nf5_neither_function_starts_background_agents(cfg_path):
    for functions in (("capacity",), ("intake",), ("capacity", "intake")):
        cfg = nf.NodeConfig(role="r", functions=functions)
        assert not nf.background_services_allowed(cfg)
        assert cfg.agent_policy == "none"
    assert nf.background_services_allowed(nf.NodeConfig())


# ------------------------------------------------- 6. what enumerates the list


def test_nf6_the_manifest_schema_lists_exactly_the_platforms_functions():
    import json

    root = Path(__file__).resolve().parents[2]
    schema = (root / "packages/axiom-tests/src/axiom_tests/schemas/aeos-manifest-0.1.json").read_text()

    def enums(node):
        if isinstance(node, dict):
            if "functions" in node and isinstance(node["functions"], dict):
                items = node["functions"].get("items") or {}
                if "enum" in items:
                    yield tuple(items["enum"])
            for value in node.values():
                yield from enums(value)
        elif isinstance(node, list):
            for value in node:
                yield from enums(value)

    found = list(enums(json.loads(schema)))
    assert found and all(e == nf.FUNCTIONS for e in found)
