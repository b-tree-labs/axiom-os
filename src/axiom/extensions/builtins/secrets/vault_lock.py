# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""Lock the local vault with a passphrase: ``vault lock`` and ``vault unlock``.

``vault setup`` leaves the unseal key in ``<state>/openbao/unseal/key`` (the container reads it to
unseal itself after a restart) and the unseal key and root token in ``init.json``. A copy of the
state directory therefore opened every credential. Locking:

1. rekeys the vault (``sys/rotate/root``), so a copy of the old key (a disk backup, a synced folder) opens nothing;
2. writes the new key and the root token into one file encrypted to a passphrase, with the same
   scrypt + AES-256-GCM format as the vault backups (``axiom.infra.vault_backup.crypto``);
3. proves the file works: seals the vault and unseals it with the key read back from the file;
4. only then removes the plain copies.

From then on the vault starts sealed (the container's start script finds no key file), and
``vault unlock`` opens it with the passphrase. Nothing here prints a key, a token or a passphrase.

A crash between steps 1 and 2 would lose the new key; the window is one local HTTP call and a
file write. The encrypted vault backup (``vault backup``) is the recovery path for that and for a
forgotten passphrase.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from axiom.infra.vault_backup import crypto

from .vault_setup import Runner, _wait_until_active, _write_private, restrict_to_owner, system_name

LOCKED_FILE = "locked.bao"
_PURPOSE = "local-vault-unlock"


class LockError(RuntimeError):
    """A sentence for the person; never carries a key, a token or a passphrase."""


def is_locked(d: Path) -> bool:
    try:
        return bool(json.loads((d / "init.json").read_text(encoding="utf-8")).get("locked"))
    except (OSError, ValueError):
        return False


def _write_locked(d: Path, key: str, root: str, passphrase: str, system: str | None, run: Runner) -> None:
    sealed = crypto.seal(
        {"unseal-key": {"kind": "openbao", "value": key.encode()},
         "root-token": {"kind": "openbao", "value": root.encode()}},
        {"purpose": _PURPOSE},
        passphrase=passphrase,
    )
    path = d / LOCKED_FILE
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(sealed.archive)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    restrict_to_owner(path, system, run=run)


def read_locked(d: Path, passphrase: str) -> tuple[str, str]:
    """``(unseal key, root token)`` from the encrypted file. Raises LockError on a wrong passphrase."""
    try:
        data = (d / LOCKED_FILE).read_bytes()
    except OSError:
        raise LockError(f"the vault is marked locked but {d / LOCKED_FILE} is missing") from None
    try:
        _header, body = crypto.open_archive(data, unlock=passphrase)
    except crypto.VaultBackupError:
        raise LockError("that passphrase does not open the vault") from None
    entries = body["entries"]
    return bytes(entries["unseal-key"]["value"]).decode(), bytes(entries["root-token"]["value"]).decode()


def lock(d: Path, passphrase: str, *, vault: Any, system: str | None = None,
         run: Runner = subprocess.run, sleep: Callable[[float], None] = time.sleep) -> list[str]:
    """Rekey, encrypt the key and root token to ``passphrase``, prove it, remove the plain copies."""
    if is_locked(d):
        return ["the vault is already locked with a passphrase; nothing changed"]
    try:
        crypto._check_passphrase(passphrase)
    except crypto.WeakPassphrase as exc:
        raise LockError(str(exc)) from None
    try:
        init = json.loads((d / "init.json").read_text(encoding="utf-8"))
        old_key, root = init["keys"][0], init["root_token"]
    except (OSError, ValueError, KeyError, IndexError):
        raise LockError(f"no initialised local vault at {d}; run `vault setup` first") from None

    said: list[str] = []
    if vault.call("GET", "/v1/sys/seal-status")["sealed"]:
        vault.call("PUT", "/v1/sys/unseal", body={"key": old_key})
    # OpenBao 2.x rekeys through the authenticated sys/rotate/root API (sys/rekey answers 405).
    # Cancel a rekey an earlier, interrupted attempt left open; until it completes the old key
    # is still the key, so cancelling loses nothing.
    vault.call("DELETE", "/v1/sys/rotate/root/init", token=root)
    started = vault.call("PUT", "/v1/sys/rotate/root/init",
                         body={"secret_shares": 1, "secret_threshold": 1}, token=root)
    nonce = (started.get("data") or started)["nonce"]
    done = vault.call("PUT", "/v1/sys/rotate/root/update", body={"key": old_key, "nonce": nonce}, token=root)
    done = done.get("data") or done
    if not done.get("complete") or not done.get("keys"):
        raise LockError("the vault did not finish rekeying; nothing was removed, and the old key still works")
    _write_locked(d, done["keys"][0], root, passphrase, system, run)
    said.append("vault rekeyed: a copy of the old unseal key no longer opens it")

    key_back, _ = read_locked(d, passphrase)
    vault.call("PUT", "/v1/sys/seal", token=root)
    vault.call("PUT", "/v1/sys/unseal", body={"key": key_back})
    if vault.call("GET", "/v1/sys/seal-status")["sealed"] or not _wait_until_active(vault, 30, sleep):
        raise LockError(
            f"the vault did not reopen with the encrypted key; the plain copies are kept. "
            f"Run `vault unlock`; {d / LOCKED_FILE} holds the key")
    said.append("checked: the vault reopens with the passphrase")

    notes: list[str] = []
    _write_private(d / "init.json", json.dumps({"initialized": True, "locked": LOCKED_FILE}),
                   system or "", run, notes)
    (d / "unseal" / "key").unlink(missing_ok=True)
    said.append("plain copies of the unseal key and root token removed; after a restart, run `vault unlock`")
    return said + notes


def unlock(d: Path, passphrase: str, *, vault: Any,
           sleep: Callable[[float], None] = time.sleep) -> list[str]:
    """Unseal the local vault with the key in the encrypted file."""
    """Unseal the local vault with the key in the encrypted file, and repair its access token.

    The root token is only ever in the encrypted file, so this is the one place a locked vault's
    token can be reissued when it has expired (or was issued the kind that lapses).
    """
    from .vault_token import ensure_token

    if not is_locked(d):
        raise LockError("this vault is not locked with a passphrase; `vault setup` unseals it")
    key, root = read_locked(d, passphrase)
    said: list[str] = []
    if not vault.call("GET", "/v1/sys/seal-status")["sealed"]:
        said.append("the vault is already unlocked")
    else:
        vault.call("PUT", "/v1/sys/unseal", body={"key": key})
        if vault.call("GET", "/v1/sys/seal-status")["sealed"] or not _wait_until_active(vault, 30, sleep):
            raise LockError("the vault did not open; check it is running (`vault setup` reports its state)")
        said.append("vault unlocked")
    notes: list[str] = []
    changed = ensure_token(vault, root, d / "axi-token",
                           lambda p, v: _write_private(p, v, system_name(), subprocess.run, notes))
    if changed:
        said.append(changed)
    return said + notes
