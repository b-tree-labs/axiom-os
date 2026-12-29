# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""A person's memories written under other spellings of their name are folded to them.

A personal ledger holds one person's memory: every row in it was written by their
own install acting for them. A minority spelling there is that person under another
name (a second address, a machine handle, a malformed value), and its memories are
stranded: present, signed, and never recalled. The fold moves the owner to the
person's name, re-signs, and keeps the old row retired for audit. Provenance is
never rewritten. Nothing is folded in a shared ledger, nothing from a non-human
principal, and a spelling large enough to be a second person is reported for a
decision instead (prd-identity-and-bindings §5.6, §5.7).
"""

from __future__ import annotations

from pathlib import Path

import pytest

OWNER = "owner@example.org"
OTHER = "owner.personal@example.net"
HANDLE = "@laptop:owner"
AGENT = "axi"


def _build(tmp_path: Path):
    from axiom.artifacts.registry import ArtifactRegistry, SQLiteBackend
    from axiom.memory.access import AccessGraphs, add_user_agent_edge
    from axiom.memory.attest import AuditLog
    from axiom.memory.composition import CompositionService
    from axiom.memory.policy import PolicyCoord
    from axiom.memory.recall import RecallIndex
    from axiom.memory.trust import TrustGraph
    from axiom.rag.sqlite_store import SQLiteRAGStore
    from axiom.vega.identity.keypair import generate_keypair

    kp = generate_keypair()
    store = SQLiteRAGStore(f"sqlite:///{tmp_path}/recall.db")
    store.connect()
    return CompositionService(
        artifact_registry=ArtifactRegistry(backend=SQLiteBackend(tmp_path / "a.db")),
        audit_log=AuditLog(tmp_path / "audit.jsonl", signing_keypair=kp),
        signing_keypair=kp,
        policy_coord=PolicyCoord(global_policy={"write": "private"}),
        access_graphs=add_user_agent_edge(AccessGraphs(), OWNER, AGENT),
        trust_graph=TrustGraph(),
        recall_index=RecallIndex(store=store, embedder=None),
    )


@pytest.fixture
def svc(tmp_path):
    return _build(tmp_path)


def _write(svc, principal, fact):
    return svc.write(
        content={"fact": fact}, cognitive_type="semantic",
        principal_id=principal, agents={AGENT}, resources=set(),
    )


def _ledger(svc, owner_count=8):
    for i in range(owner_count):
        _write(svc, OWNER, f"owner fact number {i}")
    stranded = _write(svc, OTHER, "prefers walnut shortbread")
    machine = _write(svc, HANDLE, "laptop remembers walnut tea")
    return stranded, machine


def _fold(svc, **kw):
    from axiom.memory.identity_fold import fold_identities

    return fold_identities(svc, owner=OWNER, **{"personal": True, **kw})


def _recall_ids(svc, query, user=OWNER):
    return {f.id for f in svc.recall(query, user=user, agent=AGENT).fragments}


# IF-1
def test_a_minority_spelling_in_a_personal_ledger_is_folded_and_recalled(svc):
    stranded, machine = _ledger(svc)
    assert stranded.id not in _recall_ids(svc, "walnut")

    report = _fold(svc)

    assert report.folded == {OTHER: 1, HANDLE: 1}
    assert {stranded.id, machine.id} <= _recall_ids(svc, "walnut")


# IF-2
def test_the_fold_keeps_provenance_moves_the_owner_and_keeps_the_old_row(svc):
    from axiom.memory.attest import verify_fragment_signature
    from axiom.memory.fragment import fragment_from_dict, owner_of, storage_account

    stranded, _ = _ledger(svc)
    _fold(svc)

    rows = svc.artifact_registry.find_by_name("fragment", stranded.id, include_deleted=True)
    live = [r for r in rows if not r.deleted]
    retired = [r for r in rows if r.deleted]
    assert len(live) == 1 and len(retired) == 1
    assert "identity fold" in (retired[0].deletion_reason or "")

    folded = fragment_from_dict(live[0].data)
    assert folded.provenance.principal_id == OTHER  # provenance is never rewritten
    assert owner_of(folded) == OWNER
    assert storage_account(folded) == OWNER  # so the serving gate serves it to the owner
    assert verify_fragment_signature(folded, svc.signing_keypair.public_bytes)


# IF-3
def test_a_second_run_changes_nothing(svc):
    _ledger(svc)
    _fold(svc)
    again = _fold(svc)
    assert again.folded == {}


# IF-4
def test_a_spelling_large_enough_to_be_a_second_person_is_reported_not_folded(svc):
    for i in range(3):
        _write(svc, OWNER, f"owner fact {i}")
    for i in range(3):
        _write(svc, OTHER, f"maybe a second person {i}")

    report = _fold(svc)

    assert report.folded == {}
    assert OTHER in report.needs_decision


# IF-5
def test_a_shared_ledger_folds_nothing(svc):
    _ledger(svc)
    report = _fold(svc, personal=False)
    assert report.folded == {}
    assert set(report.needs_decision) == {OTHER, HANDLE}


# IF-6
def test_a_non_human_principal_is_never_folded(svc):
    _ledger(svc)
    _write(svc, "axiom-system", "system bookkeeping")
    report = _fold(svc)
    assert "axiom-system" not in report.folded
    assert "axiom-system" not in report.needs_decision


# IF-7
def test_dry_run_changes_nothing(svc):
    stranded, _ = _ledger(svc)
    report = _fold(svc, dry_run=True)
    assert report.folded == {OTHER: 1, HANDLE: 1}
    assert stranded.id not in _recall_ids(svc, "walnut")


# IF-8
def test_a_fold_can_be_undone(svc):
    from axiom.memory.fragment import fragment_from_dict, owner_of
    from axiom.memory.identity_fold import undo_fold

    stranded, _ = _ledger(svc)
    report = _fold(svc)

    assert undo_fold(svc, report.run_id) == 2

    live = svc.artifact_registry.find_by_name("fragment", stranded.id)
    assert len(live) == 1 and owner_of(fragment_from_dict(live[0].data)) == OTHER
    assert stranded.id not in _recall_ids(svc, "walnut")


# IF-9
def test_an_explicit_merge_folds_a_spelling_the_rule_would_not(svc):
    from axiom.memory.identity_fold import fold_identities

    for i in range(3):
        _write(svc, OWNER, f"owner fact {i}")
    for i in range(3):
        _write(svc, OTHER, f"walnut decision {i}")

    report = fold_identities(svc, owner=OWNER, personal=False, only=[OTHER])

    assert report.folded == {OTHER: 3}
    assert len(_recall_ids(svc, "walnut")) == 3


# IF-10
def test_the_daily_fold_is_declared_autonomous_and_its_action_resolves():
    import tomllib

    from axiom.extensions.builtins.memory import skills as memory_skills

    manifest = Path(memory_skills.__file__).parents[1] / "axiom-extension.toml"
    schedules = tomllib.loads(manifest.read_text())["extension"].get("schedule", [])
    fold = [s for s in schedules if s.get("action") == "memory.fold_identities"]
    assert len(fold) == 1
    assert fold[0]["raci_default"] == "autonomous"
    # The scheduler's host registers only hosted schedules, and runs only skills an
    # extension binds; without both the job is a row that never fires.
    assert fold[0]["hosted"] is True

    from axiom.infra.skills import SkillRegistry

    registry = SkillRegistry()
    memory_skills.bind(registry)
    assert registry.has("memory.fold_identities")


# IF-11
def test_doctor_names_commands_that_exist():
    import inspect

    from axiom.cli import doctor
    from axiom.extensions.builtins.identity import cli as identity_cli

    source = inspect.getsource(doctor.check_axiom_memory_principal_reconciliation)
    assert "identity merge" in source and "identity drift" in source
    commands = identity_cli.command_names()
    assert {"drift", "merge"} <= set(commands)
