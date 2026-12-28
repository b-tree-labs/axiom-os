# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""``memory.migrate-legacy-ledger`` carries a pre-Postgres ledger file into the live ledger.

ADR-174 moved the memory ledger to Postgres and left the importer for existing local files
as follow-up work ("data created under SQLite is migrated, not stranded"). Until it exists,
every memory written before the move is unreadable.

Rows carry over unchanged: same fragment id, same provenance, so nothing is re-written or
re-dated. Two kinds are left behind on purpose, and counted: a hollow conversation capture
(neither side of the turn, nothing to recall) and an import stamped with the placeholder
account ``local`` (the import itself is re-run from its source under the person's account).
"""

from __future__ import annotations

import pytest

from .test_absorb_skills import PRINCIPAL, _make_composition


@pytest.fixture
def legacy(tmp_path):
    from axiom.memory.fragment import SourceOrigin

    comp = _make_composition(tmp_path / "legacy")
    turn = comp.write(content={"fact_kind": "chat_turn", "event_time": "2026-09-01T12:00:00+00:00", "user_input": "how do I prune branches?",
                               "assistant_output": "Use the keel prune verb."},
                      cognitive_type="episodic", principal_id=PRINCIPAL, agents=set(), resources=set())  # fmt: skip
    note = comp.write(content={"fact": "prefers small pull requests"}, cognitive_type="semantic",
                      principal_id=PRINCIPAL, agents=set(), resources=set())  # fmt: skip
    hollow = comp.write(content={"fact_kind": "chat_turn", "event_time": "2026-09-01T12:00:00+00:00", "user_input": "", "assistant_output": " "},
                        cognitive_type="episodic", principal_id=PRINCIPAL, agents=set(), resources=set())  # fmt: skip
    placeholder = comp.write(content={"fact": "imported note"}, cognitive_type="semantic",
                             principal_id=PRINCIPAL, agents=set(), resources=set(),
                             origin=SourceOrigin(harness="claude-code", account="local", source_ref="m/a.md",
                                                 imported_at="2026-10-01T00:00:00+00:00"))  # fmt: skip
    gone = comp.write(content={"fact": "retired long ago"}, cognitive_type="semantic",
                      principal_id=PRINCIPAL, agents=set(), resources=set())  # fmt: skip
    for art in comp.artifact_registry.find_by_name("fragment", gone.id):
        comp.artifact_registry.delete(art.id, reason="test")
    return {"path": tmp_path / "legacy" / "artifacts.db", "turn": turn, "note": note, "hollow": hollow,
            "placeholder": placeholder, "gone": gone}  # fmt: skip


@pytest.fixture
def dest(tmp_path):
    return _make_composition(tmp_path / "live")


def _run(dest, legacy, **kw):
    from axiom.extensions.builtins.memory.skills.migrate_legacy_ledger import migrate_legacy_ledger

    return migrate_legacy_ledger({"composition": dest, "source": str(legacy["path"]), **kw}, None)


def _live(comp):
    return {a.name: a.data for a in comp.artifact_registry.list(kind="fragment") if not a.deleted}


def test_dry_run_counts_and_writes_nothing(dest, legacy):
    r = _run(dest, legacy, dry_run=True)
    assert r.ok, r.errors
    v = r.value
    assert (v["would_migrate"], v["skipped_hollow"], v["skipped_placeholder_import"]) == (2, 1, 1)
    assert v["already_present"] == 0 and v["source_live"] == 4
    assert _live(dest) == {}


def test_migrates_rows_unchanged_by_id_and_provenance(dest, legacy):
    r = _run(dest, legacy)
    assert r.ok and r.value["migrated"] == 2
    live = _live(dest)
    assert set(live) == {legacy["turn"].id, legacy["note"].id}
    assert live[legacy["note"].id] == legacy["note"].to_dict()


def test_retired_hollow_and_placeholder_rows_stay_behind(dest, legacy):
    _run(dest, legacy)
    live = _live(dest)
    for key in ("hollow", "placeholder", "gone"):
        assert legacy[key].id not in live


def test_rerun_is_a_no_op(dest, legacy):
    _run(dest, legacy)
    again = _run(dest, legacy)
    assert again.value["migrated"] == 0 and again.value["already_present"] == 2


def test_a_row_present_in_any_state_is_not_brought_back(dest, legacy):
    _run(dest, legacy)
    for art in dest.artifact_registry.find_by_name("fragment", legacy["note"].id):
        dest.artifact_registry.delete(art.id, reason="forgotten by the owner")
    again = _run(dest, legacy)
    assert again.value["migrated"] == 0
    assert legacy["note"].id not in _live(dest)


def test_principal_filter(dest, legacy):
    r = _run(dest, legacy, principal="someone-else@example.org", dry_run=True)
    assert r.value["would_migrate"] == 0


def test_each_migrated_row_is_audited(dest, legacy, tmp_path):
    _run(dest, legacy)
    text = (tmp_path / "live" / "audit.jsonl").read_text()
    assert text.count("legacy_migrated") == 2


def test_missing_source_is_an_error_not_a_crash(dest, tmp_path):
    from axiom.extensions.builtins.memory.skills.migrate_legacy_ledger import migrate_legacy_ledger

    r = migrate_legacy_ledger({"composition": dest, "source": str(tmp_path / "nope.db")}, None)
    assert not r.ok and "not found" in r.errors[0]
