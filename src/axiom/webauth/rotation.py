# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Rotate the web sign-in signing key pair without signing anybody out.

The pair lives in the vault as two entries:

- ``webauth-signing-key``: the active key, a PKCS8 PEM. It signs every new
  session and token.
- ``webauth-retired-keys``: a JSON array of keys that only *verify*. Each entry
  is ``{"pem", "kid", "retire_after"}``; ``retire_after`` is epoch seconds, after
  which the key verifies nothing and the next rotation drops it. A bare PEM
  string (the format before retire-after times) is read as undated.

A rotation mints a new key of the same type (ES256, P-256), retires the old
active key with a retire-after time, prunes retired keys whose time has passed,
and writes both entries. The retired set is written FIRST, so a process that
reads between the two writes sees the old active key in both places and never
a moment without it.

The retire-after window defaults to :func:`longest_session_lifetime`: a session
signed one second before the rotation must still verify for as long as the
configuration lets a session live, or the rotation signs that person out. The
window is read from the webauth configuration, never assumed.

Nothing here returns, logs or raises with key material. A report carries key
ids (RFC 7638 thumbprints of public keys) and times only.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import timedelta
from typing import Any

#: Vault entry names. One place, so the key store and the rotation can never
#: read two different names for the same key.
ACTIVE_NAME = "webauth-signing-key"
RETIRED_NAME = "webauth-retired-keys"
#: The rotation provider kind the vault dispatches this pair to.
PROVIDER_KIND = "webauth-signing-key"


class KeyRotationError(RuntimeError):
    """A rotation could not complete. Never carries key material."""


@dataclass(frozen=True)
class RetiredKey:
    """A verify-only key and when it stops verifying (``None``: undated)."""

    pem: str
    kid: str
    retire_after: float | None = None

    def is_past(self, now: float) -> bool:
        return self.retire_after is not None and self.retire_after <= now


@dataclass(frozen=True)
class RotationReport:
    """What a rotation did, by key id and time. Safe to print and to journal."""

    new_kid: str
    old_kid: str
    retire_after: float
    overlap_seconds: float
    pruned_kids: tuple[str, ...] = ()
    kept_kids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["pruned_kids"] = list(self.pruned_kids)
        d["kept_kids"] = list(self.kept_kids)
        return d


def longest_session_lifetime() -> timedelta:
    """The longest time a token signed now can stay valid, from configuration.

    The longest of: a browser session, a "remember me" session, an access
    token and a refresh token. Read at call time, so a configured lifetime
    (``ACCESS_TOKEN_EXPIRE_MINUTES``, ``REFRESH_TOKEN_EXPIRE_DAYS``) is the one
    used. A caller that mints a token with an explicit longer lifetime is not
    bounded by this; pass the overlap explicitly for such a node.
    """
    from . import config, session

    return max(
        session.DEFAULT_SESSION_TTL,
        session.REMEMBER_SESSION_TTL,
        timedelta(minutes=config.ACCESS_TOKEN_EXPIRE_MINUTES),
        timedelta(days=config.REFRESH_TOKEN_EXPIRE_DAYS),
    )


def leak_overlap() -> timedelta:
    """The overlap after a leak: one browser session, from configuration.

    A leaked key verifies forged tokens for as long as it stays in the retired
    set, so the routine window (:func:`longest_session_lifetime`, up to the
    "remember me" lifetime) is too long after an exposure. One browser session
    keeps anyone signed in now from being signed out mid-session; a "remember
    me" session signed by the old key ends and its holder signs in again once.
    """
    from . import session

    return session.DEFAULT_SESSION_TTL


def _kid_of(pem: str) -> str:
    from .keys import SigningKey

    return SigningKey.from_pem(pem).kid


def decode_retired(text: str | None) -> list[RetiredKey]:
    """The retired set from its stored JSON. Accepts dated objects and bare PEMs."""
    if not text:
        return []
    try:
        raw = json.loads(text)
    except ValueError:
        raise KeyRotationError(f"{RETIRED_NAME} is not valid JSON") from None
    if not isinstance(raw, list):
        raise KeyRotationError(f"{RETIRED_NAME} must be a JSON array")
    out: list[RetiredKey] = []
    for entry in raw:
        if isinstance(entry, str):
            out.append(RetiredKey(pem=entry, kid=_kid_of(entry)))
        elif isinstance(entry, dict) and isinstance(entry.get("pem"), str):
            pem = entry["pem"]
            when = entry.get("retire_after")
            out.append(
                RetiredKey(
                    pem=pem,
                    kid=_kid_of(pem),
                    retire_after=float(when) if when is not None else None,
                )
            )
        else:
            raise KeyRotationError(f"{RETIRED_NAME} holds an entry that is neither a PEM nor a key object")
    return out


def encode_retired(keys: list[RetiredKey]) -> str:
    return json.dumps(
        [{"pem": k.pem, "kid": k.kid, "retire_after": k.retire_after} for k in keys],
        separators=(",", ":"),
    )


def rotate_signing_key(
    read: Callable[[str], str | None],
    write: Callable[[str, str], None],
    *,
    now: float,
    overlap_seconds: float | None = None,
) -> RotationReport:
    """Rotate the pair through ``read``/``write`` (vault entry name -> text).

    ``overlap_seconds=None`` uses :func:`longest_session_lifetime`. An explicit
    ``0`` retires the old key at once, which ends every session it signed: that
    is the caller's choice to make, never the default.
    """
    from .keys import SigningKey

    current = read(ACTIVE_NAME)
    if not current:
        raise KeyRotationError(
            f"no {ACTIVE_NAME} in the vault to rotate; store the node's key there first"
        )
    try:
        old = SigningKey.from_pem(current)
    except Exception:  # noqa: BLE001 - the parser's message could quote the input
        raise KeyRotationError(f"{ACTIVE_NAME} in the vault is not a PEM private key") from None

    window = float(
        longest_session_lifetime().total_seconds() if overlap_seconds is None else overlap_seconds
    )
    if window < 0:
        raise KeyRotationError("the overlap window cannot be negative")
    retire_after = now + window

    retired = decode_retired(read(RETIRED_NAME))
    pruned = tuple(k.kid for k in retired if k.is_past(now))
    kept: list[RetiredKey] = []
    for k in retired:
        if k.is_past(now) or k.kid == old.kid:
            continue
        # An undated key would verify forever. It gets the same window as the
        # key being retired now, which is the most it could still need.
        kept.append(k if k.retire_after is not None else RetiredKey(k.pem, k.kid, retire_after))
    kept.append(RetiredKey(pem=current, kid=old.kid, retire_after=retire_after))

    new = SigningKey.generate(old.alg)
    new_pem = new.to_pem()
    write(RETIRED_NAME, encode_retired(kept))
    write(ACTIVE_NAME, new_pem)

    # Read back. A store that accepts a write and keeps the old value must not
    # end in a success report.
    if read(ACTIVE_NAME) != new_pem:
        raise KeyRotationError(
            f"the new key did not persist: {ACTIVE_NAME} still holds the previous key. "
            "Treat the old key as active and check the vault"
        )
    if old.kid not in {k.kid for k in decode_retired(read(RETIRED_NAME))}:
        raise KeyRotationError(f"the retired key did not persist in {RETIRED_NAME}")

    return RotationReport(
        new_kid=new.kid,
        old_kid=old.kid,
        retire_after=retire_after,
        overlap_seconds=window,
        pruned_kids=pruned,
        kept_kids=tuple(k.kid for k in kept),
    )


__all__ = [
    "ACTIVE_NAME",
    "KeyRotationError",
    "PROVIDER_KIND",
    "RETIRED_NAME",
    "RetiredKey",
    "RotationReport",
    "decode_retired",
    "encode_retired",
    "longest_session_lifetime",
    "rotate_signing_key",
]
