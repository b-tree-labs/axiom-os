# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The repair re-homes imports that were stamped with the placeholder account ``local``.

Re-importing a person's files under their own account folded every new copy into the
old ``local`` copy (duplicate handling merges across sources by design, ADR-087 D3),
which left the person's memory under ``local``, where recall refuses it.
"""

from __future__ import annotations

import pytest

from .test_absorb_skills import PRINCIPAL, _make_composition  # noqa: F401


@pytest.fixture
def composition(tmp_path):
    return _make_composition(tmp_path / "node")


@pytest.fixture
def claude_home(tmp_path):
    home = tmp_path / "home"
    memdir = home / ".claude" / "projects" / "-Users-alice-proj" / "memory"
    memdir.mkdir(parents=True)
    (memdir / "feedback_tdd.md").write_text(
        "---\nname: TDD\ndescription: Tests first\ntype: feedback\n---\n\nAlways write the tests first.\n"
    )
    (memdir / "user_role.md").write_text(
        "---\nname: Role\ndescription: Role\ntype: user\n---\n\nRuns the platform program.\n"
    )
    return home


def _live(composition):
    out = []
    for art in composition.artifact_registry.list(kind="fragment"):
        if art.deleted:
            continue
        origin = ((art.data or {}).get("provenance") or {}).get("origin") or {}
        out.append((origin.get("account"), origin.get("source_ref")))
    return sorted(out)


def _absorb_as(composition, home, account, monkeypatch=None):
    import importlib

    mod = importlib.import_module("axiom.extensions.builtins.memory.skills.absorb")

    if monkeypatch is not None:  # the old behaviour: the placeholder was recorded as given
        monkeypatch.setattr(mod, "import_account", lambda a, p: a or "local")
    result = mod.absorb({"composition": composition, "harness": "claude-code", "principal": PRINCIPAL,
                         "home": str(home), "account": account}, None)  # fmt: skip
    if monkeypatch is not None:
        monkeypatch.undo()
    assert result.ok, result.errors
    return result.value


def _legacy_merged_state(composition, claude_home, monkeypatch):
    """The state a live install is in: the person's copies folded into the local ones."""
    _absorb_as(composition, claude_home, "local", monkeypatch)
    second = _absorb_as(composition, claude_home, "")
    assert second["collapsed_exact"] == 2
    assert {a for a, _ in _live(composition)} == {"local"}


def test_the_repair_re_homes_merged_imports_to_the_owner(composition, claude_home, monkeypatch):
    from axiom.extensions.builtins.memory.skills.repair_import_account import repair_import_account

    _legacy_merged_state(composition, claude_home, monkeypatch)
    dry = repair_import_account(
        {"composition": composition, "principal": PRINCIPAL, "dry_run": True}, None
    )
    assert dry.ok and dry.value["would_unmerge"] == 2 and dry.value["would_retire"] == 2
    assert {a for a, _ in _live(composition)} == {"local"}

    done = repair_import_account({"composition": composition, "principal": PRINCIPAL}, None)
    assert done.ok and done.value["unmerged"] == 2 and done.value["retired"] == 2
    assert {a for a, _ in _live(composition)} == {PRINCIPAL}
    assert len(_live(composition)) == 2


def test_a_local_copy_with_no_owner_copy_is_left_live_and_reported(
    composition, claude_home, monkeypatch
):
    from axiom.extensions.builtins.memory.skills.repair_import_account import repair_import_account

    _absorb_as(composition, claude_home, "local", monkeypatch)
    done = repair_import_account({"composition": composition, "principal": PRINCIPAL}, None)
    assert done.ok and done.value["retired"] == 0 and done.value["no_owner_copy"] == 2
    assert {a for a, _ in _live(composition)} == {"local"}


def test_the_repair_is_idempotent(composition, claude_home, monkeypatch):
    from axiom.extensions.builtins.memory.skills.repair_import_account import repair_import_account

    _legacy_merged_state(composition, claude_home, monkeypatch)
    repair_import_account({"composition": composition, "principal": PRINCIPAL}, None)
    again = repair_import_account({"composition": composition, "principal": PRINCIPAL}, None)
    assert again.value["unmerged"] == 0 and again.value["retired"] == 0
