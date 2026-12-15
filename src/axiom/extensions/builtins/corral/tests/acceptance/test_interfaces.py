# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Interfaces (spec-model-corral section 11, rows CR-I1 to CR-I3)."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from axiom.extensions.builtins.corral import cli, lifecycle, skills, sources
from axiom.extensions.builtins.mcp.skill_tools import is_mcp_exposed, mcp_tool_name
from axiom.infra.skill_dispatch import CLI_SURFACE, invoke_capability
from axiom.infra.skills import SkillContext, SkillRegistry

from ._world import NOW, build, draft, registry_with

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def catalog(monkeypatch, tmp_path):
    reg = registry_with()
    rev = build(draft("code", name="solver", revision="2.4.1"), reg)
    entry = sources.Entry(rev, (lifecycle.registered(rev.ref, by="@agent:site", now=NOW),))
    cat = sources.Catalog([sources.MemorySource("test", [entry])], reg)
    skills.set_catalog(lambda: cat)
    monkeypatch.setattr("axiom.infra.paths.get_user_state_dir", lambda: tmp_path)
    monkeypatch.setattr(skills, "_local_only_declared", lambda: False)
    yield cat
    skills.set_catalog(None)


def _skill(capability, params, state):
    reg = SkillRegistry()
    skills.bind(reg)
    ctx = SkillContext(registry=reg, state_dir=state, logger=logging.getLogger("t"))
    return invoke_capability(reg, capability, params, ctx, surface=CLI_SURFACE)


@pytest.mark.parametrize("argv,capability,params", [
    (["list", "--type", "code"], "corral.list", {"record_type": "code"}),
    (["show", "corral:solver@2.4.1"], "corral.show", {"ref": "corral:solver@2.4.1"}),
    (["kinds"], "corral.kinds", {}),
])
def test_cr_i1_every_verb_calls_one_skill_and_json_is_its_value(catalog, tmp_path, capsys, argv, capability, params):
    """CR-I1"""
    got_capability, got_params = cli.params_for(cli.build_parser().parse_args(argv))
    assert got_capability == capability
    assert cli.main(["--json", *argv]) == 0
    printed = json.loads(capsys.readouterr().out)
    expected = _skill(capability, got_params, tmp_path).value
    assert printed == json.loads(json.dumps(expected, default=str))


def test_cr_i1_the_lookup_verb_calls_corral_lookup(catalog):
    """CR-I1"""
    capability, params = cli.params_for(cli.build_parser().parse_args(
        ["lookup", "--kind", "axiom:record", "--capability", "tools", "--label", "public"]))
    assert capability == "corral.lookup"
    assert params["capabilities"] == ["tools"] and params["labels"] == ["public"]


def test_cr_i1_the_cli_holds_no_logic():
    """CR-I1: the CLI module imports no Corral logic, only the skills."""
    text = (ROOT / "cli.py").read_text()
    for module in ("lookup", "records", "lifecycle", "sources", "kinds"):
        assert f"from .{module}" not in text and f"from . import {module}" not in text


def test_cr_i2_no_person_act_is_an_mcp_tool():
    """CR-I2: promotion, withdrawal, bundle import and export and node approval are never agent tools."""
    reg = SkillRegistry()
    skills.bind(reg)
    exposed = {mcp_tool_name(n) for n, s in reg.specs().items() if is_mcp_exposed(s)}
    assert exposed == {"axiom_corral__list", "axiom_corral__show", "axiom_corral__kinds", "axiom_corral__lookup"}
    for name in reg.specs():
        assert not any(word in name for word in ("transition", "promote", "withdraw", "bundle", "approve", "register"))


def test_no_skill_name_collides_with_a_consumer_skill():
    """The ``corral.spec_check`` name belongs to a consumer until its rename lands; this build never registers it."""
    reg = SkillRegistry()
    skills.bind(reg)
    assert "corral.spec_check" not in reg.specs()


def test_show_refuses_a_bad_ref_and_an_unknown_one(catalog, tmp_path):
    assert not _skill("corral.show", {"ref": "solver"}, tmp_path).ok
    out = _skill("corral.show", {"ref": "corral:nobody@1"}, tmp_path)
    assert not out.ok and "no record" in out.errors[0]


def test_list_filters_by_state(catalog, tmp_path):
    assert _skill("corral.list", {"state": "candidate"}, tmp_path).value["count"] == 1
    assert _skill("corral.list", {"state": "staged"}, tmp_path).value["count"] == 0


def test_the_lookup_skill_writes_its_receipt_in_the_state_dir(catalog, tmp_path):
    out = _skill("corral.lookup", {"kind": "axiom:record"}, tmp_path)
    assert out.ok and out.value["receipt"].startswith("crl_")
    assert list((tmp_path / "corral" / "receipts").glob("*.jsonl"))


def test_the_lookup_skill_refuses_without_a_kind(catalog, tmp_path):
    assert not _skill("corral.lookup", {}, tmp_path).ok


def test_the_lookup_skill_takes_a_strict_body(catalog, tmp_path):
    from axiom.extensions.builtins.corral import kinds as kinds_mod

    catalog.kinds.register(kinds_mod.KindSpec(id="test:keyed", record_types=("trained_model",), schemas={},
                                              schema_version=1, policy="strict"))
    out = _skill("corral.lookup", {"kind": "test:keyed", "body": {"configuration": {}}}, tmp_path)
    assert out.ok and out.value["decision"] == "refuse" and out.value["reason"] == "no_profile"
    assert not _skill("corral.lookup", {"kind": "test:keyed", "body": "x"}, tmp_path).ok
