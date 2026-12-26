# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Easy onramp for extension authors — the 5-line authz pattern.

The shipped GUARD + KEEP primitives have a low API surface but a high
*ergonomic* cost: an envelope construction site needs a Principal, a
CapabilityToken, a Classification, a ProvenanceRef, a ResourceRef, a
registered ActionIntent, and a dedup_key. Most extension authors don't
want to think about all that.

This module collapses the common case to:

    from axiom.governance.simple import setup_extension

    EXPMAN = setup_extension("expman", verbs=["transition_state",
                                              "create_sample"],
                             dev_mode=True)

    def transition(sample_id: str, to_state: str, actor: str):
        with EXPMAN.action(
            verb="transition_state",
            actor=actor,
            resource=f"extension://expman/sample/{sample_id}",
        ) as act:
            # GUARD has already approved or this block doesn't run.
            # `act.receipt_id` is the audit fragment id.
            ...do the transition...

That's it. No envelope construction, no rule wiring, no manual capability
issuance, no receipt plumbing. Dev mode permits everything with a receipt
trail; production mode swaps in real rules.

Resolution order for the **actor**:

1. The principal bound for this context: ``acting_for(...)`` around a served
   request, or ``set_current_actor(principal)`` from a CLI wrapper.
2. The ``AXIOM_ACTOR`` env var (e.g. ``@user:example-org``), except inside a
   served request, which acts for its own person or nobody.
3. The ``actor`` argument to ``action()`` if a literal string handle.
4. A deterministic per-process fallback ``@dev:<hostname>`` in dev mode.
5. ``AuthnUnavailable`` otherwise.
"""

from __future__ import annotations

import hashlib
import logging
import os
import socket
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterator

from axiom.governance.capability import CapabilityToken
from axiom.governance.classification import Classification
from axiom.governance.envelope import ActionEnvelope
from axiom.governance.intent import (
    ActionIntent,
    IntentPattern,
    register_intent,
)
from axiom.governance.provenance import ProvenanceRef
from axiom.governance.resource import ResourcePattern, ResourceRef
from axiom.governance.verdict import NextAction, Verdict
from axiom.vega.identity.principal import Principal

_log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


class AuthnUnavailable(RuntimeError):
    """Raised when no actor can be resolved for an action."""


class AuthorizationDenied(PermissionError):
    """Raised inside ``action()`` when GUARD denies / asks for proposal.

    The verdict is attached so callers can inspect.
    """

    def __init__(self, verdict: Verdict, message: str = "") -> None:
        super().__init__(message or f"denied: {verdict.reason}")
        self.verdict = verdict


# ---------------------------------------------------------------------------
# Actor resolution
# ---------------------------------------------------------------------------

#: The bound actor. A context variable, not a thread-local: it follows a turn into an
#: asyncio task and into any thread started with a copy of the context
#: (``axiom.infra.trace.carry_trace``, Starlette's thread pool), and two requests on
#: one thread never see each other's binding (#2676).
_ACTOR: ContextVar[Principal | None] = ContextVar("axiom_current_actor", default=None)
#: True inside a served request's scope (see :func:`acting_for`). There the actor is the
#: request's authenticated person or nobody: the process-wide ``AXIOM_ACTOR`` is not
#: consulted, because it would attribute every person's request to one identity.
_SERVED: ContextVar[bool] = ContextVar("axiom_served_request", default=False)


def set_current_actor(principal: Principal) -> None:
    """Bind a Principal as the current actor for this context.

    A CLI wrapper typically calls this once at startup so subsequent
    ``action()`` calls don't need to be passed an actor. A served request uses
    :func:`acting_for` instead, which also clears the binding afterwards.
    """
    _ACTOR.set(principal)


def _as_principal(who: str | Principal | None) -> Principal | None:
    if isinstance(who, Principal):
        return who
    handle = str(who or "").strip()
    return principal_from_handle(handle) if handle else None


def bind_request_actor(who: str | Principal | None):
    """Open a served request's scope acting for ``who``; returns the token to unbind with.

    ``who`` is the request's authenticated principal (a handle or a ``Principal``), or
    None/empty for a request nobody authenticated. Either way the scope never falls back
    to the process identity. Prefer :func:`acting_for`; this pair exists for middleware
    that sets and resets in separate statements.
    """
    return _ACTOR.set(_as_principal(who)), _SERVED.set(True)


def unbind_request_actor(token) -> None:
    """Close the scope :func:`bind_request_actor` opened, restoring what was bound before."""
    actor_token, served_token = token
    _SERVED.reset(served_token)
    _ACTOR.reset(actor_token)


@contextmanager
def acting_for(who: str | Principal | None) -> Iterator[None]:
    """Act for ``who`` for the duration of a served request or turn, then clear it."""
    token = bind_request_actor(who)
    try:
        yield
    finally:
        unbind_request_actor(token)


def request_actor_handle() -> tuple[bool, str | None]:
    """``(in a served request, the bound actor's handle or None)``.

    Outside a served request the first element is False and the caller decides its
    own fallback; inside one, None means nobody authenticated, and nothing stands in.
    """
    if not _SERVED.get():
        return False, None
    p = _ACTOR.get()
    return True, (p.handle if isinstance(p, Principal) else None)


def get_current_actor(*, dev_mode: bool = False) -> Principal:
    """Resolve the current actor per the documented order.

    Inside a served request scope the ``AXIOM_ACTOR`` fallback is skipped: the
    request's own person, or no one.
    """
    p = _ACTOR.get()
    if isinstance(p, Principal):
        return p

    handle = None if _SERVED.get() else os.environ.get("AXIOM_ACTOR")
    if handle:
        return principal_from_handle(handle)

    if dev_mode:
        host = socket.gethostname().split(".")[0] or "localhost"
        return principal_from_handle(f"@dev:{host}")

    raise AuthnUnavailable(
        "no actor resolvable; set AXIOM_ACTOR or call set_current_actor()"
    )


def principal_from_handle(handle: str) -> Principal:
    """Build a Principal from a handle, deriving placeholder public bytes.

    Real production callers will use ``axiom.vega.identity`` to look up
    or mint a keypair-backed Principal. For dev mode, deterministic
    SHA-256 over the handle gives a stable placeholder.

    Public because binding an actor from a handle is something callers outside
    this module genuinely need, and the alternative was worse than a private
    name: ``set_current_actor`` accepts anything, and ``get_current_actor``
    silently ignores whatever is not a ``Principal``. A caller holding a
    ``PrincipalContext`` — which every skill has, and which carries a handle —
    would bind it, read back nothing, and lose attribution with no error. Worse,
    the bad binding also defeats the ``AXIOM_ACTOR`` fallback for everything
    inside its scope, so it does not merely fail to help, it takes something
    away.
    """
    if not handle.startswith("@"):
        handle = f"@{handle}"
    placeholder = hashlib.sha256(handle.encode("utf-8")).digest()
    return Principal(handle=handle, public_bytes=placeholder)


# ---------------------------------------------------------------------------
# Per-extension setup
# ---------------------------------------------------------------------------


@dataclass
class ExtensionAuthnContext:
    """The handle an extension uses to call into GUARD + KEEP.

    Constructed once by ``setup_extension`` and stored on the extension
    module. Every call site uses the ``action()`` context manager.
    """

    extension_name: str
    dev_mode: bool = False
    authz_ctx: object = None
    """Late-bound: a DecideContext from axiom.extensions.builtins.authz."""
    vault_ctx: object = None
    """Late-bound: a VaultContext from axiom.extensions.builtins.vault."""
    default_capability: CapabilityToken | None = None
    """The context's own capability. Time-limited (1h TTL at mint); see
    ``capability_factory`` for why that is safe in a long-lived host."""
    capability_factory: object = None
    """Zero-arg callable re-minting ``default_capability`` through the same
    path that minted it at setup. Without this, a host that outlives the
    token's TTL (the data-platform orchestrator) presents an expired token
    to every action and is floor-denied EXPIRED_CAPABILITY — four nightly
    backups were lost to exactly that before the fleet console surfaced it.
    Renewal applies ONLY to the context's own default: an explicitly passed
    capability is the caller's authority and never silently renews."""
    registered_verbs: list[str] = field(default_factory=list)

    #: Renew when the default token has less than this long to live, so an
    #: action started just before expiry doesn't race the floor check.
    _RENEWAL_MARGIN = timedelta(seconds=60)

    def _fresh_default_capability(self) -> CapabilityToken | None:
        """The context's own capability, re-minted if (nearly) expired.

        Late-binds authority at action time instead of freezing it at
        setup — the runtime twin of the def-time-default rule. The
        factory re-runs the SAME mint path setup used (same subject,
        same scope), so renewal is continuation of the original grant,
        never escalation.
        """
        cap = self.default_capability
        if cap is None:
            return None
        now = datetime.now(timezone.utc)
        if cap.is_valid_at(now + self._RENEWAL_MARGIN):
            return cap
        factory = self.capability_factory
        if factory is None:
            return cap  # nothing to renew with; the floor will judge it
        try:
            renewed = factory()
        except Exception:  # noqa: BLE001 — a broken factory must not mask the deny
            _log.warning(
                "extension %r: capability renewal failed; presenting the "
                "expired token to the floor",
                self.extension_name,
            )
            return cap
        self.default_capability = renewed
        return renewed

    @contextmanager
    def action(
        self,
        *,
        verb: str,
        actor: str | Principal | None = None,
        resource: str,
        classification: Classification = Classification.INTERNAL,
        dedup_key: str | None = None,
        capability: CapabilityToken | None = None,
    ) -> Iterator["_Action"]:
        """Build an envelope, consult GUARD, yield the action handle.

        Raises ``AuthorizationDenied`` on deny / propose; raises
        ``AuthnUnavailable`` if no actor resolvable.
        """
        principal = _resolve_actor_arg(actor, dev_mode=self.dev_mode)
        cap = capability
        if cap is None:
            cap = self._fresh_default_capability()
        if cap is None:
            raise RuntimeError(
                f"extension {self.extension_name!r} has no default "
                "capability; pass one explicitly or use dev_mode=True"
            )
        intent_value = (
            verb if "." in verb else f"{self.extension_name}.{verb}"
        )
        env = ActionEnvelope(
            actor=principal,
            capability=cap,
            classification=classification,
            context_fragment_id=f"extension://{self.extension_name}",
            provenance_parent=ProvenanceRef.synthetic(
                f"{self.extension_name}:{verb}"
            ),
            federation_origin=None,
            intent=ActionIntent(intent_value),
            resource=ResourceRef.parse(resource),
            deadline=None,
            dedup_key=dedup_key or f"{self.extension_name}-{uuid.uuid4().hex}",
        )

        verdict = self._decide(env)
        if verdict.next_action_for_caller is not NextAction.PROCEED:
            raise AuthorizationDenied(verdict)

        yield _Action(envelope=env, verdict=verdict, ctx=self)

    def _decide(self, envelope: ActionEnvelope) -> Verdict:
        """Consult GUARD if wired; in dev mode without GUARD, permit."""
        if self.authz_ctx is not None:
            from axiom.extensions.builtins.authz.decide import decide

            return decide(envelope, self.authz_ctx)
        if self.dev_mode:
            return Verdict.from_decision(
                _DEV_PERMIT_DECISION,
                reason="dev mode: no DecideContext wired",
                receipt_fragment_id=f"dev-{uuid.uuid4().hex}",
            )
        raise RuntimeError(
            f"extension {self.extension_name!r} has no authz_ctx and "
            "is not in dev_mode; wire DecideContext or set dev_mode=True"
        )


@dataclass(frozen=True)
class _Action:
    """The yielded handle inside ``with EXT.action(...) as act:``."""

    envelope: ActionEnvelope
    verdict: Verdict
    ctx: ExtensionAuthnContext

    @property
    def receipt_id(self) -> str:
        return self.verdict.receipt_fragment_id


def _resolve_actor_arg(
    actor: str | Principal | None, *, dev_mode: bool
) -> Principal:
    if isinstance(actor, Principal):
        return actor
    if isinstance(actor, str):
        return principal_from_handle(actor)
    return get_current_actor(dev_mode=dev_mode)


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


class DevModeInProductionError(RuntimeError):
    """Raised when ``setup_extension(dev_mode=True)`` is called in a
    runtime that ``axiom.governance.mode.current_mode()`` reports as
    ``'production'``. This is a fail-closed safety check: the dev-mode
    permit-all rule must not silently leak into a production deploy.

    Operators who genuinely need dev-mode behaviour in production
    (e.g. for an integration test against a prod-shaped deploy) must
    set ``AXIOM_ALLOW_DEV_MODE_IN_PRODUCTION=1`` explicitly.
    """


def _authz_db_answers() -> bool:
    """Whether the platform DB holds the receipt table (receipts can be written)."""
    try:
        from axiom.infra import db as _db

        from sqlalchemy import inspect as _inspect

        # Reachable is not enough: an unmigrated DB has no receipt table.
        engine = _db.get_engine()
        schema = _db.normalize_extension_name("authz") if engine.dialect.name == "postgresql" else None
        return bool(_inspect(engine).has_table("verdicts", schema=schema))
    except Exception:  # noqa: BLE001 — unreachable for any reason is "no"
        return False


def setup_extension(
    extension_name: str,
    *,
    verbs: list[str] | None = None,
    dev_mode: bool | None = None,
    wire_authz: bool = True,
    wire_vault: bool = True,
) -> ExtensionAuthnContext:
    """One-liner setup for extension authors. Returns a usable context.

    Args:
        extension_name: the extension's name (matches axiom-extension.toml).
        verbs: action verbs the extension produces. Each becomes a
            registered intent ``<extension_name>.<verb>``. If None, the
            common defaults are registered.
        dev_mode: if True, GUARD's absence permits with a receipt; KEEP's
            default capability is wildcard-scope, time-limited.
        wire_authz: if True, attempt to wire a DecideContext with
            ``session_for(extension_name)``. Silent fallback if the
            authz extension isn't installed.
        wire_vault: if True, attempt to wire a VaultContext similarly.

    The returned context exposes ``action()`` as the only call site
    extension authors typically use.
    """
    # Mode-aware dev_mode default: when the caller passes ``dev_mode=None``,
    # take the runtime mode as the source of truth (``current_mode()=='dev'``
    # ⇒ ``dev_mode=True``). When the caller passes ``dev_mode=True`` in a
    # production runtime, fail-closed unless an explicit env override is set.
    from axiom.governance.mode import current_mode

    runtime_mode = current_mode()
    if dev_mode is None:
        dev_mode = runtime_mode == "dev"
    elif dev_mode is True and runtime_mode == "production":
        if not os.environ.get("AXIOM_ALLOW_DEV_MODE_IN_PRODUCTION"):
            raise DevModeInProductionError(
                f"setup_extension({extension_name!r}, dev_mode=True) was "
                f"called but AXIOM_MODE={runtime_mode!r}. Refusing — the "
                "dev-mode permit-all rule would silently leak into prod. "
                "Set AXIOM_ALLOW_DEV_MODE_IN_PRODUCTION=1 to override "
                "intentionally (and document why)."
            )
        import logging
        logging.getLogger("axiom.governance.simple").warning(
            "extension %r set up with dev_mode=True in mode=%r — override "
            "active via AXIOM_ALLOW_DEV_MODE_IN_PRODUCTION; audit this.",
            extension_name, runtime_mode,
        )
    elif dev_mode is True and runtime_mode == "staging":
        import logging
        logging.getLogger("axiom.governance.simple").warning(
            "extension %r set up with dev_mode=True in mode=%r — verify "
            "this is intentional before going to production.",
            extension_name, runtime_mode,
        )

    verbs = verbs or ["invoke", "transition_state"]
    for v in verbs:
        register_intent(f"{extension_name}.{v}")

    ctx = ExtensionAuthnContext(
        extension_name=extension_name, dev_mode=dev_mode
    )

    if wire_authz:
        try:
            from axiom.extensions.builtins.authz import (
                DecideContext,
                Rule,
            )
            from axiom.infra.db import session_for

            # No receipt table in dev: the dev-only no-op receipt sink (None).
            # Outside dev the factory is always wired, so each failed write
            # denies and recovery needs no restart. A probe here would be
            # remembered for the life of this context. That is keyed on the
            # runtime mode and never on the flag: ``dev_mode=True`` is allowed
            # in staging, and ``dev_mode=False`` on a dev machine says nothing
            # about the table. ``receipt_table_usable`` covers a table that
            # stops answering after this.
            use_db = runtime_mode != "dev" or _authz_db_answers()
            ctx.authz_ctx = DecideContext(
                session_factory=(lambda: session_for("authz")) if use_db else None,
                receipt_table_usable=_authz_db_answers,
            )
            # ADR-083: point GUARD at OpenFGA when a node configures one
            # (AXIOM_OPENFGA_* / authz.openfga.*). Unset → NullSubstrate, so
            # behaviour is unchanged until a server is named.
            try:
                from axiom.extensions.builtins.authz.openfga_http import (
                    maybe_register_substrate,
                )

                maybe_register_substrate(ctx.authz_ctx)
            except ValueError:
                # Half-configured substrate: surface it, never run without
                # the authorization a deployment asked for.
                raise
            except Exception:  # noqa: BLE001 — optional wiring
                pass
            if dev_mode:
                # Dev-mode permit-all for this extension's verbs.
                # Production callers add their own rules via
                # ``ctx.authz_ctx.add_rule(...)`` and remove this rule.
                ctx.authz_ctx.add_rule(
                    Rule(
                        name=f"dev_permit_{extension_name}",
                        intent_pattern=IntentPattern(f"{extension_name}.*"),
                        actor_pattern="*",
                        resource_pattern=ResourcePattern("*"),
                        disposition="permit",
                    )
                )
        except Exception:
            # GUARD not installed or DB unreachable; dev_mode picks up.
            pass

    if wire_vault:
        try:
            from axiom.extensions.builtins.vault import (
                VaultContext,
                issue_capability,
            )
            from axiom.infra.db import session_for

            vctx = VaultContext(
                session_factory=lambda: session_for("vault")
            )
            ctx.vault_ctx = vctx

            if dev_mode:
                # Issue a wildcard-scope capability for this process. The
                # factory re-runs this exact mint so a long-lived host can
                # renew the same grant when the TTL lapses (see
                # ExtensionAuthnContext.capability_factory).
                dev_principal = get_current_actor(dev_mode=True)

                def _remint_via_keep(
                    _vctx=vctx, _subject=dev_principal
                ) -> CapabilityToken:
                    return issue_capability(
                        _vctx,
                        subject=_subject,
                        intent_pattern=IntentPattern("*"),
                        resource_pattern=ResourcePattern("*"),
                        classification_ceiling=Classification.CONTROLLED,
                    )

                ctx.default_capability = _remint_via_keep()
                ctx.capability_factory = _remint_via_keep
        except Exception:
            pass

    if ctx.default_capability is None and dev_mode:
        # Even without KEEP wired, give the extension a usable token — and
        # the factory to renew it, so a host outliving the 1h TTL keeps
        # the same grant instead of being floor-denied EXPIRED_CAPABILITY.
        dev_principal = get_current_actor(dev_mode=True)

        def _remint_unscoped(_subject=dev_principal) -> CapabilityToken:
            return CapabilityToken.unscoped_test_token(subject=_subject)

        ctx.default_capability = _remint_unscoped()
        ctx.capability_factory = _remint_unscoped

    return ctx


# ---------------------------------------------------------------------------
# Internals
# ---------------------------------------------------------------------------


# Imported here so the lazy dev-mode path stays self-contained.
from axiom.governance.verdict import Decision as _Dec  # noqa: E402

_DEV_PERMIT_DECISION = _Dec.PERMIT


__all__ = [
    "AuthnUnavailable",
    "AuthorizationDenied",
    "ExtensionAuthnContext",
    "acting_for",
    "bind_request_actor",
    "get_current_actor",
    "request_actor_handle",
    "set_current_actor",
    "unbind_request_actor",
    "setup_extension",
]
