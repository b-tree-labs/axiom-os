# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""A memory-store connection that names no account imports under the person's account.

``connector sync`` built its providers with the placeholder account ``local``, so every
memory it imported was stamped with an account no consumer holds, and recall refused all
of them (the same defect ``memory absorb`` had, fixed by ``import_account``). The rule is
now one rule for both doors.
"""

from __future__ import annotations

import pytest

from axiom.extensions.builtins.connector.memory_store import MemoryStoreConnection, build_provider

PRINCIPAL = "someone@example.org"


def _scan_accounts(provider):
    return {c.origin.account for c in provider.scan().candidates}


@pytest.fixture
def home(tmp_path):
    memdir = tmp_path / ".claude" / "projects" / "-p" / "memory"
    memdir.mkdir(parents=True)
    (memdir / "note.md").write_text(
        "---\nname: Note\ndescription: d\ntype: user\n---\n\nPrefers tests first.\n"
    )
    return str(tmp_path)


@pytest.mark.parametrize("account", ["local", ""])
def test_no_account_named_means_the_persons_account(home, account):
    provider = build_provider(
        MemoryStoreConnection("claude-code", account=account, home=home), principal=PRINCIPAL
    )
    assert provider.account == PRINCIPAL
    assert _scan_accounts(provider) == {PRINCIPAL}


def test_a_named_account_is_kept(home):
    provider = build_provider(
        MemoryStoreConnection("claude-code", account="work-account", home=home), principal=PRINCIPAL
    )
    assert _scan_accounts(provider) == {"work-account"}


def test_the_sync_skill_builds_providers_for_its_principal(home, monkeypatch):
    from axiom.extensions.builtins.connector.skills import sync

    seen = []

    class Runner:
        def run_all(self, specs, dry_run=False):
            seen.extend(specs)
            return []

    monkeypatch.setattr(
        sync, "_connections", lambda params: [MemoryStoreConnection("claude-code", home=home)]
    )
    sync.run({"action": "run", "principal": PRINCIPAL, "runner": Runner(), "interval": 1}, None)
    assert [s.provider.account for s in seen] == [PRINCIPAL]
