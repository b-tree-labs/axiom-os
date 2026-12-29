# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0
#
# Ported from SoilMetrix, Inc (dba Aiterra.ag) by Benjamin Booth, CEO.

"""ES256 signing keys + JWKS for webauth session tokens (ADR-085).

Why asymmetric, and why *not* the vega identity key: an Axiom node that issues
tokens third parties verify (MCP clients, resource servers) must sign with a key
whose *private* half never leaves the issuer. HS256 fails this — every verifier
would hold the forging secret. So webauth signs with **ES256 (ECDSA P-256)** and
publishes only the public half as a JWK Set. It is deliberately a *separate* key
from the node's Ed25519 vega identity (ADR-022): reusing that key would couple
OAuth ``kid`` rotation to federation-identity rotation, and EdDSA is not
universally verifiable by third-party JOSE stacks.

Keys carry a ``kid`` equal to their RFC 7638 JWK thumbprint, so rotation is a
matter of adding a new active key while retired keys stay in the JWKS for
verification until their tokens age out (overlap validity, ADR-080). Private
keys load from the Axiom secrets provider; a dev/test process mints an ephemeral
key so ``import axiom.webauth`` stays side-effect-free and no key is required to
run tests.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import threading
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from axiom.setup.secrets import get_secret

_ALG = "ES256"
_CRV = "P-256"
_KTY = "EC"
#: P-256 field elements are 32 bytes; JWK x/y are the fixed-width big-endian
#: coordinates, base64url-encoded (RFC 7518 §6.2.1.2).
_COORD_BYTES = 32

_DEV_ENVIRONMENTS = {"development", "test"}

_log = logging.getLogger(__name__)

#: How often, in seconds, a serving process asks the vault whether the key pair
#: changed. The question reads the credential index (names and fingerprints),
#: never a key, so it is cheap; a rotation reaches every process within this.
RECHECK_ENV = "WEBAUTH_KEY_RECHECK_SECONDS"
_DEFAULT_RECHECK_SECONDS = 30.0


def _b64u(raw: bytes) -> str:
    """base64url without padding, per RFC 7515 §2 / JOSE convention."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _thumbprint(x: str, y: str) -> str:
    """RFC 7638 JWK thumbprint for an EC key.

    The required members for ``kty=EC`` are ``crv``, ``kty``, ``x``, ``y`` in
    lexicographic order with no whitespace; SHA-256, base64url, no padding.
    """
    canonical = json.dumps(
        {"crv": _CRV, "kty": _KTY, "x": x, "y": y},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    return _b64u(hashlib.sha256(canonical).digest())


class SigningKey:
    """An ES256 signing key with its RFC 7638 ``kid`` and public JWK."""

    def __init__(
        self,
        private_key: ec.EllipticCurvePrivateKey,
        alg: str = _ALG,
        kid: str | None = None,
    ) -> None:
        if not isinstance(private_key, ec.EllipticCurvePrivateKey):
            raise TypeError("SigningKey requires an EC private key (P-256 / ES256).")
        self._private = private_key
        self.alg = alg
        nums = private_key.public_key().public_numbers()
        self._x = _b64u(nums.x.to_bytes(_COORD_BYTES, "big"))
        self._y = _b64u(nums.y.to_bytes(_COORD_BYTES, "big"))
        #: kid defaults to the key's own thumbprint (stable, collision-resistant).
        self.kid = kid or _thumbprint(self._x, self._y)

    @classmethod
    def generate(cls, alg: str = _ALG) -> SigningKey:
        return cls(ec.generate_private_key(ec.SECP256R1()), alg)

    @classmethod
    def from_pem(
        cls, pem: str | bytes, alg: str = _ALG, kid: str | None = None
    ) -> SigningKey:
        if isinstance(pem, str):
            pem = pem.encode("utf-8")
        return cls(serialization.load_pem_private_key(pem, password=None), alg, kid)

    def to_pem(self) -> str:
        return self._private.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("ascii")

    def public_jwk(self) -> dict:
        """Public JWK — safe to publish; never carries the private scalar ``d``."""
        return {
            "kty": _KTY,
            "crv": _CRV,
            "x": self._x,
            "y": self._y,
            "use": "sig",
            "alg": self.alg,
            "kid": self.kid,
        }

    @property
    def signing_key(self) -> ec.EllipticCurvePrivateKey:
        """The private key object PyJWT signs with."""
        return self._private

    @property
    def verifying_key(self) -> ec.EllipticCurvePublicKey:
        """The public key object PyJWT verifies with."""
        return self._private.public_key()


class KeyStore:
    """The active signing key plus any retired (verify-only) keys.

    Rotation adds a new active key; the old key stays in the store, and thus in
    the JWKS, so tokens it signed keep verifying. A retired key may carry a
    retire-after time (epoch seconds): past it, the key verifies nothing and
    leaves the JWKS, even in a process that has not reloaded since.
    """

    def __init__(
        self,
        keys: list[SigningKey],
        active_kid: str,
        retire_after: dict[str, float] | None = None,
    ) -> None:
        self._keys = {k.kid: k for k in keys}
        if active_kid not in self._keys:
            raise ValueError(f"active_kid {active_kid!r} is not among the provided keys")
        self._active = active_kid
        self._retire_after = {
            kid: when for kid, when in (retire_after or {}).items() if kid != active_kid
        }

    def _live(self, kid: str) -> bool:
        when = self._retire_after.get(kid)
        return when is None or when > _now()

    @property
    def active(self) -> SigningKey:
        return self._keys[self._active]

    def get(self, kid: str | None) -> SigningKey | None:
        if kid is None or kid not in self._keys or not self._live(kid):
            return None
        return self._keys[kid]

    def jwks(self) -> dict:
        """RFC 7517 JWK Set of every live public key, served at the JWKS endpoint."""
        return {"keys": [k.public_jwk() for kid, k in self._keys.items() if self._live(kid)]}


def _now() -> float:
    """Wall-clock seconds. A seam, so retire-after times are testable."""
    return time.time()


def _vault_store():
    """This machine's vault, as ``axi vault`` opens it."""
    from axiom.extensions.builtins.secrets.foreign.store import ForeignCredentialStore
    from axiom.infra.paths import get_user_state_dir

    return ForeignCredentialStore(get_user_state_dir())


def _vault_read(store, name: str) -> str | None:
    if not store.exists(name):
        return None
    with store.get(name) as secret:
        return secret.as_str()


def _vault_version(store) -> tuple | None:
    """What the vault says about the pair, without opening either value.

    The credential index carries a fingerprint and an update time per entry, so
    a change to either key shows here. ``None`` when the vault holds no key.
    """
    from .rotation import ACTIVE_NAME, RETIRED_NAME

    version = []
    for name in (ACTIVE_NAME, RETIRED_NAME):
        try:
            meta = store.metadata(name)
        except KeyError:
            meta = {}
        version.append((meta.get("fingerprint"), meta.get("updated_at")))
    return tuple(version) if version[0] != (None, None) else None


def _store_from(active_pem: str, retired_text: str | None) -> KeyStore:
    from .rotation import decode_retired

    active = SigningKey.from_pem(active_pem)
    keys = [active]
    retire_after: dict[str, float] = {}
    for r in decode_retired(retired_text):
        keys.append(SigningKey.from_pem(r.pem))
        if r.retire_after is not None:
            retire_after[r.kid] = r.retire_after
    return KeyStore(keys, active.kid, retire_after)


def _load_from_vault(store) -> tuple[KeyStore | None, tuple | None]:
    """The key store the vault holds, and the version it was read at."""
    from .rotation import ACTIVE_NAME, RETIRED_NAME

    version = _vault_version(store)
    if version is None:
        return None, None
    pem = _vault_read(store, ACTIVE_NAME)
    if not pem:
        return None, None
    return _store_from(pem, _vault_read(store, RETIRED_NAME)), version


def _load() -> tuple[KeyStore, tuple | None]:
    """The key store and, when it came from the vault, the version it was read at."""
    from .rotation import ACTIVE_NAME

    environment = os.getenv("ENVIRONMENT", "development")
    deployed = environment not in _DEV_ENVIRONMENTS
    pinned = os.getenv("WEBAUTH_SIGNING_KEY")

    vault = None
    vault_error: Exception | None = None
    try:
        vault = _vault_store()
        from_vault, version = (None, None) if pinned else _load_from_vault(vault)
    except Exception as exc:  # noqa: BLE001 - any backend failure is "unreachable"
        from_vault, version, vault_error = None, None, exc

    if pinned:
        # An env value wins, as it always has. Say so when the vault also holds
        # the key: a rotation there would never reach this process.
        try:
            shadowed = vault is not None and vault.exists(ACTIVE_NAME)
        except Exception:  # noqa: BLE001
            shadowed = False
        if shadowed:
            _log.warning(
                "WEBAUTH_SIGNING_KEY is set in the environment and shadows %s in the vault: "
                "a rotation in the vault will not reach this process. Remove it from the "
                "environment so the vault is the only source.",
                ACTIVE_NAME,
            )
        retired = os.getenv("WEBAUTH_RETIRED_KEYS") or get_secret("WEBAUTH_RETIRED_KEYS")
        return _store_from(pinned, retired), None

    if from_vault is not None:
        return from_vault, version

    if vault_error is not None and deployed:
        raise RuntimeError(
            f"the vault could not be read for {ACTIVE_NAME} "
            f"({type(vault_error).__name__}) and ENVIRONMENT={environment!r} is deployed; "
            "refusing to start without the node's signing key."
        )

    legacy = get_secret("WEBAUTH_SIGNING_KEY")
    if legacy:
        return _store_from(legacy, get_secret("WEBAUTH_RETIRED_KEYS")), None

    if not deployed:
        active = SigningKey.generate()
        return KeyStore([active], active.kid), None

    raise RuntimeError(
        "WEBAUTH_SIGNING_KEY must be set in deployed environments "
        f"(ENVIRONMENT={environment!r}): store it in the vault as {ACTIVE_NAME}; "
        "refusing to sign with an ephemeral key."
    )


def load_key_store() -> KeyStore:
    """Build the process key store from the vault (or env, or dev-ephemeral).

    Resolution: ``WEBAUTH_SIGNING_KEY`` (a PKCS8 PEM) in the environment pins
    the key, with optional ``WEBAUTH_RETIRED_KEYS``; otherwise the vault's
    ``webauth-signing-key`` and ``webauth-retired-keys`` (see ``rotation.py``);
    otherwise the legacy secrets provider. With no configured key, a dev/test
    process mints an ephemeral key; any other ``ENVIRONMENT`` fail-closes,
    including when the vault cannot be read, rather than silently signing with
    a key that dies on the next replica or restart.
    """
    return _load()[0]


_store: KeyStore | None = None
_version: tuple | None = None
_checked_at: float = 0.0
_lock = threading.Lock()


def _recheck_seconds() -> float:
    try:
        return max(0.0, float(os.getenv(RECHECK_ENV, _DEFAULT_RECHECK_SECONDS)))
    except ValueError:
        return _DEFAULT_RECHECK_SECONDS


def get_key_store() -> KeyStore:
    """The process key store: built on first use, refreshed when the vault changes.

    A process that loaded its keys from the vault asks the vault, at most every
    ``WEBAUTH_KEY_RECHECK_SECONDS``, whether the pair changed, and reloads when
    it did. So a rotation reaches a running process without a restart: new
    tokens are signed with the new key while sessions signed by the old one
    verify until its retire-after time. A vault that cannot be read during a
    refresh leaves the keys already loaded in place and is logged; only start-up
    fails closed.
    """
    global _store, _version, _checked_at
    with _lock:
        if _store is None:
            _store, _version = _load()
            _checked_at = time.monotonic()
            return _store
        if _version is None:
            return _store  # pinned by env, or not from the vault: nothing to watch
        now = time.monotonic()
        if now - _checked_at < _recheck_seconds():
            return _store
        _checked_at = now
        try:
            vault = _vault_store()
            version = _vault_version(vault)
            if version is not None and version != _version:
                fresh, fresh_version = _load_from_vault(vault)
                if fresh is not None:
                    _store, _version = fresh, fresh_version
                    _log.info("web sign-in keys reloaded from the vault (active kid %s)", fresh.active.kid)
        except Exception as exc:  # noqa: BLE001 - serve with what we have
            _log.warning(
                "could not read the vault to refresh the web sign-in keys (%s); "
                "keeping the keys already loaded",
                type(exc).__name__,
            )
        return _store


def reset_key_store_for_tests() -> None:
    """Drop the cached key store (test isolation for rotation/env scenarios)."""
    global _store, _version, _checked_at
    with _lock:
        _store, _version, _checked_at = None, None, 0.0
