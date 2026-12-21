# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The local vault's token does not lapse, and a lapsed one is repaired, not misdiagnosed.

Found 2026-12-15 walking the onboarding guide: setup asked OpenBao for a token with ``ttl=8760h``;
OpenBao capped it at its mount maximum, 768 hours, without saying so. 32 days after setup every read
answered ``403 permission denied`` (bound reads, the AI apps' data tools, storing a new key), while
``setup`` showed the vault green and sent the person to sign in again, which could not store the key.
"""

from __future__ import annotations

import io
import json
import urllib.error
from pathlib import Path

from axiom.extensions.builtins.secrets import vault_lock as vl
from axiom.extensions.builtins.secrets import vault_setup
from axiom.extensions.builtins.secrets import vault_token as vt

ROOT = "root-token-canary-0101"


def _denied(path: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(path, 403, "Forbidden", {}, io.BytesIO(b'{"errors":["permission denied"]}'))


class Bao:
    """OpenBao's token API as the local vault uses it: create, lookup-self, revoke; tokens can lapse."""

    def __init__(self) -> None:
        self.sealed = False
        self.tokens: dict[str, dict] = {}
        self.created: list[dict] = []
        self.revoked: list[str] = []

    def issue_old_kind(self, *, expired: bool) -> str:
        tok = f"old-{len(self.tokens)}"
        self.tokens[tok] = {"period": 0, "ttl": 0 if expired else 3600, "expired": expired}
        return tok

    def call(self, method, path, body=None, token=None):
        if path == "/v1/sys/init":
            return {"initialized": True}
        if path in ("/v1/sys/seal-status", "/v1/sys/health"):
            return {"sealed": self.sealed}
        if path == "/v1/sys/unseal":
            self.sealed = False
            return {"sealed": False}
        if path == "/v1/sys/mounts":
            return {"kv/": {}}
        if path == "/v1/auth/token/create":
            assert token == ROOT
            self.created.append(body)
            tok = f"new-{len(self.tokens)}"
            period = 2764800 if body.get("period") else 0
            self.tokens[tok] = {"period": period, "ttl": 2764800, "expired": False}
            return {"auth": {"client_token": tok}}
        if path == "/v1/auth/token/lookup-self":
            t = self.tokens.get(token)
            if t is None or t["expired"]:
                raise _denied(path)
            return {"data": {"period": t["period"], "ttl": t["ttl"]}}
        if path == "/v1/auth/token/revoke":
            assert token == ROOT
            self.revoked.append(body["token"])
            return {}
        raise AssertionError(f"unexpected call {method} {path}")


def _home(tmp_path: Path, token: str | None) -> Path:
    d = tmp_path / "openbao"
    (d / "unseal").mkdir(parents=True)
    (d / "init.json").write_text(json.dumps({"keys": ["k"], "root_token": ROOT}))
    (d / "unseal" / "key").write_text("k")
    if token is not None:
        (d / "axi-token").write_text(token)
    return d


def _initialise(d: Path, bao: Bao) -> list[str]:
    out = vault_setup._initialise(
        d, addr="http://127.0.0.1:8200", vault=bao, system="linux", run=lambda *a, **k: None,
        actions=[], notes=[], write_settings=lambda **kw: d / "secrets.toml", runtime="docker",
        wait_s=1, sleep=lambda s: None, container="c")
    return out["actions"]


# VT-1
def test_setup_issues_a_token_with_no_maximum_life(tmp_path):
    bao = Bao()
    _initialise(_home(tmp_path, None), bao)
    (asked,) = bao.created
    assert asked.get("period"), "a periodic token renews forever; a ttl is capped at 32 days"
    assert "ttl" not in asked, "OpenBao silently shortens a ttl past the mount maximum"


# VT-2
def test_setup_replaces_a_token_that_has_expired(tmp_path):
    bao = Bao()
    d = _home(tmp_path, bao.issue_old_kind(expired=True))
    said = _initialise(d, bao)
    new = (d / "axi-token").read_text()
    assert vt.token_state(bao, new) == "ok"
    assert any("had expired" in s for s in said)
    assert not any(new in s for s in said), "the token is never printed"


# VT-3
def test_setup_replaces_a_token_of_the_old_kind_before_it_lapses_and_retires_it(tmp_path):
    bao = Bao()
    old = bao.issue_old_kind(expired=False)
    d = _home(tmp_path, old)
    _initialise(d, bao)
    assert vt.token_state(bao, (d / "axi-token").read_text()) == "ok"
    assert bao.revoked == [old]


# VT-4
def test_setup_leaves_a_good_token_alone(tmp_path):
    bao = Bao()
    _initialise(_home(tmp_path, None), bao)
    bao.created.clear()
    d = tmp_path / "openbao"
    before = (d / "axi-token").read_text()
    _initialise(d, bao)
    assert bao.created == [] and (d / "axi-token").read_text() == before


# VT-5
def test_unlock_repairs_an_expired_token_on_a_locked_vault(tmp_path, monkeypatch):
    """A passphrase-locked vault keeps its root token encrypted: only unlock can reissue."""
    bao = Bao()
    d = _home(tmp_path, bao.issue_old_kind(expired=True))
    (d / "init.json").write_text(json.dumps({"initialized": True, "locked": vl.LOCKED_FILE}))
    monkeypatch.setattr(vl, "read_locked", lambda _d, _p: ("k", ROOT))
    said = vl.unlock(d, "a passphrase", vault=bao, sleep=lambda s: None)
    assert vt.token_state(bao, (d / "axi-token").read_text()) == "ok"
    assert any("had expired" in s for s in said)


# VT-6
def test_the_setup_checklist_says_the_token_expired_not_that_you_must_sign_in(tmp_path, monkeypatch):
    from axiom.extensions.builtins.secrets import vault_settings as vs
    from axiom.extensions.builtins.setup.steps import VaultStep

    bao = Bao()
    expired = bao.issue_old_kind(expired=True)
    bao.reachable = lambda: True
    monkeypatch.setattr(vs, "foreign_backend", lambda: "openbao")
    monkeypatch.setattr(vs, "openbao_url", lambda: "http://127.0.0.1:8200")
    monkeypatch.setattr(vs, "openbao_token", lambda: expired)
    env = type("Env", (), {"seams": {"vault_factory": lambda a: bao}, "cli": "axi", "system": "linux"})()
    line = VaultStep().check(env)
    assert not line.ok
    assert "token" in line.status and "expired" in line.status
    assert "setup` again" in line.fix or "vault unlock" in line.fix


# VT-7
def test_any_use_renews_the_token_at_most_once_a_day(tmp_path):
    sent: list[str] = []
    tf = tmp_path / "axi-token"
    tf.write_text("t")
    clock = [1_000_000.0]
    kw = {"now": lambda: clock[0], "send": lambda req: sent.append(req.full_url)}
    assert vt.keep_alive("http://127.0.0.1:8200", "t", str(tf), **kw)
    assert not vt.keep_alive("http://127.0.0.1:8200", "t", str(tf), **kw)
    clock[0] += vt.RENEW_EVERY_S + 1
    assert vt.keep_alive("http://127.0.0.1:8200", "t", str(tf), **kw)
    assert sent == ["http://127.0.0.1:8200/v1/auth/token/renew-self"] * 2


# VT-8
def test_renewal_never_reaches_a_vault_on_another_computer(tmp_path):
    sent: list[str] = []
    tf = tmp_path / "axi-token"
    tf.write_text("t")
    assert not vt.keep_alive("https://vault.example.org", "t", str(tf), send=lambda r: sent.append(r))
    assert sent == []


# VT-9
def test_opening_the_credential_store_renews_the_local_token(tmp_path, monkeypatch):
    from axiom.extensions.builtins.secrets.foreign import store

    calls: list[int] = []
    monkeypatch.setattr(vt, "keep_local_vault_alive", lambda: calls.append(1) or True)
    monkeypatch.setenv("AXIOM_FOREIGN_SECRETS_BACKEND", "openbao")
    monkeypatch.setenv("AXIOM_OPENBAO_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AXIOM_OPENBAO_TOKEN", "t")
    store.open_default_value_store(tmp_path)
    assert calls == [1]


# VT-10
def test_the_setup_checklist_flags_a_token_that_will_lapse_so_setup_replaces_it_in_time(monkeypatch):
    """Every install before this fix holds a token that lapses 32 days after setup."""
    from axiom.extensions.builtins.secrets import vault_settings as vs
    from axiom.extensions.builtins.setup.steps import VaultStep

    bao = Bao()
    old = bao.issue_old_kind(expired=False)
    bao.reachable = lambda: True
    monkeypatch.setattr(vs, "foreign_backend", lambda: "openbao")
    monkeypatch.setattr(vs, "openbao_url", lambda: "http://127.0.0.1:8200")
    monkeypatch.setattr(vs, "openbao_token", lambda: old)
    env = type("Env", (), {"seams": {"vault_factory": lambda a: bao}, "cli": "axi", "system": "linux"})()
    line = VaultStep().check(env)
    assert not line.ok and "token" in line.status and "expire" in line.status


# VT-11
def test_mcp_doctor_says_the_token_expired_instead_of_ok():
    """`mcp doctor` passed a token for being present; an AI app's data tools then all answered 403."""
    from axiom.extensions.builtins.mcp.clean_env_doctor import rows

    out = rows({"vault": {"backend": "openbao", "backend_from": "config", "token_from": "config",
                          "token_state": "expired"}, "binding": None}, cli="axi")
    token = next(r for r in out if r.name == "Vault token")
    assert not token.ok and "expired" in token.status and "setup" in token.fix
