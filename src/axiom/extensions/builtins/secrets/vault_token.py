# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
"""The local vault's access token: issued so it does not lapse, kept alive by use, repaired when it has.

``vault setup`` used to ask for a token with ``ttl = 8760h``. OpenBao caps a token's life at the
token mount's maximum (768 hours by default) and says nothing, so every install's token expired 32
days after setup. From then on every read and write answered ``403 permission denied``: bound reads,
the AI apps' data tools, and storing a new key all failed, while ``setup`` reported the vault as fine
and sent the person to sign in again.

Now the token is *periodic*: it has no maximum life, and each renewal gives it another period. Any
process that opens the local vault renews it at most once a day (``keep_alive``), so a computer used
at least once a month never loses it. ``ensure_token`` replaces a token that has expired, or one
issued the old way, and is what ``vault setup``, ``setup`` and ``vault unlock`` call. Nothing here
prints a token.
"""

from __future__ import annotations

import os
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

#: One renewal gives the token this long again. Equal to OpenBao's default mount maximum, so the
#: request is never silently shortened.
PERIOD = "768h"
TOKEN_REQUEST: dict[str, Any] = {
    "policies": ["axi"], "period": PERIOD, "renewable": True, "display_name": "axi-local",
}
#: How often a process renews: often enough that a month of disuse is the only way to lose it.
RENEW_EVERY_S = 24 * 3600

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}


def token_state(vault: Any, token: str) -> str:
    """``missing``, ``expired`` (the vault refuses it), ``not-periodic`` (issued the old way and
    will lapse), ``ok``, or ``unknown`` (the vault did not say; treated as fine)."""
    if not token:
        return "missing"
    try:
        answer = vault.call("GET", "/v1/auth/token/lookup-self", token=token)
    except urllib.error.HTTPError as exc:
        return "expired" if exc.code in (401, 403) else "unknown"
    except PermissionError:
        return "expired"
    except Exception:  # noqa: BLE001 - not reachable or not answering like a vault: not ours to judge here
        return "unknown"
    data = (answer or {}).get("data") if isinstance(answer, dict) else None
    if not isinstance(data, dict) or not data:
        return "unknown"
    try:
        period = int(data.get("period") or 0)
    except (TypeError, ValueError):
        period = 0
    return "ok" if period > 0 else "not-periodic"


_SAID = {
    "missing": "vault token issued (kv only)",
    "expired": "vault token had expired, so every read was refused; a new one was issued that does "
               "not expire while this computer uses it",
    "not-periodic": "vault token replaced with one that does not expire while this computer uses it "
                    "(the old kind lapsed after 32 days)",
}


def ensure_token(vault: Any, root: str, token_path: Path,
                 write: Callable[[Path, str], None]) -> str | None:
    """Issue a periodic token into ``token_path`` unless the one there is fine. Returns what changed."""
    old = ""
    try:
        old = token_path.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    state = token_state(vault, old)
    if state in ("ok", "unknown"):
        return None
    tok = vault.call("POST", "/v1/auth/token/create", TOKEN_REQUEST, root)
    write(token_path, tok["auth"]["client_token"])
    if state == "not-periodic":
        try:  # still valid until it lapses: retire it now rather than leave it working
            vault.call("POST", "/v1/auth/token/revoke", {"token": old}, root)
        except Exception:  # noqa: BLE001 - it lapses by itself anyway
            pass
    return _SAID[state]


def keep_alive(url: str, token: str, token_file: str, *, now: Callable[[], float] = time.time,
               send: Callable[[urllib.request.Request], Any] | None = None) -> bool:
    """Renew the local vault's token, at most once a day. Best effort: never raises, never prints.

    Only for a vault on this computer whose token lives in a file the settings name: the stamp
    beside that file is what keeps this to once a day across every process.
    """
    if not (url and token and token_file):
        return False
    if (urlsplit(url).hostname or "") not in _LOOPBACK:
        return False
    stamp = Path(token_file).expanduser().with_name(Path(token_file).name + ".renewed")
    try:
        if now() - stamp.stat().st_mtime < RENEW_EVERY_S:
            return False
    except OSError:
        pass
    req = urllib.request.Request(url.rstrip("/") + "/v1/auth/token/renew-self", method="POST",
                                 data=b"{}", headers={"X-Vault-Token": token})
    try:
        if send is not None:
            send(req)
        else:
            with urllib.request.urlopen(req, timeout=3):  # noqa: S310 - loopback only, checked above
                pass
    except Exception:  # noqa: BLE001 - an expired token cannot be renewed; setup repairs it
        return False
    try:
        stamp.parent.mkdir(parents=True, exist_ok=True)
        stamp.touch()
        os.utime(stamp, (now(), now()))
    except OSError:
        pass
    return True


def keep_local_vault_alive() -> bool:
    """``keep_alive`` with this process's vault settings. Called when the credential store opens."""
    try:
        from . import vault_settings as vs

        named = str(vs._section(vs.load(), "openbao").get("token_file") or "").strip()
        return keep_alive(vs.openbao_url(), vs.openbao_token(), named)
    except Exception:  # noqa: BLE001 - renewal must never stop a read
        return False


__all__ = ["PERIOD", "TOKEN_REQUEST", "ensure_token", "keep_alive", "keep_local_vault_alive",
           "token_state"]
