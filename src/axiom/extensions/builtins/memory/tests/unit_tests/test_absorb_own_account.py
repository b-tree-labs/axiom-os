# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""An import that names no account records the importing person's account.

Imports defaulted the account to the placeholder ``"local"``. Recall asks as the
person (``account = principal``), and the serving gate refuses any fragment whose
account is not the consumer's, so every memory imported from this machine's own
files was refused as ``cross_account`` and also took up the result slots. An empty
account, or the placeholder ``local``, now means the person importing. An account
the caller names is kept as given, so work and personal still never blend.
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
        "---\nname: TDD\ndescription: Tests first\ntype: feedback\n---\n\nTests first.\n"
    )
    return home


def _accounts(composition):
    out = set()
    for art in composition.artifact_registry.list(kind="fragment"):
        data = art.data if isinstance(art.data, dict) else {}
        origin = (data.get("provenance") or {}).get("origin") or {}
        out.add(origin.get("account"))
    return out


def _absorb(composition, home, **extra):
    from axiom.extensions.builtins.memory.skills.absorb import absorb

    params = {"composition": composition, "harness": "claude-code", "principal": PRINCIPAL,
              "home": str(home), **extra}  # fmt: skip
    result = absorb(params, None)
    assert result.ok, result.errors
    return result


@pytest.mark.parametrize("extra", [{}, {"account": ""}, {"account": "local"}])
def test_no_account_or_the_placeholder_records_the_importing_person(
    composition, claude_home, extra
):
    result = _absorb(composition, claude_home, **extra)
    assert result.value["account"] == PRINCIPAL
    assert _accounts(composition) == {PRINCIPAL}


def test_a_named_account_is_kept_as_given(composition, claude_home):
    result = _absorb(composition, claude_home, account="work-acct")
    assert result.value["account"] == "work-acct"
    assert _accounts(composition) == {"work-acct"}


def test_the_serving_gate_serves_an_import_to_its_owner():
    from axiom.extensions.builtins.memory.serving_endpoint import consumer_from_dict
    from axiom.extensions.builtins.memory.skills.absorb import import_account

    consumer = consumer_from_dict(
        {"principal": PRINCIPAL, "harness": "claude-code", "account": PRINCIPAL}
    )
    assert import_account("", PRINCIPAL) in consumer.accounts
    assert import_account("local", PRINCIPAL) in consumer.accounts
    assert import_account("work-acct", PRINCIPAL) not in consumer.accounts
