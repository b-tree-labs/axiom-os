# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0

"""The uniform AuthzHook adapter (RATIONALIZE-3).

The composed app (``compose_app``) already has the fail-closed contract:
``MountSpec.requires_authz=True`` is the default, and a mount that requires
authz is *refused* unless a ``MiddlewareConfig.authz`` hook is wired. What was
missing was the hook itself — nothing turned that seam into a real decision.

This module is that adapter. It bridges the HTTP request to the governance
``decide`` engine (``axiom.extensions.builtins.authz.decide``) so that EVERY
integration mounted on the composed app — LLM/gateway, RAG, ingestion push,
MCP-over-HTTP, callbacks — is gated uniformly with zero per-integration code.
Each just declares ``requires_authz=True``.

The core (:func:`build_authz_hook`) is pure: the principal resolver, the
decide function, and the envelope builder are injected. :func:`maybe_default_authz_hook`
wires the real engine and a token registry from the environment, and returns
``None`` when there is nothing safe to wire (so ``compose_app`` stays
fail-closed rather than serving auth-required routes unprotected).

The hook NEVER raises (the middleware calls it inline): every failure is a
fail-closed ``AuthzDecision(allow=False, ...)``.
"""

from __future__ import annotations

import logging
import os
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from axiom.governance import (
    ActionEnvelope,
    ActionIntent,
    CapabilityToken,
    Classification,
    IntentPattern,
    NextAction,
    ProvenanceRef,
    ResourcePattern,
    ResourceRef,
    Verdict,
)
from axiom.vega.identity.principal import Principal
from axiom.webauth.api_keys import TOKEN_PREFIX

from .actor import ActorResolver, build_actor_resolver, slug
from .middleware import AuthzDecision, AuthzHook

_LOGGER = logging.getLogger("axi.serve")

# HTTP method → governance verb. The mount identity lives in the *resource*
# (so a single ``http.*`` rule can cover every mount, and production rules
# scope by ``resource_pattern``), not in the intent primitive.
_METHOD_VERB = {
    "GET": "read",
    "HEAD": "read",
    "OPTIONS": "read",
    "POST": "invoke",
    "PUT": "invoke",
    "PATCH": "invoke",
    "DELETE": "invoke",
}

#: Issuer named on the per-request capability the default envelope carries.
HTTP_ISSUER = "@gate:requests"

@dataclass(frozen=True)
class ResolvedCredential:
    """A resolved bearer credential: the principal plus its granted scopes.

    Returned by the resolver for *issued* API keys (``gate.issue``). Empty
    scopes never occur on the issued-key path (issuance requires ≥1 scope);
    legacy env-registry tokens resolve to a bare :class:`Principal` instead,
    which the hook treats as unscoped — exactly the pre-#607 behavior.
    """

    principal: Principal
    scopes: tuple[str, ...] = ()
    credential_id: str | None = None
    claims: Mapping[str, Any] = field(default_factory=dict)
    """Verified claims behind the credential (a webauth session's, an API key's
    identity). What the actor resolver reads — never client-supplied headers."""
    posture: str = "service"
    """ADR-077 posture the credential proves: ``service`` for keys, ``attested``
    for a password session, ``sso`` for an IdP-backed one."""


PrincipalResolver = Callable[[object], "Principal | ResolvedCredential | None"]
DecideFn = Callable[[ActionEnvelope], Verdict]
EnvelopeBuilder = Callable[[object, Principal], ActionEnvelope]


# ---------------------------------------------------------------------------
# Scope grammar — `<mount>[:<verb>]`
# ---------------------------------------------------------------------------

#: Scope verbs. `read`, `invoke` and `access` are derived from the HTTP
#: method; `govern` is NOT, and that is the point of it (ADR-151 §2).
#:
#: POST is `invoke` whether it writes a document or grants somebody a role,
#: so governing cannot be read off the request. A mount DECLARES which of
#: its routes govern, and until it does, its governing routes are
#: indistinguishable from its writing ones and `admin` cannot be enforced
#: for it.
_SCOPE_VERBS = frozenset({"read", "invoke", "govern", "access", "*"})
_SCOPE_MOUNT_RE = re.compile(r"^[A-Za-z0-9_\-\.]+$")


def parse_scope(scope: str) -> tuple[IntentPattern, ResourcePattern]:
    """Parse ``<mount>[:<verb>]`` into capability patterns.

    ``mount`` is the owning extension of a composed-app mount (``llm``,
    ``rag``, …) or ``*`` for all mounts; ``verb`` is one of ``read`` /
    ``invoke`` / ``govern`` / ``access`` / ``*`` (default ``*``). Raises
    ``ValueError`` on anything else — malformed scopes must never widen
    access.

    ``*`` keeps its meaning and therefore keeps granting everything,
    governance included, which is why only ``owner`` holds it.
    """
    raw = (scope or "").strip()
    mount, sep, verb = raw.partition(":")
    mount = mount.strip()
    verb = verb.strip() if sep else "*"
    if not mount or (mount != "*" and not _SCOPE_MOUNT_RE.match(mount)):
        raise ValueError(f"invalid scope mount: {scope!r}")
    if verb not in _SCOPE_VERBS:
        raise ValueError(
            f"invalid scope verb {verb!r} in {scope!r} "
            f"(expected one of {sorted(_SCOPE_VERBS)})")
    intent = IntentPattern("http.*" if verb == "*" else f"http.{verb}")
    resource = ResourcePattern(
        "extension://*" if mount == "*" else f"extension://{mount}/*")
    return intent, resource


def _covering_scope(
    scopes: tuple[str, ...],
    intent: ActionIntent,
    resource: ResourceRef,
) -> tuple[IntentPattern, ResourcePattern] | None:
    """The first scope covering (intent, resource), or ``None`` (deny).

    A malformed stored scope grants nothing (fail-closed) — it can only have
    entered the file by hand-editing, since issuance validates the grammar.
    """
    for scope in scopes:
        try:
            patterns = parse_scope(scope)
        except ValueError:
            continue
        if patterns[0].matches(intent) and patterns[1].matches(resource):
            return patterns
    return None


def _covering_scope_by_alias(
    request: object,
    scopes: tuple[str, ...],
    envelope: ActionEnvelope,
) -> tuple[IntentPattern, ResourcePattern] | None:
    """A scope that names one of the mount's former names (``scope_aliases``).

    The resource is re-addressed under the former name and checked with the
    same rule, so the verb must still match and the path is the same path. The
    capability that rides the envelope is the matched pattern rewritten to the
    current name, so the engine and the receipts see the mount as it is now.
    """
    state = getattr(request, "state", None)
    spec = getattr(state, "mount_spec", None)
    mount = getattr(state, "mount_extension", None)
    aliases = tuple(getattr(spec, "scope_aliases", ()) or ())
    if not mount or not aliases:
        return None
    current = f"extension://{mount}"
    uri = str(envelope.resource.value if hasattr(envelope.resource, "value") else envelope.resource)
    if not uri.startswith(current):
        return None
    for alias in aliases:
        aliased = ResourceRef.parse(f"extension://{alias}{uri[len(current):]}")
        patterns = _covering_scope(scopes, envelope.intent, aliased)
        if patterns is not None:
            return patterns[0], ResourcePattern(f"{current}/*")
    return None


def _covering_scope_by_owner(
    request: object,
    scopes: tuple[str, ...],
    envelope: ActionEnvelope,
) -> tuple[IntentPattern, ResourcePattern] | None:
    """A scope naming the extension that declared this path inside the mount (#1777).

    ``kind = "api"`` routes are mounted inside the web app's ``/api/v1``, so the
    request is addressed ``extension://webapp/...`` and a key scoped to the
    extension that declared the route could never cover it. The mount names the
    paths other extensions own (``MountSpec.owners``); for one of those the
    resource is re-addressed under its owner and checked with the same rule, so
    the verb must still match and no other path is reached. The envelope keeps
    its resource, so the engine decides on the same address as before; the
    capability narrows to the owned subpath of the mount.
    """
    state = getattr(request, "state", None)
    spec = getattr(state, "mount_spec", None)
    mount = getattr(state, "mount_extension", None)
    owner_of = getattr(spec, "owner_of", None)
    path = getattr(getattr(request, "url", None), "path", "") or ""
    if not mount or not callable(owner_of) or not path:
        return None
    owned = owner_of(path)
    if not owned:
        return None
    owned_path, owner = owned
    if str(envelope.resource) != f"extension://{mount}{path}":
        return None  # addressed some other way: only the mount's own name covers it
    patterns = _covering_scope(scopes, envelope.intent,
                               ResourceRef.parse(f"extension://{owner}{path}"))
    if patterns is None:
        return None
    covered = owned_path if path == owned_path else owned_path.rstrip("/") + "/*"
    return patterns[0], ResourcePattern(f"extension://{mount}{covered}")


def _scoped_capability(
    subject: Principal,
    patterns: tuple[IntentPattern, ResourcePattern],
    credential_id: str | None,
) -> CapabilityToken:
    """A capability narrowed to the granted scope for this one decision.

    GUARD's capability floor (decide() step 1b) then sees least privilege —
    and every receipt records the scoped capability id instead of a wildcard.
    """
    now = datetime.now(UTC)
    return CapabilityToken(
        id=f"apikey-{credential_id or uuid.uuid4().hex}",
        issuer=_principal_from_handle("@gate:apikeys"),
        subject=subject,
        intent_pattern=patterns[0],
        resource_pattern=patterns[1],
        classification_ceiling=Classification.INTERNAL,
        not_before=now - timedelta(seconds=1),
        not_after=now + timedelta(minutes=5),
        delegation_depth=0,
        parent_capability=None,
        signature=b"\x00" * 64,
    )


def _handle_of(principal: object) -> str:
    """The ADR-020 handle for a resolved principal, or ``""``.

    Defensive: an identity provider that returns something unexpected must
    yield NO identity rather than a wrong one, since the value becomes the key
    a conversation is filed under.
    """
    for attribute in ("handle", "id", "name"):
        value = getattr(principal, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def default_envelope_builder(request: object, principal: Principal) -> ActionEnvelope:
    """Build an :class:`ActionEnvelope` describing this HTTP request.

    Intent is ``http.<verb>`` (verb from the method); the owning mount and
    path are carried in the resource URI ``extension://<mount><path>`` so a
    single ``http.*`` rule covers all mounts while production rules can still
    scope by resource.

    One verb is **not** read off the method. A mount may declare which of its
    paths govern (``MountSpec.governs``, ADR-151 §2), and a request to one of
    those is ``http.govern`` whatever method it arrives by — the method knows
    the shape of a call and nothing about what the call means.

    The capability covers this request's intent on this request's resource
    and nothing else. An issued API key narrows it to the key's scope in
    :func:`build_authz_hook`.
    """
    state = getattr(request, "state", None)
    mount = getattr(state, "mount_extension", None) or "http"
    method = (getattr(request, "method", "") or "").upper()
    verb = _METHOD_VERB.get(method, "access")
    path = getattr(getattr(request, "url", None), "path", "") or "/"
    spec = getattr(state, "mount_spec", None)
    governs_path = getattr(spec, "governs_path", None)
    reads_path = getattr(spec, "reads_path", None)
    if callable(governs_path) and governs_path(path):
        verb = "govern"
    elif verb == "invoke" and callable(reads_path) and reads_path(path):
        verb = "read"  # a query sent as POST; the mount declared it a read
    intent = ActionIntent(f"http.{verb}")
    resource = ResourceRef.parse(f"extension://{mount}{path}")
    return ActionEnvelope(
        actor=principal,
        capability=CapabilityToken.for_call(
            issuer=_principal_from_handle(HTTP_ISSUER),
            subject=principal,
            intent=intent,
            resource=resource,
            classification=Classification.INTERNAL,
        ),
        classification=Classification.INTERNAL,
        context_fragment_id=f"extension://{mount}",
        provenance_parent=ProvenanceRef.synthetic(f"http:{path}"),
        federation_origin=None,
        intent=intent,
        resource=resource,
        deadline=None,
        dedup_key=f"http-{uuid.uuid4().hex}",
    )


#: The deny code for a credential that was not accepted at all (missing,
#: unknown, removed or revoked), as distinct from one that was accepted and is
#: not allowed this request. The status stays 403; the code tells them apart.
INVALID_CREDENTIAL = "invalid_credential"


def build_authz_hook(
    *,
    resolve_principal: PrincipalResolver,
    decide_fn: DecideFn,
    build_envelope: EnvelopeBuilder = default_envelope_builder,
    resolve_actor_context: ActorResolver | None = None,
) -> AuthzHook:
    """Build an :data:`AuthzHook` from injected seams. Pure + testable.

    Flow per request: resolve principal → (fail-closed if none) → build
    envelope → enforce credential scopes (issued API keys) → ``decide`` →
    allow iff the verdict says PROCEED. Any exception is swallowed into a
    fail-closed deny so the middleware never sees a raise.

    Scope enforcement is deterministic and engine-independent: when the
    resolved credential carries scopes and none covers the request's
    (intent, resource), the hook denies *before* consulting ``decide`` — so
    a permissive or absent engine (dev mode) can never widen an issued key
    beyond its grant. When a scope does cover the request, the envelope's
    capability is narrowed to that scope so GUARD's capability floor and the
    receipt trail see least privilege rather than a wildcard.

    ``resolve_actor_context`` (ADR-084 × ADR-103) turns the credential's
    verified claims into the ``ActorContext`` + ``SubjectContext`` that ride
    the envelope — roles, tenant, assurance, groups as contextual tuples — so
    ``decide()`` finally sees who is acting. Defaults to claims-only
    resolution; ``maybe_default_authz_hook`` wires the directory seam from
    the environment. It never raises; failure resolves to an actor with no
    roles.
    """
    actor_resolver = resolve_actor_context or build_actor_resolver()

    def hook(request: object) -> AuthzDecision:
        try:
            resolved = resolve_principal(request)
        except Exception as exc:  # noqa: BLE001 — resolution failure = deny
            _LOGGER.warning("authz principal resolution failed: %s", exc)
            return AuthzDecision(allow=False, reason="credential resolution failed",
                                 code=INVALID_CREDENTIAL)
        if resolved is None:
            return AuthzDecision(allow=False, reason="no valid credential",
                                 code=INVALID_CREDENTIAL)
        if isinstance(resolved, ResolvedCredential):
            principal, scopes = resolved.principal, resolved.scopes
            credential_id, credential = resolved.credential_id, resolved
        else:
            principal, scopes, credential_id, credential = resolved, (), None, None
        actor = None
        try:
            envelope = build_envelope(request, principal)
            if scopes:
                patterns = _covering_scope(scopes, envelope.intent,
                                           envelope.resource)
                if patterns is None:
                    patterns = _covering_scope_by_alias(request, scopes, envelope)
                if patterns is None:
                    patterns = _covering_scope_by_owner(request, scopes, envelope)
                if patterns is None:
                    return AuthzDecision(
                        allow=False,
                        reason="credential scopes do not cover this resource")
                envelope = replace(
                    envelope,
                    capability=_scoped_capability(principal, patterns,
                                                  credential_id))
            actor, subject = actor_resolver(request, principal, credential)
            envelope = replace(envelope, actor_context=actor, subject=subject)
            verdict = decide_fn(envelope)
        except Exception as exc:  # noqa: BLE001 — engine failure = fail-closed
            _LOGGER.warning("authz decide failed: %s", exc)
            return AuthzDecision(allow=False, reason=f"authz error: {exc}")
        # Attach the resolved principal + actor for downstream handlers.
        state = getattr(request, "state", None)
        if state is not None:
            state.principal = principal
            state.actor = actor
        if verdict.next_action_for_caller is NextAction.PROCEED:
            # The site this credential is bound to, from the verified
            # credential only: it holds a tenant's reads to its own site.
            site = resolved.claims.get("site") if isinstance(resolved, ResolvedCredential) else None
            every_site = _reads_every_site(resolved)
            site = _session_site(resolved, site, every_site)
            return AuthzDecision(allow=True, principal=_handle_of(principal),
                                 site=str(site) if site else None,
                                 every_site=every_site,
                                 unsited_key=_is_unsited_key(resolved, site, every_site),
                                 credential_id=str(credential_id) if credential_id else None)
        return AuthzDecision(allow=False, reason=verdict.reason)

    return hook


#: The owner's grant (ADR-151 ``owner`` bundle): the one scope that reads every
#: site on a node whatever site the credential was minted at. ``*:read`` is a
#: viewer's grant on every MOUNT of its own site, not on every site.
EVERY_SITE_SCOPE = "*"


def _reads_every_site(resolved: object) -> bool:
    """Whether a verified credential holds the owner's every-site grant.

    From its issued scopes, or for a session from the roles its verified claims
    carry, resolved through the gate's role bundles. Never from the request.
    """
    if not isinstance(resolved, ResolvedCredential):
        return False
    scopes = set(resolved.scopes)
    roles = resolved.claims.get("roles") if resolved.claims else None
    if roles and not scopes:
        try:
            from axiom.extensions.builtins.webgate.role_bundles import default_bundle_registry

            if isinstance(roles, str):
                roles = [roles]
            scopes = set(default_bundle_registry().resolve(roles))
        except Exception:  # noqa: BLE001 - an unreadable registry grants nothing
            return False
    return EVERY_SITE_SCOPE in scopes


def _session_site(resolved: object, site: object, every_site: bool) -> object:
    """A signed-in person's site: their account's, else this node's home site.

    An account with no site belongs to the node's own site (``User.site``: "None = the
    node's default site"). Left empty, the session reached every read as an operator
    would, and a person's chat question read every tenant on the node (2026-12-09).
    Keys are not sessions: one with no site is refused (``_is_unsited_key``). The
    owner's grant still reads across sites, whatever this says.
    """
    if site or every_site or not isinstance(resolved, ResolvedCredential):
        return site
    if resolved.posture == "service" or (resolved.claims or {}).get("key_id"):
        return site
    from axiom.infra.site_authority import home_site

    return home_site() or site


def _is_unsited_key(resolved: object, site: object, every_site: bool) -> bool:
    """Whether a verified credential is an issued API key that carries no site.

    Such a key reads no site's data. Sessions are not keys: a signed-in person's
    site comes from their account, and is decided there.
    """
    if every_site or site or not isinstance(resolved, ResolvedCredential):
        return False
    return resolved.posture == "service" and bool((resolved.claims or {}).get("key_id"))


def _bearer_token(request: object) -> str | None:
    headers = getattr(request, "headers", {}) or {}
    # Starlette headers are case-insensitive; a plain dict in tests is not, so
    # try both spellings.
    raw = headers.get("authorization") or headers.get("Authorization")
    if not raw:
        return None
    parts = raw.split(None, 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def _principal_from_handle(handle: str) -> Principal:
    import hashlib

    if not handle.startswith("@"):
        handle = f"@{handle}"
    return Principal(handle=handle,
                     public_bytes=hashlib.sha256(handle.encode("utf-8")).digest())


SESSION_CONTEXT_ENV = "AXIOM_GATE_PRINCIPAL_CONTEXT"
"""The ``:context`` half of a session principal's ``@name:context`` handle —
the site/tenant a browser login belongs to. Default ``gate``."""


def session_handle(sub: str, context: str | None = None) -> str:
    """The ADR-020 handle a browser session acts as: ``@<slug(sub)>:<slug(context)>``.

    One derivation for every layer that reads the gate session. The chat API
    used the raw ``sub`` (an email) as the principal, the tool authority turned
    it into ``@name@domain``, and every tool call on a node with a site policy
    was denied as an undecidable handle.
    """
    ctx = context if context is not None else (os.environ.get(SESSION_CONTEXT_ENV, "gate") or "gate")
    return f"@{slug(str(sub))}:{slug(ctx)}"


def _session_issuer(request: object) -> str | None:
    override = os.getenv("AXIOM_GATE_ISSUER") or os.getenv("OAUTH_ISSUER")
    if override:
        return override.rstrip("/")
    base = getattr(request, "base_url", None)
    return str(base).rstrip("/") if base else None


def build_session_resolver(*, context: str = "gate",
                           issuer: str | None = None) -> PrincipalResolver:
    """Resolve the gate's ``webauth`` session cookie to a principal.

    The cookie is the ES256 session the ``webgate`` login (password or OIDC)
    minted on this node; verification is by signature + ``type=session``, so an
    access/refresh token cannot stand in. The principal handle is
    ``@<slug(sub)>:<context>`` and the credential carries the session's verified
    claims (``sub``, ``email``, ``roles``, ``idp``) plus a posture of ``sso``
    when an IdP backed the login, else ``attested``. No cookie → ``None``, so
    a chained bearer resolver gets its turn.
    """
    from axiom.webauth import session_from_cookies

    def resolve(request: object) -> ResolvedCredential | None:
        cookies = getattr(request, "cookies", None) or {}
        if not cookies:
            return None
        claims = session_from_cookies(cookies, issuer=issuer or _session_issuer(request))
        if not claims or not claims.get("sub"):
            return None
        handle = session_handle(str(claims["sub"]), context)
        return ResolvedCredential(
            principal=_principal_from_handle(handle),
            scopes=(),
            credential_id=f"session:{claims['sub']}",
            claims=dict(claims),
            posture="sso" if claims.get("idp") else "attested",
        )

    return resolve


def chain_resolvers(*resolvers: PrincipalResolver) -> PrincipalResolver:
    """First resolver to return a credential wins; all ``None`` → ``None``.

    An exception in any resolver propagates — the hook turns it into a
    fail-closed deny rather than letting a later resolver quietly succeed.
    """

    def resolve(request: object):
        for r in resolvers:
            found = r(request)
            if found is not None:
                return found
        return None

    return resolve


def build_bearer_resolver(
    tokens: dict[str, str],
    *,
    api_keys: object | None = None,
    anonymous_handle: str | None = None,
) -> PrincipalResolver:
    """Resolve a ``Bearer`` token to a principal (or scoped credential).

    Two credential families, routed by shape:

    * **Issued API keys** (``axk_…``, minted by ``gate.issue``): resolved
      through ``api_keys`` — anything with a ``resolve(token) →
      ApiKeyIdentity | None`` shape, typically
      :class:`axiom.webauth.api_keys.JsonFileApiKeyStore`. The prefix routes
      *exclusively* here: an ``axk_`` token never falls back to the env
      registry, and resolves to a :class:`ResolvedCredential` carrying the
      key's scopes (hashed at rest; revocation immediate via hot-reload).
    * **Legacy env-registry tokens**: ``tokens`` maps secret → principal
      handle, untouched migration behavior.

    An unknown token resolves to ``None`` (deny). When no credential is
    presented and ``anonymous_handle`` is set, that handle is returned — a
    *dev-only* convenience for loopback use; leave it ``None`` in production
    so anonymous requests deny.
    """

    def resolve(request: object) -> Principal | ResolvedCredential | None:
        token = _bearer_token(request)
        if token is None:
            if anonymous_handle:
                return _principal_from_handle(anonymous_handle)
            return None
        if token.startswith(TOKEN_PREFIX):
            if api_keys is None:
                return None
            identity = api_keys.resolve(token)
            if identity is None:
                return None
            return ResolvedCredential(
                principal=_principal_from_handle(identity.principal),
                scopes=tuple(identity.scopes),
                credential_id=identity.key_id,
                claims={"sub": identity.principal, "key_id": identity.key_id,
                        "name": identity.name,
                        "site": getattr(identity, "site", None)},
                posture="service",
            )
        handle = tokens.get(token)
        if handle is None:
            return None
        return _principal_from_handle(handle)

    return resolve


def _load_token_registry() -> dict[str, str]:
    """Build the token→handle map from the environment.

    ``AXIOM_HTTP_API_KEYS`` is a comma-separated list of ``token:@handle``
    pairs. The legacy single ``AXIOM_API_KEY`` is honored as a token bound to
    ``@api:local`` so the gateway keeps working through the migration.
    """
    registry: dict[str, str] = {}
    raw = os.environ.get("AXIOM_HTTP_API_KEYS", "")
    for pair in raw.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        token, _, handle = pair.partition(":")
        token, handle = token.strip(), handle.strip()
        if token and handle:
            registry[token] = handle
    legacy = os.environ.get("AXIOM_API_KEY", "").strip()
    if legacy:
        registry.setdefault(legacy, "@api:local")
    return registry


API_KEYS_FILE_ENV = "AXIOM_GATE_API_KEYS_FILE"
"""Where issued API keys live (the file ``gate.issue`` writes)."""


def _load_api_key_store():
    """The issued-keys store from the environment, or ``None``."""
    raw = os.environ.get(API_KEYS_FILE_ENV, "").strip()
    if not raw:
        return None
    from axiom.webauth.api_keys import JsonFileApiKeyStore

    migrate_unsited_keys_to_home_site(raw)
    return JsonFileApiKeyStore(raw)


def migrate_unsited_keys_to_home_site(keys_file: str | os.PathLike) -> list[dict]:
    """At startup, tie every key that carries no site to this node's home site.

    One idempotent migration, run where the rule that a key with no site reads no
    site's data takes effect, so no holder of such a key is refused on their next
    call: their token is unchanged, and it reads the node's own site (``AXIOM_SITE``)
    rather than every site. Nothing to do on a node with no home site, or when
    every key already carries one. Never raises: a key store it cannot rewrite is
    logged and left as it is, and those keys meet the plain refusal instead.
    """
    site = os.environ.get("AXIOM_SITE", "").strip()
    if not site:
        return []
    try:
        from axiom.webauth.api_keys import assign_site_to_unsited_keys

        changed = assign_site_to_unsited_keys(keys_file, site)
    except Exception as exc:  # noqa: BLE001 - a migration must not stop the server
        _LOGGER.warning("could not tie unsited API keys in %s to site %r: %s",
                        keys_file, site, exc)
        return []
    for row in changed:
        _LOGGER.warning("API key %s (%s) carried no site; tied to this node's site %r "
                        "in place (same token)", row["key_id"], row["principal"], site)
    return changed


def maybe_default_authz_hook(*, loopback: bool = False) -> AuthzHook | None:
    """Wire the real authz engine + credential resolvers, or return ``None``.

    Returns ``None`` (so ``compose_app`` stays fail-closed and refuses
    auth-required mounts) when there is nothing safe to wire: no configured
    credentials (neither env-registry tokens nor an issued-keys file) — in
    production, staging, OR a dev serve that is not known to be loopback.

    The dev conveniences — an anonymous dev principal (and the permit-all
    ``DecideContext`` fallback when no engine is wired) — are gated on
    ``loopback=True``: dev mode is the *default* when ``AXIOM_MODE`` is
    unset, so an unset box binding a network interface must never serve
    auth-required mounts anonymously (SRV-022 stays fail-closed). Callers
    that know their bind address pass ``loopback`` accordingly
    (``compose_app(bind_host=...)`` classifies it); unknown means ``False``.
    A dev serve on a network bind with credentials configured wires the real
    resolvers with NO anonymous fallback — bearer required.
    """
    from axiom.governance.mode import current_mode
    from axiom.governance.simple import get_current_actor, setup_extension

    dev = current_mode() == "dev"
    dev_open = dev and loopback
    registry = _load_token_registry()
    api_keys = _load_api_key_store()

    if not dev_open and not registry and api_keys is None:
        _LOGGER.warning(
            "authz seam not wired: no AXIOM_HTTP_API_KEYS / AXIOM_API_KEY / "
            f"{API_KEYS_FILE_ENV} configured and %s — auth-required mounts "
            "will be refused (fail-closed). Configure credentials to enable "
            "the gateway, or bind loopback for the dev convenience.",
            "not in dev mode" if not dev
            else "the bind is not loopback (dev anonymous access is "
                 "loopback-only)")
        return None

    ctx = setup_extension("http", verbs=["read", "invoke", "access"],
                          dev_mode=dev)
    authz_ctx = ctx.authz_ctx

    if authz_ctx is None:
        # No authz extension / DB. Only safe in dev (permit-all fallback):
        # loopback serves anonymously; a network dev bind reaches here only
        # with credentials configured, so authn still gates every request.
        if not dev:
            return None
        decide_fn: DecideFn = lambda env: Verdict.from_decision(  # noqa: E731
            Decision.PERMIT, "dev mode: no authz engine wired",
            f"dev-{uuid.uuid4().hex}")
    else:
        from axiom.extensions.builtins.authz.decide import decide

        decide_fn = lambda env: decide(env, authz_ctx)  # noqa: E731

    anon = get_current_actor(dev_mode=True).handle if dev_open else None
    bearer = build_bearer_resolver(registry, api_keys=api_keys,
                                   anonymous_handle=anon)
    # A browser that logged in at the gate carries its session cookie to the
    # composed app too; honour it ahead of bearer so humans and keys share one
    # decision path. The bearer resolver's dev-anonymous fallback still only
    # applies when neither credential is present.
    session = build_session_resolver(
        context=os.environ.get(SESSION_CONTEXT_ENV, "gate") or "gate")
    from .actor import actor_resolver_from_env

    return build_authz_hook(
        resolve_principal=chain_resolvers(session, bearer),
        decide_fn=decide_fn,
        resolve_actor_context=actor_resolver_from_env(),
    )


# Imported late to avoid widening the module's import surface for the common
# (engine-wired) path.
from axiom.governance import Decision  # noqa: E402

__all__ = [
    "API_KEYS_FILE_ENV",
    "HTTP_ISSUER",
    "SESSION_CONTEXT_ENV",
    "session_handle",
    "ResolvedCredential",
    "build_authz_hook",
    "build_bearer_resolver",
    "build_session_resolver",
    "chain_resolvers",
    "default_envelope_builder",
    "maybe_default_authz_hook",
    "parse_scope",
]
