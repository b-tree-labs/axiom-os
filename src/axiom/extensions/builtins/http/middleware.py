# Copyright (c) 2026 The University of Texas at Austin
# SPDX-License-Identifier: Apache-2.0

"""Shared middleware for the composed HTTP app (spec-serve §5–6).

One place for the cross-cutting behavior every consumer used to
re-implement (or skip): structured request logging, a single error
envelope, and seams for authorization + peer-signature verification.

Middleware order is fixed and documented (SRV-024), outermost first::

    request → [logging] → [error-normalization] → [peer-sig] → [authz] → route

The authz and peer-sig stages are **seams**: they run only when an
injected hook is supplied on :class:`MiddlewareConfig`. ``serve`` has no
hard dependency on the ``authz`` or ``federation`` extensions — the hook
is a plain callable the composing caller provides. The peer-sig call
site is defined here but left as a seam (PRD §7.2); the authz call site
is built now (PRD §7.1).
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

_LOGGER = logging.getLogger("axi.serve")

# Stable machine tokens for the error envelope (spec §6).
_STATUS_CODE_TOKEN = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    422: "bad_request",
    500: "internal",
}


@dataclass(frozen=True)
class AuthzDecision:
    """Result of an :data:`AuthzHook` call.

    ``allow`` gates the request; ``reason`` is surfaced in the error
    envelope on deny. Deliberately minimal — the ``authz`` extension owns
    the richer ``Verdict``; ``serve`` only needs allow/deny + a reason.
    """

    allow: bool
    reason: str = ""
    principal: str = ""
    """The handle the CREDENTIAL resolved to, for a handler that needs to know
    who is calling.

    Carried because the alternative is a handler taking the caller's word for
    it. The chat surface keyed each caller's conversation on an identity read
    out of the REQUEST BODY, which any caller can write, so one user could ask
    for another user's session by naming them. A handler cannot verify an
    identity by itself; it can only be told one that was verified.
    """
    site: str | None = None
    """The site the verified credential is bound to, if any. The middleware
    holds the request's site reads to it for exactly this request
    (:func:`axiom.infra.site_authority.bind_caller_site`)."""
    every_site: bool = False
    """The verified credential holds the owner's grant (scope ``*``), which reads
    every site whatever ``site`` it was minted at. Nothing else widens a
    site-bound credential: the node's home site does not (ADR-203)."""
    unsited_key: bool = False
    """The verified credential is an issued key that carries no site. It reads no
    site's data (``site_authority.UNSITED_KEY_REFUSAL``); a caller with no
    credential at all is not this."""
    code: str = ""
    """A machine-readable reason for a deny, carried as the envelope's
    ``error.code`` (``forbidden`` when empty). ``invalid_credential`` says the
    credential itself was not accepted (unknown, removed or revoked), which a
    sender must handle differently from a refusal of what it sent: every
    request will be refused the same way until the credential is replaced."""
    credential_id: str | None = None
    """The id of the issued key (never its secret) the principal presented, when
    it presented one. A principal may hold several keys; the serving budget
    (ADR-157) meters each key on its own, so it needs to know which one."""


@dataclass(frozen=True)
class PeerVerifyResult:
    """Result of a :data:`PeerSigHook` call (seam).

    ``ok`` gates the request; ``peer`` is the resolved peer identity
    attached to ``request.state.peer`` on success.
    """

    ok: bool
    peer: str | None = None
    reason: str = ""


# Seams — injected callables, mirroring the federation gateway's injected
# signer/verifier discipline.
AuthzHook = Callable[[Request], AuthzDecision]
"""Calls the authz decision (e.g. an adapter over
``axiom.extensions.builtins.authz.decide``). Injected so ``serve`` has no
hard dep on authz."""

PeerSigHook = Callable[[Request], PeerVerifyResult]
"""Calls federation Ed25519 verification on inbound peer requests.
Injected so ``serve`` has no hard dep on federation. SEAM."""


@dataclass
class MiddlewareConfig:
    """Configures the shared middleware chain (spec §5)."""

    request_logging: bool = True  # SRV-020
    error_normalization: bool = True  # SRV-021
    authz: AuthzHook | None = None  # SRV-022 seam; None = off
    peer_sig: PeerSigHook | None = None  # SRV-023 seam; None = off


def _token_for(status_code: int) -> str:
    if status_code in _STATUS_CODE_TOKEN:
        return _STATUS_CODE_TOKEN[status_code]
    if 400 <= status_code < 500:
        return "bad_request"
    return "internal"


def _envelope(
    *,
    status_code: int,
    message: str,
    request: Request,
    code: str | None = None,
    headers: dict[str, str] | None = None,
    detail: dict | None = None,
) -> JSONResponse:
    """Build the one error envelope (spec §6) for every route.

    ``headers`` are the raised exception's own: a ``Retry-After`` or a rate
    budget is part of the answer, and an envelope that drops it turns a polite
    refusal into an invitation to retry at once."""
    extension = getattr(request.state, "mount_extension", None)
    request_id = getattr(request.state, "request_id", None)
    body = {
        "error": {
            "code": code or _token_for(status_code),
            "message": message,
            "request_id": request_id,
            "extension": extension,
        }
    }
    if detail is not None:
        # A structured refusal (a 426 naming what is required and the command
        # that gets there) is for a program to act on. Flattened into
        # `message` it was unreadable, so a sender told to update could not
        # tell that it had been. Kept at the top level, where a bare FastAPI
        # app puts it, so a sender reads it the same from either.
        body["detail"] = detail
    return JSONResponse(status_code=status_code, content=body, headers=headers)


def _resolve_mount(request: Request, specs) -> object | None:
    """Find the registered MountSpec whose prefix matches this request
    path, so the envelope/authz can name the owning extension.

    ``specs`` is a callable returning the current spec list (so the live
    registry is consulted per request without a hard import cycle).
    """
    path = request.url.path
    best = None
    for spec in specs():
        if path == spec.prefix or path.startswith(
            spec.prefix.rstrip("/") + "/"
        ):
            if best is None or len(spec.prefix) > len(best.prefix):
                best = spec
    return best


def requires_credential(mount: object | None, path: str) -> bool:
    """Whether the authz hook decides a request to ``path`` on ``mount``.

    True for an unresolved path (fail closed), for any path on a gated mount
    except the ones it declared public, and False only for a public mount
    (``requires_authz=False``) or a declared public path. The guard test asks
    this same function, so what it proves is what the middleware does.
    """
    if mount is None:
        return True
    gates = getattr(mount, "gates", None)
    if callable(gates):
        return bool(gates(path))
    return bool(getattr(mount, "requires_authz", True))


def install_middleware(
    app: FastAPI,
    config: MiddlewareConfig,
    *,
    specs: Callable[[], list] | None = None,
) -> None:
    """Install the middleware chain on ``app`` in the documented order.

    ``specs`` returns the current MountSpec list (used to resolve the
    owning extension for the envelope + the authz ``requires_authz``
    gate). When ``None``, mount resolution is skipped (the envelope's
    ``extension`` field is then ``None``).
    """
    specs = specs or (lambda: [])

    if config.error_normalization:
        _install_error_handlers(app)

    # Starlette runs middleware in reverse registration order, so the
    # LAST registered is the OUTERMOST. Register inner-to-outer to land
    # the documented outermost-first order:
    #   logging (outermost) → error → peer-sig → authz → route
    if config.authz is not None:
        _install_authz(app, config.authz, specs)
    if config.peer_sig is not None:
        _install_peer_sig(app, config.peer_sig)
    if config.request_logging:
        _install_logging(app, specs)


def _install_logging(app: FastAPI, specs) -> None:
    @app.middleware("http")
    async def _logging(request: Request, call_next):  # SRV-020
        request_id = request.headers.get("x-request-id") or (
            "req_" + uuid.uuid4().hex[:12]
        )
        request.state.request_id = request_id
        mount = _resolve_mount(request, specs)
        if mount is not None:
            request.state.mount_extension = mount.extension
            request.state.mount_spec = mount
        start = time.perf_counter()
        try:
            response = await call_next(request)
        finally:
            latency_ms = (time.perf_counter() - start) * 1000.0
        _LOGGER.info(
            "request",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": request.url.path,
                "status": response.status_code,
                "latency_ms": round(latency_ms, 2),
                "extension": getattr(
                    request.state, "mount_extension", None
                ),
            },
        )
        response.headers["x-request-id"] = request_id
        return response


def _credential_label(request: Request, decision: AuthzDecision) -> str:
    """Which credential a refused request carried, for the log: an issued key's id,
    ``session``, ``bearer`` (some other token), or ``none``. Never a secret (#1709)."""
    if decision.credential_id:
        return str(decision.credential_id)
    raw = request.headers.get("authorization") or ""
    scheme, _, token = raw.partition(" ")
    token = token.strip()
    if scheme.lower() == "bearer" and token:
        if token.startswith("axk_"):
            key_id, sep, _secret = token[len("axk_"):].partition("_")
            if sep and key_id.isalnum():
                return key_id
        return "bearer"
    if request.cookies:
        return "session"
    return "none"


def _install_peer_sig(app: FastAPI, hook: PeerSigHook) -> None:
    @app.middleware("http")
    async def _peer_sig(request: Request, call_next):  # SRV-023 (seam)
        result = hook(request)
        if not result.ok:
            return _envelope(
                status_code=401,
                message=result.reason or "peer signature verification failed",
                request=request,
                code="unauthorized",
            )
        request.state.peer = result.peer
        return await call_next(request)


def _install_authz(app: FastAPI, hook: AuthzHook, specs) -> None:
    @app.middleware("http")
    async def _authz(request: Request, call_next):  # SRV-022
        mount = getattr(request.state, "mount_spec", None) or _resolve_mount(
            request, specs
        )
        # Honor the per-mount opt-out and a gated mount's declared public paths;
        # default-on for unresolved mounts.
        requires = requires_credential(mount, request.url.path)
        if requires:
            decision = hook(request)
            if not decision.allow:
                # One line per refusal, so a node's log shows what it refused and
                # why (#1777). The route and the reason only: never a credential.
                _LOGGER.warning(
                    "request refused: %s %s (mount %s) %s: %s [credential=%s request_id=%s]",
                    request.method, request.url.path,
                    getattr(request.state, "mount_extension", None) or "-",
                    decision.code or "forbidden", decision.reason or "forbidden",
                    _credential_label(request, decision),
                    getattr(request.state, "request_id", None) or "-")
                return _envelope(
                    status_code=403,
                    message=decision.reason or "forbidden",
                    request=request,
                    code=decision.code or "forbidden",
                )
            # Only ever set from a decision that ALLOWED. A handler reading
            # this must be reading a credential that was checked.
            request.state.principal = decision.principal
            request.state.credential_id = decision.credential_id
        # Bound on every request, so nothing is inherited from another, and
        # reset after, so it never outlives the request it belongs to.
        from axiom.infra.site_authority import (
            SCOPE_COOKIE,
            SCOPE_HEADER,
            bind_caller_site,
            bind_selected_sites,
            parse_selection,
            unbind_caller_site,
            unbind_selected_sites,
        )

        token = bind_caller_site(
            decision.site if requires else None,
            every_site=bool(requires and decision.every_site),
            unsited_key=bool(requires and decision.unsited_key),
            principal=decision.principal if requires else None,
        )
        # The scope selector's choice (MVP-15): it narrows every scoped read in
        # this request and can never widen one, so it is read as given.
        chosen = bind_selected_sites(parse_selection(
            request.headers.get(SCOPE_HEADER) or request.cookies.get(SCOPE_COOKIE)))
        # A request the seam checked acts for the principal it verified, in every task
        # and thread-pool call the handler makes, and never for the node's process
        # identity (#2676). A mount that gates itself binds its own person (chat does).
        from axiom.governance.simple import bind_request_actor, unbind_request_actor

        acting = bind_request_actor(decision.principal) if requires else None
        try:
            return await call_next(request)
        finally:
            if acting is not None:
                unbind_request_actor(acting)
            unbind_selected_sites(chosen)
            unbind_caller_site(token)


def _install_error_handlers(app: FastAPI) -> None:  # SRV-021
    @app.exception_handler(StarletteHTTPException)
    async def _http_exc(request: Request, exc: StarletteHTTPException):
        structured = exc.detail if isinstance(exc.detail, dict) else None
        return _envelope(
            status_code=exc.status_code,
            message=str((structured or {}).get("detail") or exc.detail),
            request=request,
            headers=getattr(exc, "headers", None),
            code=str(structured["code"]) if structured and structured.get("code") else None,
            detail=structured,
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_exc(request: Request, exc: RequestValidationError):
        return _envelope(
            status_code=422,
            message="request validation failed",
            request=request,
            code="bad_request",
        )

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        _LOGGER.exception(
            "unhandled error",
            extra={"request_id": getattr(request.state, "request_id", None)},
        )
        return _envelope(
            status_code=500,
            message="internal server error",
            request=request,
            code="internal",
        )


__all__ = [
    "AuthzDecision",
    "AuthzHook",
    "MiddlewareConfig",
    "PeerSigHook",
    "PeerVerifyResult",
    "install_middleware",
    "requires_credential",
]
