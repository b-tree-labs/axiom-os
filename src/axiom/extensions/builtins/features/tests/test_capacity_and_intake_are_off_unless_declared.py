# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""What ``features`` shows and does for the two opt-in node functions (ADR-164 amended, ADR-297 D6).

``capacity`` and ``intake`` are in the list, off on every node that has not
declared them, refused beside equipment functions, and refused while nothing on
the node provides them. A node whose file already declares one is told that
nothing runs for it yet.
"""

from __future__ import annotations

import json

import pytest

from axiom.extensions.builtins.features import cli
from axiom.extensions.builtins.features.skills import _node
from axiom.infra import node_functions as nf

SEVEN = ("acquire", "transmit", "control", "ingest", "data_platform", "front_end", "assistant")
NEW = ("capacity", "intake")


def _value(capsys, *argv) -> dict:
    capsys.readouterr()
    assert cli.main(["--json", *argv]) == 0
    return json.loads(capsys.readouterr().out)


def _functions(value: dict) -> dict[str, dict]:
    return {r["name"]: r for r in value["rows"] if r["subkind"] == "node-function"}


def _text(capsys, *argv) -> str:
    capsys.readouterr()
    assert cli.main(list(argv)) == 0
    return capsys.readouterr().out


def _state_of(text: str, name: str) -> str:
    """The row for ``name`` with its wrapped continuation lines, as one line."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.split()[:1] == [name] and len(ln.split()) > 1 and ln.split()[1] in ("on", "off"))
    out = [lines[start]]
    for ln in lines[start + 1:]:
        if not ln.strip() or ln.split()[1:2] and ln.split()[1] in ("on", "off"):
            break
        out.append(ln.strip())
    return " ".join(out)


def test_nf2_an_undeclared_node_lists_both_and_shows_them_off(switchboard, capsys):
    rows = _functions(_value(capsys))
    assert list(rows) == list(SEVEN + NEW)
    for name in NEW:
        assert (rows[name]["enabled"], rows[name]["value"], rows[name]["source"]) == (False, "off", ""), name
        assert rows[name]["description"]
    for name in SEVEN:  # exactly as before
        assert (rows[name]["enabled"], rows[name]["value"], rows[name]["source"]) == (True, "on", "always"), name
        assert rows[name]["description"] == ""
    text = _text(capsys)
    for name in NEW:
        assert " off " in _state_of(text, name) + " "
        assert "off unless declared" in _state_of(text, name)


def test_nf2_a_role_node_that_does_not_list_them_shows_them_off(switchboard, capsys):
    switchboard["node"].write_text('[node]\nrole = "host"\nfunctions = ["data_platform", "assistant"]\nfeatures = []\n')
    rows = _functions(_value(capsys))
    assert not rows["capacity"]["enabled"] and not rows["intake"]["enabled"]
    assert rows["data_platform"]["source"] == "role"


def test_nf4_a_node_that_declares_them_shows_them_on_and_says_nothing_runs_yet(switchboard, capsys):
    switchboard["node"].write_text('[node]\nrole = "lender"\nfunctions = ["capacity", "intake"]\nfeatures = []\n')
    value = _value(capsys)
    rows = _functions(value)
    for name in NEW:
        assert (rows[name]["enabled"], rows[name]["source"]) == (True, "role"), name
        assert rows[name]["details"]["provided"] is False
    text = _text(capsys)
    for name in NEW:
        line = _state_of(text, name)
        assert "on (role)" in line and "nothing on this version runs for it yet" in line


@pytest.mark.parametrize("name", NEW)
def test_nf4_enable_is_refused_while_nothing_provides_the_function(switchboard, capsys, name):
    switchboard["node"].write_text('[node]\nrole = "host"\nfunctions = ["data_platform"]\nfeatures = []\n')
    assert cli.main(["enable", name]) != 0
    err = capsys.readouterr().err
    assert name in err and "nothing on this version provides it yet" in err
    assert nf.load().features == ()
    assert cli.main(["set", name, "on"]) != 0
    assert nf.load().features == ()


def test_nf3_enable_capacity_beside_equipment_names_the_reason_and_the_fix(switchboard, capsys, monkeypatch):
    switchboard["node"].write_text('[node]\nrole = "collector"\nfunctions = ["acquire", "transmit"]\nfeatures = []\n')
    commands = _node._commands

    def with_a_provider(*, include_off: bool = False) -> dict:
        return {**commands(include_off=include_off),
                "lend": {"description": "hosted work", "extension": "lender", "functions": ["capacity"]}}

    monkeypatch.setattr(_node, "_commands", with_a_provider)
    assert cli.main(["enable", "capacity"]) != 0
    err = capsys.readouterr().err
    assert "acquire" in err and "never lends capacity" in err and "Fix:" in err
    assert nf.load().features == ()


def test_nf3_a_role_with_equipment_and_capacity_is_refused(switchboard, capsys, monkeypatch):
    monkeypatch.setattr(
        nf, "roles",
        lambda: {"both": nf.RoleDef(name="both", functions=("acquire", "transmit", "capacity"))},
    )
    assert cli.main(["role", "both"]) != 0
    err = capsys.readouterr().err
    assert "acquire" in err and "capacity" in err and "Fix:" in err
    assert not switchboard["node"].exists() or nf.load().role == ""


def test_nf4_a_role_that_declares_capacity_is_refused_while_nothing_provides_it(switchboard, capsys, monkeypatch):
    monkeypatch.setattr(nf, "roles", lambda: {"lender": nf.RoleDef(name="lender", functions=("capacity",))})
    assert cli.main(["role", "lender"]) != 0
    assert "nothing on this version provides it yet" in capsys.readouterr().err
    assert nf.load().role == ""
