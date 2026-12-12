# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Two read-only skills so a person can look: ``workloads.list`` and ``workloads.show``
(ADR-056: a verb is a thin wrapper over a skill function)."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

import axiom.extensions.builtins.workloads as workloads
from axiom.extensions.builtins.workloads import BackendState, FakeBackend, Host, skills
from axiom.extensions.builtins.workloads.commands import cli
from axiom.extensions.builtins.workloads.skills import list as list_skill
from axiom.extensions.builtins.workloads.skills import show as show_skill
from axiom.infra.skills import SkillRegistry, SkillResult

from .a1_support import HERE, Bench, deny, envelope, permit, within_cap

ROOT = Path(workloads.__file__).parent


@pytest.fixture
def bench():
    b = Bench()
    host = Host(b.store, FakeBackend([BackendState.RUNNING]), b.runs, here=HERE)
    b.first = host.offer(envelope("k1"), guard=permit, afford=within_cap, now=b.now).workload
    host.offer(envelope("k2"), guard=permit, afford=within_cap, now=b.now)
    b.queued = host.offer(envelope("k3"), guard=permit, afford=within_cap, now=b.now).workload
    b.refused = host.offer(envelope("k4"), guard=deny, afford=within_cap, now=b.now).workload
    skills.set_store_factory(lambda: b.store)
    yield b
    skills.reset_store_factory()


def test_only_two_skills_are_declared_and_both_only_read():
    assert [s.name for s in skills.SPECS] == ["workloads.list", "workloads.show"]
    for spec in skills.SPECS:
        assert spec.risk == "read" and spec.side_effects is False and spec.idempotent is True
        assert set(spec.surfaces) == {"cli", "mcp", "agent_tool"}
    registry = SkillRegistry()
    skills.bind(registry)
    assert registry.has("workloads.list") and registry.has("workloads.show")


def test_list_returns_every_workload_as_data_and_as_text(bench):
    result = list_skill.run({}, None)
    assert isinstance(result, SkillResult) and result.ok
    rows = result.value["workloads"]
    assert len(rows) == 4 and result.value["count"] == 4
    assert {r["status"] for r in rows} == {"working", "queued", "rejected"}
    row = next(r for r in rows if r["id"] == bench.queued.id)
    assert row["kind"] == "build.job" and row["target"] == "node-a" and row["offerer"] == "example-org/app"
    assert bench.queued.id in result.value["text"] and "queued" in result.value["text"]


def test_list_filters_by_state_and_target_and_refuses_a_state_that_is_not_one(bench):
    assert [r["id"] for r in list_skill.run({"state": "rejected"}, None).value["workloads"]] == [bench.refused.id]
    assert list_skill.run({"target": "elsewhere"}, None).value["workloads"] == []
    assert len(list_skill.run({"limit": 2}, None).value["workloads"]) == 2
    bad = list_skill.run({"state": "paused"}, None)
    assert not bad.ok and "submitted" in bad.errors[0]


def test_show_returns_the_record_its_admission_and_its_verified_receipt_chain(bench):
    result = show_skill.run({"id": bench.first.id}, None)
    assert result.ok
    v = result.value
    assert v["workload"]["id"] == bench.first.id and v["workload"]["run_id"] == bench.first.run_id
    assert v["admission"]["chosen"] == "admit" and len(v["admission"]["evidence"]) == 3
    assert [r["state"] for r in v["receipts"]] == ["submitted", "working"] and v["chain_verified"] is True
    assert v["needs"]["resources"]["cpu_cores"] == 2 and bench.first.id in v["text"]
    json.dumps(v)  # the whole value is plain data


def test_show_refuses_a_missing_or_unknown_id_with_the_fix(bench):
    for params in ({}, {"id": "wl_none"}):
        result = show_skill.run(params, None)
        assert not result.ok and result.unmet and result.unmet[0]["fix"]


def test_the_skills_never_print(bench, capsys):
    list_skill.run({}, None)
    show_skill.run({"id": bench.first.id}, None)
    out = capsys.readouterr()
    assert out.out == "" and out.err == ""


def test_the_cli_noun_has_two_verbs_and_each_only_wraps_its_skill(bench, capsys):
    assert cli.VERBS == ("list", "show")
    assert cli.main(["list", "--state", "working"]) == 0
    assert bench.first.id in capsys.readouterr().out
    assert cli.main(["--json", "show", bench.first.id]) == 0
    assert json.loads(capsys.readouterr().out)["workload"]["id"] == bench.first.id
    assert cli.main(["show", "wl_none"]) == 1
    with pytest.raises(SystemExit):
        cli.main(["cancel", bench.first.id])  # no verb offers, admits or cancels yet


def test_the_manifest_declares_the_noun_and_the_two_skills_and_nothing_that_writes():
    manifest = tomllib.loads((ROOT / "axiom-extension.toml").read_text())
    provided = manifest["extension"]["provides"]
    assert [(p["noun"]) for p in provided if p["kind"] == "cmd"] == ["workloads"]
    declared = {p["name"]: p for p in provided if p["kind"] == "skill"}
    assert set(declared) == {"workloads.list", "workloads.show"}
    assert all(p["risk"] == "read" and p["side_effects"] is False for p in declared.values())
    for name in ("list", "show"):
        assert (ROOT / "skills" / name / "SKILL.md").exists()
