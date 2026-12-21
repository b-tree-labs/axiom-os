# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""`vault lock` / `vault unlock`: the local vault opens with a passphrase, not a key file.

Before this, the unseal key and the root token sat in plain files beside the vault's data, so a
copy of the state directory opened every credential.
"""

from __future__ import annotations

import io
import json
import urllib.error

import pytest

from axiom.extensions.builtins.secrets import vault_lock as vl
from axiom.extensions.builtins.secrets import vault_setup

PASS = "correct horse battery staple"
OLD_KEY = "old-unseal-key-canary-0001"
ROOT = "root-token-canary-0002"


class FakeBao:
    """Just enough of OpenBao's sys API: seal status, unseal, seal, rekey."""

    def __init__(self) -> None:
        self.key = OLD_KEY
        self.sealed = False
        self.calls: list[tuple[str, str]] = []

    def call(self, method, path, body=None, token=None):
        self.calls.append((method, path))
        if path == "/v1/sys/seal-status":
            return {"sealed": self.sealed}
        if path == "/v1/sys/init":
            return {"initialized": True}
        if path == "/v1/sys/health":
            return {"sealed": self.sealed}
        if path == "/v1/sys/unseal":
            if body["key"] == self.key:
                self.sealed = False
            return {"sealed": self.sealed}
        if path == "/v1/sys/seal":
            assert token == ROOT
            self.sealed = True
            return {}
        # OpenBao 2.x: rekeying is the authenticated sys/rotate/root API (the old unauthenticated
        # sys/rekey answers 405), and answers nest under "data".
        if path == "/v1/sys/rekey/init" or path == "/v1/sys/rekey/update":
            raise AssertionError("OpenBao 2.x refuses sys/rekey: unsupported operation")
        if path == "/v1/sys/rotate/root/init":
            assert token == ROOT
            if method == "DELETE":
                self.rekeying = False
                return {}
            assert not getattr(self, "rekeying", False), "a rekey is already in progress"
            self.rekeying = True
            return {"data": {"nonce": "n1", "started": True}}
        if path == "/v1/sys/rotate/root/update":
            assert token == ROOT and body == {"key": self.key, "nonce": "n1"}
            self.key, self.rekeying = "new-unseal-key-0003", False
            return {"data": {"complete": True, "keys": [self.key]}}
        # Unlock also repairs the access token (test_the_vault_token_does_not_lapse.py covers it).
        if path == "/v1/auth/token/create":
            assert token == ROOT and body.get("period")
            return {"auth": {"client_token": "kv-token-0004"}}
        if path == "/v1/auth/token/lookup-self":
            return {"data": {"period": 2764800}}
        raise AssertionError(f"unexpected call {method} {path}")


@pytest.fixture
def d(tmp_path):
    d = tmp_path / "openbao"
    (d / "unseal").mkdir(parents=True)
    (d / "data").mkdir()
    (d / "init.json").write_text(json.dumps({"keys": [OLD_KEY], "keys_base64": ["x"], "root_token": ROOT}))
    (d / "unseal" / "key").write_text(OLD_KEY)
    return d


@pytest.fixture(autouse=True)
def fast_kdf(monkeypatch):
    from axiom.infra.vault_backup import crypto

    monkeypatch.setattr(crypto, "DEFAULT_KDF", {"n": 2**10, "r": 8, "p": 1})


def _all_text(d):
    return "".join(p.read_bytes().decode("utf-8", "replace") for p in d.rglob("*") if p.is_file())


def test_lock_leaves_no_key_or_root_token_in_plain_text(d):
    bao = FakeBao()
    vl.lock(d, PASS, vault=bao)
    assert not (d / "unseal" / "key").exists()
    on_disk = _all_text(d)
    for secret in (OLD_KEY, ROOT, bao.key, PASS):
        assert secret not in on_disk
    assert vl.is_locked(d)


def test_lock_rekeys_so_an_old_copy_of_the_key_no_longer_opens_the_vault(d):
    bao = FakeBao()
    vl.lock(d, PASS, vault=bao)
    assert bao.key != OLD_KEY
    assert ("PUT", "/v1/sys/rotate/root/update") in bao.calls


def test_lock_clears_a_rekey_an_earlier_attempt_left_open(d):
    bao = FakeBao()
    bao.rekeying = True
    vl.lock(d, PASS, vault=bao)
    assert bao.key != OLD_KEY


def test_lock_proves_the_new_key_opens_the_vault_before_finishing(d):
    bao = FakeBao()
    vl.lock(d, PASS, vault=bao)
    # sealed, then unsealed again with the key read back from the encrypted file
    assert ("PUT", "/v1/sys/seal") in bao.calls and bao.sealed is False


def test_unlock_opens_a_sealed_vault_with_the_passphrase(d):
    bao = FakeBao()
    vl.lock(d, PASS, vault=bao)
    bao.sealed = True
    said = vl.unlock(d, PASS, vault=bao)
    assert bao.sealed is False and any("unlocked" in s for s in said)


def test_a_wrong_passphrase_is_refused_and_not_echoed(d):
    bao = FakeBao()
    vl.lock(d, PASS, vault=bao)
    bao.sealed = True
    with pytest.raises(vl.LockError) as err:
        vl.unlock(d, "not the passphrase at all", vault=bao)
    assert bao.sealed is True and "not the passphrase" not in str(err.value)


def test_unlock_on_an_open_vault_does_nothing(d):
    bao = FakeBao()
    vl.lock(d, PASS, vault=bao)
    bao.calls.clear()
    said = vl.unlock(d, PASS, vault=bao)
    assert ("PUT", "/v1/sys/unseal") not in bao.calls and any("already" in s for s in said)


def test_locking_twice_changes_nothing(d):
    bao = FakeBao()
    vl.lock(d, PASS, vault=bao)
    before = (d / vl.LOCKED_FILE).read_bytes()
    said = vl.lock(d, PASS, vault=bao)
    assert (d / vl.LOCKED_FILE).read_bytes() == before and any("already" in s for s in said)


def test_a_short_passphrase_is_refused_before_anything_changes(d):
    bao = FakeBao()
    with pytest.raises(vl.LockError):
        vl.lock(d, "short", vault=bao)
    assert (d / "unseal" / "key").exists() and bao.key == OLD_KEY and bao.calls == []


def test_setup_on_a_locked_sealed_vault_asks_for_unlock_and_writes_no_key(d):
    bao = FakeBao()
    vl.lock(d, PASS, vault=bao)
    bao.sealed = True
    with pytest.raises(vault_setup.SetupError) as err:
        vault_setup._initialise(d, addr="http://127.0.0.1:8200", vault=bao, system="Darwin",
                                run=lambda *a, **k: None, actions=[], notes=[], write_settings=None,
                                runtime="docker", wait_s=0, sleep=lambda s: None, container="axi-openbao")
    assert "vault unlock" in str(err.value)
    assert not (d / "unseal" / "key").exists()


def test_a_read_from_a_sealed_vault_says_how_to_unlock(monkeypatch):
    from axiom.extensions.builtins.secrets.providers.openbao import _BaoTransport

    def sealed(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 503, "sealed", {}, io.BytesIO(b'{"errors":["Vault is sealed"]}'))

    monkeypatch.setattr("urllib.request.urlopen", sealed)
    with pytest.raises(RuntimeError) as err:
        _BaoTransport("http://127.0.0.1:8200", token="t").request("GET", "kv/data/x")
    assert "vault unlock" in str(err.value)


def test_a_sealed_remote_vault_does_not_point_at_the_local_unlock(monkeypatch):
    """A team vault on another host is not ours to unlock: say who has to act."""
    from axiom.extensions.builtins.secrets.providers.openbao import _BaoTransport

    def sealed(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 503, "sealed", {}, io.BytesIO(b'{"errors":["Vault is sealed"]}'))

    monkeypatch.setattr("urllib.request.urlopen", sealed)
    with pytest.raises(RuntimeError) as err:
        _BaoTransport("https://vault.example.org:8200", token="t").request("GET", "kv/data/x")
    assert "vault unlock" not in str(err.value) and "sealed" in str(err.value)


def test_unlock_on_a_vault_never_locked_points_at_setup(d):
    with pytest.raises(vl.LockError) as err:
        vl.unlock(d, PASS, vault=FakeBao())
    assert "vault setup" in str(err.value)


# --- the commands --------------------------------------------------------------------------


def test_the_lock_and_unlock_skills_run_the_lock(d):
    from axiom.extensions.builtins.vault.skills import values

    bao = FakeBao()
    r = values.lock({"passphrase": PASS, "_dir": str(d), "_vault": bao})
    assert r.ok and vl.is_locked(d)
    bao.sealed = True
    r = values.unlock({"passphrase": PASS, "_dir": str(d), "_vault": bao})
    assert r.ok and bao.sealed is False
    bao.sealed = True
    r = values.unlock({"passphrase": "wrong wrong wrong", "_dir": str(d), "_vault": bao})
    assert not r.ok and bao.sealed is True


def test_a_skill_without_a_passphrase_refuses(d):
    from axiom.extensions.builtins.vault.skills import values

    r = values.lock({"_dir": str(d), "_vault": FakeBao()})
    assert not r.ok and "prompt" in r.errors[0]


def test_the_passphrase_is_never_a_command_line_option():
    from axiom.extensions.builtins.vault import cli

    parser = cli.build_parser() if hasattr(cli, "build_parser") else None
    src = open(cli.__file__, encoding="utf-8").read()
    assert '"--passphrase"' not in src.split('verb("lock")')[1].split("verb(")[0]
    assert "lock" in cli.VERBS and "unlock" in cli.VERBS
    del parser


def test_the_cli_reads_the_passphrase_from_stdin_when_piped(monkeypatch):
    from axiom.extensions.builtins.vault import cli

    monkeypatch.setattr("sys.stdin", io.StringIO(PASS + "\n"))
    assert cli._read_passphrase(confirm=True) == PASS
