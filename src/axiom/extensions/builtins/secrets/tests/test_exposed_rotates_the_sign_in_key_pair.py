# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""``vault exposed webauth-signing-key`` closes the leak in one step (KR-3).

The web sign-in key pair had no rotation of its own: a bare name with no
provider fell through to the guided provider, which asks a person to paste a
replacement and fails closed when nobody is there. That is the wrong answer for
a key the node can mint itself, and the wrong answer for KEEP, which is never at
a keyboard. The pair now rotates natively in the vault.
"""

from __future__ import annotations

import json
import logging

import pytest

from axiom.extensions.builtins.secrets import skills as secrets_skills
from axiom.extensions.builtins.secrets.foreign.store import ForeignCredentialStore
from axiom.infra.skills import SkillContext
from axiom.webauth import rotation
from axiom.webauth.keys import SigningKey

from .test_foreign_store import InMemoryValueStore


@pytest.fixture(autouse=True)
def _jsonl_ledger(monkeypatch):
    from axiom.policy import action_ledger

    monkeypatch.setenv("AXIOM_ACTION_LEDGER_BACKEND", "jsonl")
    monkeypatch.delenv("AXIOM_AUDIT_HMAC_KEY", raising=False)
    action_ledger._reset_backend_cache()
    yield
    action_ledger._reset_backend_cache()


@pytest.fixture
def values():
    return InMemoryValueStore()


@pytest.fixture
def store(tmp_path, values):
    s = ForeignCredentialStore(tmp_path, value_store=values)
    s.set(rotation.ACTIVE_NAME, SigningKey.generate().to_pem().encode())
    return s


def _exposed(tmp_path, store, **extra):
    ctx = SkillContext(
        registry=secrets_skills.bind_default(),
        state_dir=tmp_path,
        logger=logging.getLogger("test.exposed.webauth"),
        user_prompt=None,  # nobody at a keyboard: KEEP's position
    )
    params = {"ref": rotation.ACTIVE_NAME, "where": "transcript", "_store": store, **extra}
    return ctx.registry.invoke("secrets.exposed", params, ctx)


def test_kr_3_exposed_rotates_the_pair_with_nobody_at_a_keyboard(tmp_path, store, values):
    old = values.values[rotation.ACTIVE_NAME].decode()
    result = _exposed(tmp_path, store, overlap=7200)
    assert result.ok, result.errors

    new = values.values[rotation.ACTIVE_NAME].decode()
    assert new != old
    retired = rotation.decode_retired(values.values[rotation.RETIRED_NAME].decode())
    assert [r.kid for r in retired] == [SigningKey.from_pem(old).kid]

    rot = result.value["rotation"]
    assert rot["provider"] == rotation.PROVIDER_KIND
    assert rot["new_kid"] == SigningKey.from_pem(new).kid
    assert rot["retire_after"] == pytest.approx(retired[0].retire_after)
    assert rot["overlap_seconds"] == 7200


def test_kr_3_after_a_leak_the_old_key_verifies_for_one_browser_session(tmp_path, store):
    # A leaked key could sign forged sessions while it stays retired, so an exposure
    # keeps it for one browser session (12 h), not the routine "remember me" window.
    result = _exposed(tmp_path, store)
    assert result.ok, result.errors
    overlap = result.value["rotation"]["overlap_seconds"]
    assert overlap == rotation.leak_overlap().total_seconds() == 12 * 3600
    assert overlap < rotation.longest_session_lifetime().total_seconds()


def test_kr_3_the_rotation_is_on_the_exposure_log_and_the_action_ledger(tmp_path, store):
    from axiom.policy.action_ledger import search_actions

    result = _exposed(tmp_path, store, overlap=60)
    assert result.ok, result.errors
    events = [json.loads(x) for x in (tmp_path / "secrets" / "exposures.jsonl").read_text().splitlines()]
    assert [e["event"] for e in events] == ["exposure", "rotation"]
    assert events[1]["ok"] is True and events[1]["new_version"] == result.value["rotation"]["new_kid"]

    found = search_actions(op_class="secrets.rotate", state_dir=tmp_path)
    assert found["count"] >= 1
    assert found["actions"][0]["agent"] == "keep"
    assert found["actions"][0]["outcome"] == "proceeded"


def test_kr_3_no_key_material_anywhere_in_what_comes_back(tmp_path, store, values):
    from axiom.policy.action_ledger import search_actions

    result = _exposed(tmp_path, store, overlap=60)
    blob = json.dumps(
        {"value": result.value, "actions": result.actions_taken, "errors": result.errors},
        default=str,
    )
    blob += json.dumps(search_actions(op_class="secrets.rotate", state_dir=tmp_path), default=str)
    blob += (tmp_path / "secrets" / "exposures.jsonl").read_text()
    assert "PRIVATE KEY" not in blob
    for raw in values.values.values():
        assert raw.decode() not in blob


def test_kr_3_a_paused_keep_rotates_nothing(tmp_path, store, values):
    from axiom.policy.agent_action_guard import pause_action

    before = dict(values.values)
    pause_action(state_dir=tmp_path, agent="keep", scope="secrets.rotate", by="tester", reason="unit test")
    result = _exposed(tmp_path, store, overlap=60)
    assert not result.ok
    assert values.values == before
