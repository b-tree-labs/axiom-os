# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""The web sign-in key pair rotates in the vault, and nobody is signed out.

A node's sign-in signing key leaked into an agent transcript. Closing that
leak has to be one step for KEEP, and it must not end anyone's session: the
leaked key stops signing at once, keeps *verifying* the sessions it already
signed until the longest of them could have run out, and then goes.

Acceptance rows (ids in each test name):

- KR-1  a rotation mints a key of the same type, makes it active, retires the
        old one with a retire-after time, prunes retired keys past their time,
        and reports kids and times, never a key.
- KR-2  the default retire-after window is the longest sign-in lifetime the
        webauth configuration allows, read from that configuration.
- KR-4  a serving process picks the rotation up without a restart: new tokens
        carry the new kid, old sessions still verify, and a retired key past its
        time stops verifying.
- KR-5  a deployed process whose vault is unreachable at start-up refuses to
        start; one that loses the vault later keeps the keys it has.
- KR-6  an env-file key shadows the vault and is reported, because a vault
        rotation would never reach it.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta

import pytest

from axiom.extensions.builtins.secrets.foreign.store import ForeignCredentialStore
from axiom.extensions.builtins.secrets.providers.protocol import Capabilities, Secret, SecretRef
from axiom.webauth import config as webauth_config
from axiom.webauth import keys as keys_mod
from axiom.webauth import rotation
from axiom.webauth import session as webauth_session
from axiom.webauth.jwt import create_access_token, verify_token

NOW = 1_800_000_000.0


class _Values:
    """A value store held in memory: the vault's custody backend, without a vault."""

    capabilities = Capabilities(read=True, write=True, delete=True)

    def __init__(self) -> None:
        self.values: dict[str, bytes] = {}
        self.reachable = True

    def _check(self) -> None:
        if not self.reachable:
            raise RuntimeError("vault unreachable")

    def get(self, ref: SecretRef) -> Secret:
        self._check()
        if ref.path not in self.values:
            raise KeyError(ref.path)
        return Secret(value=self.values[ref.path])

    def put(self, ref: SecretRef, value: bytes) -> None:
        self._check()
        self.values[ref.path] = value

    def delete(self, ref: SecretRef) -> None:
        self.values.pop(ref.path, None)

    def list_paths(self, prefix: str) -> list[str]:
        return sorted(p for p in self.values if p.startswith(prefix))


class _Vault(ForeignCredentialStore):
    """The real credential store over the in-memory values, with a switch to lose it."""

    def __init__(self, state_dir) -> None:
        self.values = _Values()
        super().__init__(state_dir, value_store=self.values)

    def _load_index(self):
        self.values._check()
        return super()._load_index()


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("AXI_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("ENVIRONMENT", "test")
    monkeypatch.delenv("WEBAUTH_SIGNING_KEY", raising=False)
    monkeypatch.delenv("WEBAUTH_RETIRED_KEYS", raising=False)
    monkeypatch.setenv("WEBAUTH_KEY_RECHECK_SECONDS", "0")
    keys_mod.reset_key_store_for_tests()
    yield
    keys_mod.reset_key_store_for_tests()


@pytest.fixture
def vault(tmp_path, monkeypatch) -> _Vault:
    v = _Vault(tmp_path / "state")
    monkeypatch.setattr(keys_mod, "_vault_store", lambda: v)
    return v


def _pem() -> str:
    return keys_mod.SigningKey.generate().to_pem()


def _read(v: _Vault):
    def read(name: str) -> str | None:
        if not v.exists(name):
            return None
        with v.get(name) as s:
            return s.as_str()

    return read


def _write(v: _Vault):
    return lambda name, text: v.set(name, text.encode("utf-8"))


# --------------------------------------------------------------------------- KR-1


def test_kr_1_a_rotation_retires_the_old_key_with_a_time_and_reports_no_key(vault):
    old = _pem()
    vault.set(rotation.ACTIVE_NAME, old.encode())
    expired = keys_mod.SigningKey.generate()
    vault.set(
        rotation.RETIRED_NAME,
        json.dumps([{"pem": expired.to_pem(), "kid": expired.kid, "retire_after": NOW - 1}]).encode(),
    )

    report = rotation.rotate_signing_key(_read(vault), _write(vault), now=NOW, overlap_seconds=3600)

    with vault.get(rotation.ACTIVE_NAME) as s:
        new = keys_mod.SigningKey.from_pem(s.as_str())
    old_key = keys_mod.SigningKey.from_pem(old)
    assert new.kid != old_key.kid
    assert new.public_jwk()["crv"] == old_key.public_jwk()["crv"] == "P-256"
    assert report.new_kid == new.kid and report.old_kid == old_key.kid

    with vault.get(rotation.RETIRED_NAME) as s:
        retired = rotation.decode_retired(s.as_str())
    assert [(r.kid, r.retire_after) for r in retired] == [(old_key.kid, NOW + 3600)]
    assert report.retire_after == NOW + 3600
    assert report.pruned_kids == (expired.kid,)

    shown = json.dumps(report.to_dict())
    assert "PRIVATE KEY" not in shown and old not in shown


def test_kr_1_an_undated_retired_key_gets_a_time_instead_of_living_forever(vault):
    legacy = _pem()
    vault.set(rotation.ACTIVE_NAME, _pem().encode())
    vault.set(rotation.RETIRED_NAME, json.dumps([legacy]).encode())

    rotation.rotate_signing_key(_read(vault), _write(vault), now=NOW, overlap_seconds=60)

    with vault.get(rotation.RETIRED_NAME) as s:
        retired = rotation.decode_retired(s.as_str())
    assert {r.kid for r in retired} == {
        keys_mod.SigningKey.from_pem(legacy).kid,
        retired[-1].kid,
    }
    assert all(r.retire_after == NOW + 60 for r in retired)


def test_kr_1_with_no_active_key_in_the_vault_nothing_is_written(vault):
    with pytest.raises(rotation.KeyRotationError, match=rotation.ACTIVE_NAME):
        rotation.rotate_signing_key(_read(vault), _write(vault), now=NOW, overlap_seconds=60)
    assert not vault.exists(rotation.RETIRED_NAME)


# --------------------------------------------------------------------------- KR-2


def test_kr_2_the_default_window_is_the_longest_sign_in_lifetime_configured(monkeypatch):
    monkeypatch.setattr(webauth_session, "DEFAULT_SESSION_TTL", timedelta(hours=12))
    monkeypatch.setattr(webauth_session, "REMEMBER_SESSION_TTL", timedelta(days=30))
    monkeypatch.setattr(webauth_config, "ACCESS_TOKEN_EXPIRE_MINUTES", 60)
    monkeypatch.setattr(webauth_config, "REFRESH_TOKEN_EXPIRE_DAYS", 45)
    assert rotation.longest_session_lifetime() == timedelta(days=45)

    monkeypatch.setattr(webauth_config, "REFRESH_TOKEN_EXPIRE_DAYS", 7)
    assert rotation.longest_session_lifetime() == timedelta(days=30)


def test_kr_2_remember_me_reads_the_same_lifetime_the_rotation_does():
    from axiom.extensions.builtins.webgate.api import routers

    assert routers.REMEMBER_TTL == webauth_session.REMEMBER_SESSION_TTL


def test_kr_2_a_rotation_without_a_window_uses_the_longest_lifetime(vault):
    vault.set(rotation.ACTIVE_NAME, _pem().encode())
    report = rotation.rotate_signing_key(_read(vault), _write(vault), now=NOW)
    window = rotation.longest_session_lifetime().total_seconds()
    assert report.overlap_seconds == window
    assert report.retire_after == NOW + window


# --------------------------------------------------------------------------- KR-4


def test_kr_4_a_running_process_signs_with_the_new_key_and_keeps_old_sessions(vault, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    vault.set(rotation.ACTIVE_NAME, _pem().encode())
    before = create_access_token({"sub": "@ana:site"})
    old_kid = keys_mod.get_key_store().active.kid

    rotation.rotate_signing_key(_read(vault), _write(vault), now=keys_mod._now(), overlap_seconds=3600)

    store = keys_mod.get_key_store()  # the same process: no reset, no restart
    assert store.active.kid != old_kid
    after = create_access_token({"sub": "@ana:site"})
    import jwt as pyjwt

    assert pyjwt.get_unverified_header(after)["kid"] == store.active.kid
    assert verify_token(before)["sub"] == "@ana:site"
    assert verify_token(after)["sub"] == "@ana:site"


def test_kr_4_a_retired_key_past_its_time_stops_verifying(vault, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    clock = {"t": NOW}
    monkeypatch.setattr(keys_mod, "_now", lambda: clock["t"])
    vault.set(rotation.ACTIVE_NAME, _pem().encode())
    before = create_access_token({"sub": "@ana:site"}, expires_delta=timedelta(days=3650))

    rotation.rotate_signing_key(_read(vault), _write(vault), now=NOW, overlap_seconds=3600)
    assert verify_token(before) is not None

    clock["t"] = NOW + 3601
    assert verify_token(before) is None
    kids = {k["kid"] for k in keys_mod.get_key_store().jwks()["keys"]}
    assert kids == {keys_mod.get_key_store().active.kid}


def test_kr_4_nothing_is_reread_until_the_vault_says_something_changed(vault, monkeypatch):
    vault.set(rotation.ACTIVE_NAME, _pem().encode())
    first = keys_mod.get_key_store()
    reads = {"n": 0}
    real_get = vault.get

    def counting_get(name):
        reads["n"] += 1
        return real_get(name)

    monkeypatch.setattr(vault, "get", counting_get)
    for _ in range(5):
        assert keys_mod.get_key_store() is first
    assert reads["n"] == 0


# --------------------------------------------------------------------------- KR-5


def test_kr_5_a_deployed_process_will_not_start_without_its_vault(vault, monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    vault.set(rotation.ACTIVE_NAME, _pem().encode())
    vault.values.reachable = False
    with pytest.raises(RuntimeError, match="vault"):
        keys_mod.load_key_store()


def test_kr_5_losing_the_vault_later_keeps_the_keys_already_loaded(vault, monkeypatch, caplog):
    monkeypatch.setenv("ENVIRONMENT", "production")
    vault.set(rotation.ACTIVE_NAME, _pem().encode())
    first = keys_mod.get_key_store()
    vault.values.reachable = False
    with caplog.at_level(logging.WARNING, logger="axiom.webauth.keys"):
        assert keys_mod.get_key_store() is first
    assert "vault" in caplog.text


def test_kr_5_a_dev_process_with_no_key_anywhere_still_mints_one(vault):
    assert keys_mod.load_key_store().active is not None


# --------------------------------------------------------------------------- KR-6


def test_kr_6_an_env_key_shadowing_the_vault_is_reported(vault, monkeypatch, caplog):
    monkeypatch.setenv("ENVIRONMENT", "production")
    pinned = _pem()
    monkeypatch.setenv("WEBAUTH_SIGNING_KEY", pinned)
    vault.set(rotation.ACTIVE_NAME, _pem().encode())
    with caplog.at_level(logging.WARNING, logger="axiom.webauth.keys"):
        store = keys_mod.load_key_store()
    assert store.active.kid == keys_mod.SigningKey.from_pem(pinned).kid
    assert "WEBAUTH_SIGNING_KEY" in caplog.text and rotation.ACTIVE_NAME in caplog.text
    assert pinned not in caplog.text
