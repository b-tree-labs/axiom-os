# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Capability dispatch through the tool gateway (P5, step 2).

Step 1 put every *chat* tool call through
``axiom.infra.tool_gateway.dispatch_tool``, so the ``tool.pre_invoke`` chain
(and with it the GUARD consult in :mod:`axiom.infra.authority`) saw it. The
CLI and MCP surfaces still called :meth:`SkillRegistry.invoke` directly and
so bypassed the chain entirely: no authorization consult, no receipt, no
``tool.post_invoke`` observation. :func:`invoke_capability` is the single
chokepoint both surfaces now go through, and every CLI verb dispatcher in
the tree goes through it, not a chosen few. A chokepoint with holes in it
is not a chokepoint; :data:`DIRECT_INVOKE_EXEMPT` and the guard test that
reads it are what keep the holes from reappearing.

One identity, three surfaces
----------------------------
The gateway ``tool_name`` is the **capability** name (``press.draft``) on
every surface. The MCP transport still advertises its mangled
``axiom_press__draft`` tool name for global uniqueness across MCP servers,
but that mangling stops at the transport: it never reaches the decision
point. That is the whole point of the chokepoint. A site rule written
against ``tool://press.draft`` covers the CLI verb, the chat tool and the
MCP tool at once, and a reviewer reading a receipt sees one name rather
than three spellings of it.

What is NOT routed
------------------
Two kinds of call site look routable and are not. Both are enumerated in
:data:`DIRECT_INVOKE_EXEMPT` with a reason apiece, and the guard test fails
on any direct registry ``invoke`` outside that list.

*Composition inside one action.* A skill invoking another skill is not a
surface crossing. Routing it would consult GUARD twice for a single user
intent and write two ledger records for one decision. The outer call, the
one a person or an MCP client actually made, crosses the boundary and is
already routed here.

*A call already downstream of the gateway.* The chat capability bridge in
``chat/tools/__init__.py`` runs inside the dispatcher the chat agent hands to
``dispatch_tool``, so it is past the decision point by the time it runs.
Routing it would double-consult the same call.

A note on the authorization verbs themselves: ``authz/cli.py`` IS routed,
and that is safe. ``decide()`` composes a rule engine, the policy sources
and the substrate; it never reaches :class:`SkillRegistry`, so consulting
it on the way into an ``audit.*`` verb cannot recurse. The verbs also stay
usable when authz is broken, because the authority hook fails open.

Hook outcomes are results, not exceptions
-----------------------------------------
A CLI verb and an MCP handler both need a value back. ``HookDenied`` becomes
a failed :class:`SkillResult` naming the hook source and the reason, plus an
action-ledger record via ``authority.record_tool_refusal``. ``ApprovalRequired``
becomes a failed :class:`SkillResult` too: neither an MCP handler nor a
non-interactive CLI can prompt a human, so a pending approval is a refusal
here rather than a hang. In both cases the skill body never runs.

Fail-open is unchanged
----------------------
If envelope construction or the decision itself raises, the authority hook
logs at WARNING and passes the call through. That behaviour lives in the
hook (step 1's deliberate choice) and is deliberately not duplicated here.

Post-invoke telemetry, and what it deliberately omits
-----------------------------------------------------
Both surfaces publish ``tool.post_invoke`` on the process default bus.
Omitting ``eventbus`` means "the process default"; passing ``None``
explicitly still means "no event", which is ``dispatch_tool``'s own
semantics and what a caller that wants silence asks for. The default moved
here rather than in ``dispatch_tool`` because the narrowing below is a
property of these two surfaces, not of the gateway: a caller reaching the
gateway directly must still choose its own bus and its own payload.

Two things had to be true first. The bus had to be bounded, and it now is:
``EventBus`` keeps at most ``DEFAULT_HISTORY_LIMIT`` events, so a
long-lived server retains a flat count rather than one per call for as
long as it runs. That closes the memory half of the older warning.

The other half was never about memory. The gateway payload carries the
tool's ``args`` and its ``result`` verbatim, and these surfaces run the
platform's credential verbs. Storing a foreign credential takes the value
on stdin and hands it to the skill in ``params``; the git-credential
endpoint hands over a whole protocol block, password line included;
revealing a stored credential returns the plaintext in ``result.value``;
issuing an API key returns the minted token in both ``result.value`` and
``actions_taken``, having just written only its hash to disk. The default
bus has no durable log, but ``get_default_eventbus`` documents that
production swaps in one wired to a canonical log file, and durable buses
are ordinary here: the command-line entry point already builds a
JSONL-backed one of its own for CLI lifecycle events. Publishing the
gateway payload as-is on these surfaces would have written credentials to
whatever file the default bus is pointed at, and written them twice over:
a subscriber that raises puts the whole payload back on the bus inside
``bus.errors``.

So these surfaces publish a projection instead of the payload. See
:data:`TELEMETRY_FIELDS` and :func:`telemetry_projection`: identity,
surface, outcome and latency travel; no argument value and no result value
does. Arguments are represented by ``args_digest``, computed with the same
:func:`axiom.infra.audit_trail.params_digest` the action-audit chain
already writes for every mutating invocation, so the event correlates to
its audit record and contributes nothing to a log that was not being
written there anyway. Key-shaped redaction was considered and rejected: it
keys off names like ``token`` and ``password``, and the leaks above ride
in ``value``, ``input`` and free-text ``actions_taken``.

The chat surface is unchanged and still publishes the full payload to its
own per-agent bus. That is a narrower blast radius than a process-wide,
possibly durable bus reached by every command-line verb and every protocol
call, which is why the same shape is not carried over here.
"""

from __future__ import annotations

import enum
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from axiom.infra.skills import SkillRegistry, SkillResult

if TYPE_CHECKING:
    from collections.abc import Callable

    from axiom.infra.bus import EventBus
    from axiom.infra.hooks import HookBus
    from axiom.infra.skills import SkillContext


class _Unset(enum.Enum):
    """Sentinel type separating "no ``eventbus`` argument" from ``None``.

    ``None`` is a meaningful value here (publish nothing), so it cannot
    double as the default. An ``Enum`` member is the type-checker-friendly
    spelling of a sentinel.
    """

    TOKEN = "unset"


#: Default for ``invoke_capability(eventbus=...)``: use the process bus.
UNSET: Final = _Unset.TOKEN

#: Surfaces that cross into the platform from outside a skill.
log = logging.getLogger(__name__)

CLI_SURFACE = "cli"
MCP_SURFACE = "mcp"
#: A background runner executing an action a human already approved. Its own
#: surface rather than a borrowed ``cli``, because a refusal recorded against
#: it means something different: nobody was at a terminal to be told.
RUNNER_SURFACE = "runner"
#: A capability invoked from inside a conversation. Its own surface for the same
#: reason ``runner`` is: a refusal here is read by a person mid-conversation, not
#: by an operator at a prompt or by another agent over a protocol, and the three
#: are not interchangeable when someone later asks where a capability was used.
#: Chat keeps publishing its full payload to its own per-agent bus — the renderer
#: needs the content and that bus has a narrow blast radius — and additionally
#: emits this redacted projection, so the surfaces can be compared at all.
CHAT_SURFACE = "chat"
#: A capability invoked from a browser by a signed-in person — the Decide
#: button on a case page. Its own surface for the same reason the two
#: above are: a refusal here is read by someone looking at the thing they
#: asked about, in a session the gate authenticated, and later "where was
#: this capability used" must be able to tell that apart from an operator
#: at a terminal or an agent over a protocol.
WEB_SURFACE = "web"

#: Topic the redacted projection is published on, one series across surfaces.
TELEMETRY_TOPIC: Final[str] = "capability.telemetry"

#: Modules allowed to call ``SkillRegistry.invoke`` directly, path (relative to
#: ``src/``) → why. Everything else on a CLI or MCP surface must come through
#: :func:`invoke_capability`, and the guard test in
#: ``tests/infra/test_skill_dispatch.py`` walks the tree with ``ast`` and fails
#: on any direct call outside this list. Adding an entry is a deliberate act:
#: write the reason, and a reviewer can check it.
DIRECT_INVOKE_EXEMPT: dict[str, str] = {
    # The chokepoint. This is the one direct call the gateway dispatches to.
    "axiom/infra/skill_dispatch.py": "the chokepoint; the gateway dispatches here",
    # Already downstream of the gateway: the chat agent hands this module's
    # execute_tool to dispatch_tool, so the decision has been made by the time
    # the bridge runs. Routing it would consult GUARD twice for one call.
    "axiom/extensions/builtins/chat/tools/__init__.py": (
        "runs inside the dispatcher the chat agent already hands to the gateway"
    ),
    # Composition inside one action: the conform pass projecting its own result
    # into the catalog after it lands; the caller already passed the gateway.
    "axiom/extensions/builtins/data_platform/skills/conform_run.py": (
        "intra-skill composition: the catalog projection that follows one conform pass"
    ),
    # Composition inside one action: a standard bundle running its own steps.
    "axiom/extensions/builtins/publishing/skills/do_standard.py": (
        "intra-skill composition: the steps of one standard bundle"
    ),
    # Composition inside one action: the action a fired schedule runs. The
    # schedule verb that armed it was itself consulted at the CLI surface.
    "axiom/extensions/builtins/schedule/executor.py": (
        "intra-skill composition: the action a fired schedule runs"
    ),
    # Composition inside one action: a diagnose skill escalating to troubleshoot.
    "axiom/extensions/builtins/data_platform/skills/diagnose.py": (
        "intra-skill composition: diagnose escalating to troubleshoot"
    ),
    # Composition inside one action: install running its own post-step diagnose.
    "axiom/extensions/builtins/data_platform/skills/install.py": (
        "intra-skill composition: install running its own diagnose step"
    ),
    "axiom/extensions/builtins/observability/skills/install.py": (
        "intra-skill composition: install running its own diagnose step"
    ),
}


#: Every key a CLI or MCP ``tool.post_invoke`` payload carries, and the whole
#: of it. Deliberately absent: ``args`` and ``result``, the two fields the
#: gateway payload carries verbatim and the two that make a credential verb's
#: telemetry a copy of the credential. Widening this set puts tool arguments
#: and tool results on whatever sink the process default bus is wired to, so
#: widen it only with that in mind; the tests in
#: ``tests/infra/test_skill_dispatch.py`` fail if it drifts from what is
#: actually published.
TELEMETRY_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "tool_name",
        "principal",
        "surface",
        "ok",
        "errors_count",
        "error",
        "latency_ms",
        "args_digest",
    }
)


def telemetry_projection(surface: str) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Return the ``post_payload`` projection for ``surface``.

    Maps a gateway ``tool.post_invoke`` payload onto exactly
    :data:`TELEMETRY_FIELDS`. What survives is what a reader of a log needs
    to answer "who invoked what, from where, and did it work": the
    capability name (the same identity a site rule is written against, never
    the protocol-mangled one), the principal, the surface, the outcome and
    the latency.

    What does not survive is content. ``args`` becomes ``args_digest``, the
    same SHA-256 over redacted canonical JSON that
    :func:`axiom.infra.audit_trail.params_digest` writes into the action
    chain for the same invocation, so the two records join on it. ``result``
    becomes ``ok`` and ``errors_count``: a failed call is legible without
    its error strings, which are free text a skill composed and may have
    interpolated a value into. ``error`` is the gateway's own
    ``"TypeName: message"`` for a dispatcher that raised, which on this path
    is the ``KeyError`` for an unregistered capability.

    ``tokens`` is dropped rather than kept: it is a length taken over the
    arguments and the result, and there is no model on these surfaces for a
    cost meter to attribute it to.
    """

    def project(payload: dict[str, Any]) -> dict[str, Any]:
        from axiom.infra.audit_trail import params_digest

        result = payload.get("result")
        projection = result if isinstance(result, dict) else {}
        return {
            "tool_name": payload.get("tool_name", ""),
            "principal": payload.get("principal", ""),
            "surface": surface,
            "ok": bool(projection.get("ok", False)),
            "errors_count": len(projection.get("errors") or ()),
            "error": payload.get("error", ""),
            "latency_ms": payload.get("latency_ms", 0),
            "args_digest": params_digest(payload.get("args")),
        }

    return project


def publish_capability_telemetry(
    *,
    tool_name: str,
    principal: str,
    surface: str,
    args: Any,
    result: Any,
    latency_ms: int,
    error: str = "",
    session_id: str = "",
    eventbus: Any = UNSET,
) -> None:
    """Publish the redacted telemetry projection for one capability invocation.

    For surfaces that dispatch BENEATH :func:`invoke_capability` — chat reaches
    ``tool_gateway.dispatch_tool`` directly, because its turn loop needs the
    gateway's richer payload on its own per-agent bus. That bus is deliberately
    not widened: the renderer needs argument and result content, and a per-agent
    bus is a far narrower blast radius than the process-wide one every CLI verb
    and protocol call reaches.

    What this adds is the OTHER half: the same content-free projection the CLI
    and MCP surfaces publish, on the shared bus, so an invocation from a
    conversation lands in the same series as one from a terminal. Without it,
    chat usage can only be inferred, and "is the assistant better with the
    platform configured" is unanswerable for the surface it matters most on.

    Never raises. Telemetry is an observation about a turn, not part of it; a
    sink that is down must not fail somebody's conversation.
    """
    try:
        bus = _resolve_default_bus() if eventbus is UNSET else eventbus
        if bus is None:
            return
        payload = telemetry_projection(surface)(
            {
                "tool_name": tool_name,
                "principal": principal,
                "args": args,
                "result": result,
                "latency_ms": latency_ms,
                "error": error,
            }
        )
        if session_id:
            # Without this the per-session metric cannot match: a run can record
            # every invocation and still report that no session used the
            # platform, which is precisely the number we exist to get right.
            payload["session_id"] = session_id
        bus.publish(TELEMETRY_TOPIC, payload)
    except Exception:  # noqa: BLE001 - see the docstring: never raise into a turn
        log.debug("capability telemetry not published", exc_info=True)


def _resolve_default_bus() -> Any:
    from axiom.infra.bus import get_default_eventbus

    return get_default_eventbus()


def capability_namespace(capability: str) -> str:
    """``press.draft`` → ``press``. The originating extension, for the envelope."""
    namespace, sep, _ = (capability or "").partition(".")
    return namespace if sep else (capability or "")


def principal_handle(ctx: SkillContext | None) -> str:
    """The ``@name:context`` handle the gateway parses, from ``ctx.principal``.

    ``PrincipalContext.handle`` is already the rendered handle (ADR-074); no
    second format is invented here. ``ctx=None`` falls back to
    ``open_principal()``, which is exactly what :class:`SkillContext` uses as
    its own default.
    """
    from axiom.infra.principal import open_principal

    principal = ctx.principal if ctx is not None else None
    if principal is None:
        principal = open_principal()
    return principal.handle


def invoke_capability(
    registry: SkillRegistry,
    capability: str,
    params: dict[str, Any],
    ctx: SkillContext | None,
    *,
    surface: str,
    hookbus: HookBus | None = None,
    eventbus: EventBus | None | _Unset = UNSET,
    hold_on_approval: bool = True,
    chain: dict[str, str] | None = None,
) -> SkillResult:
    """Invoke ``capability`` through the tool gateway and return its result.

    Args:
        registry: The registry holding the capability.
        capability: Qualified capability name (``press.draft``). This is the
            gateway ``tool_name`` on every surface.
        params: Skill params. A ``tool.pre_invoke`` hook returning
            ``allow_modified(args=...)`` splices them before the skill runs.
        ctx: The skill context. ``None`` is accepted (two publishing verbs
            pass it today) and is threaded to the skill unchanged; only the
            principal falls back to the open one.
        surface: ``"cli"`` or ``"mcp"``, recorded on a refusal so the ledger
            says where the call came from.
        hookbus: Bus the ``tool.pre_invoke`` chain fires on. ``None`` uses the
            process default.
        hold_on_approval: When a hook demands approval, place the call on the
            durable approval queue and report where it went, instead of
            discarding it. ``False`` reports the refusal without queueing, and
            is for the one caller that must not: :class:`
            ~axiom.infra.orchestrator.runner.ActionRunner`, re-invoking an
            action a human already approved. Queueing there would mint a fresh
            pending action on every pass, forever.
        eventbus: Where ``tool.post_invoke`` is published, narrowed to
            :data:`TELEMETRY_FIELDS`. Omitted uses the process default bus;
            an explicit ``None`` publishes nothing, matching
            ``dispatch_tool``. The two are different asks, so the default is
            a sentinel rather than ``None``.
        chain: ``{chain_id, parent_step}`` a caller supplies so a sequence of
            calls is reconstructable (ADR-185). Stamped into the action audit
            record with a fresh ``step_id``; ``None`` records nothing extra.

    The chaining wrapper (:mod:`axiom.infra.skill_chain`) runs here, around the
    gateway: declared preconditions and the destructive plan gate before the
    skill, the ``next`` / ``produced`` envelope after it. A skill that declares
    nothing passes through untouched.

    Returns:
        The typed :class:`SkillResult` the skill returned, or a refusal result
        when a hook denied the call or asked for an approval this surface
        cannot obtain.

    Raises:
        KeyError: ``capability`` is not registered. Unchanged from
            :meth:`SkillRegistry.invoke`.
    """
    from axiom.infra.loaded_install import current_refusal

    stale = current_refusal()
    if stale:
        return SkillResult(ok=False, errors=[stale], value={"ok": False, "error": stale})

    from axiom.infra.authority import record_tool_refusal, register_authority_hook
    from axiom.infra.bus import get_default_eventbus
    from axiom.infra.hooks import ApprovalRequired, HookDenied
    from axiom.infra.tool_gateway import dispatch_tool

    handle = principal_handle(ctx)
    origin = capability_namespace(capability)
    bus = get_default_eventbus() if eventbus is UNSET else eventbus

    # Declared authority (P5): the GUARD consult is a hook, and the hook has
    # to be on the bus this call fires. Idempotent per bus, exactly as the
    # chat surface does it.
    register_authority_hook(hookbus)

    # Stamp the transport onto the context (ADR-157): the serving guard reads
    # the caller class from HERE, so a request can never upgrade itself by
    # naming a surface in params. ``None`` ctx stays ``None`` — a skill that
    # budgets by surface treats an absent one as the least-trusted class.
    if ctx is not None and getattr(ctx, "surface", None) != surface:
        from dataclasses import replace as _dc_replace

        ctx = _dc_replace(ctx, surface=surface)

    from axiom.infra import capability_outcomes, skill_chain

    # Who called, as a feedback report names its reporter (LOOP-B2, B3): the acting
    # principal the context carries, else the handle the gateway parsed.
    caller = (getattr(ctx, "actor", None) or handle) if ctx is not None else handle

    prepared = skill_chain.prepare(registry, capability, params, ctx, surface=surface, chain=chain)
    if prepared.refusal is not None:
        capability_outcomes.note(caller, capability, prepared.refusal, surface=surface)
        return prepared.refusal
    ctx = prepared.ctx
    if prepared.claimed is not None:
        # The approval has been spent; the skill sees its own parameters only.
        params = {k: v for k, v in params.items() if k != "plan_hash"}

    holder: dict[str, SkillResult] = {}

    def _run(name: str, args: dict[str, Any]) -> dict[str, Any]:
        """Run the skill, keep the typed result, hand the gateway a payload.

        The gateway is written against dicts, so it gets the projection and
        the caller gets the ``SkillResult`` itself. What reaches
        ``tool.post_invoke`` is narrower still: :func:`telemetry_projection`
        reduces this dict to ``ok`` and ``errors_count`` before it is
        published.
        """
        from axiom.infra import trace as _trace

        with _trace.chain_scope(str((getattr(ctx, "chain", None) or {}).get("chain_id") or "")):
            result = registry.invoke(name, args, ctx)
        holder["result"] = result
        return {
            "ok": result.ok,
            "value": result.value,
            "errors": list(result.errors),
            "actions_taken": list(result.actions_taken),
        }

    def _finish(result: SkillResult) -> SkillResult:
        # The capability-error hook point (LOOP-B3): remembered, never reported by itself.
        capability_outcomes.note(caller, capability, result, surface=surface)
        return skill_chain.finish(registry, capability, result, prepared, surface=surface)

    try:
        dispatch_tool(
            tool_name=capability,
            args=params,
            principal=handle,
            hookbus=hookbus,
            eventbus=bus,
            dispatcher=_run,
            ext_origin=origin,
            surface=surface,
            post_payload=telemetry_projection(surface),
        )
    except HookDenied as denial:
        source = denial.hook_source or origin
        # A door refused before it was reached answers as the door does (unit LD-1): the one
        # reason, the one shape, and its read record.
        from axiom.governance import doors as _doors

        door_refusal = _doors.refusal_at_dispatch(capability, params, ctx)
        record_tool_refusal(
            tool_name=capability,
            principal=handle,
            reason=denial.reason,
            surface=surface,
            hook_source=source,
            args=params,
        )
        # A refused write is still a write attempt: it gets its one row in the
        # action chain, like every write that ran (MVP-13-A1). The skill never
        # ran, so nothing else wrote one.
        if ctx is not None and registry.has(capability) and getattr(registry, "is_mutating", lambda _n: True)(capability):
            from axiom.infra import audit_trail

            audit_trail.emit(ctx, skill=capability, params=params, outcome="denied", errors_count=1,
                             access=audit_trail.take_access() if door_refusal is not None else None)
        if door_refusal is not None:
            return _finish(door_refusal)
        return _finish(
            SkillResult(
                ok=False,
                errors=[f"denied by hook ({source}): {denial.reason}"],
            )
        )
    except ApprovalRequired as approval:
        source = approval.hook_source or origin
        if not hold_on_approval:
            return _finish(SkillResult(
                ok=False,
                errors=[
                    f"approval required ({source}): {approval.reason}. "
                    f"{capability} was not run: the {surface} surface cannot prompt "
                    f"for approval. Approve it from an interactive surface, or add "
                    f"a site rule that permits it."
                ],
            ))

        # The work is held, not discarded. This branch used to end the story:
        # it told the caller to go and find an interactive surface, and threw
        # the call away. On a scheduled agent or an MCP client that is not
        # advice, it is a refusal with extra steps, and the pause it describes
        # had nowhere to live.
        held = _hold_for_approval(capability, params, ctx, reason=approval.reason)
        cli = _brand_cli()
        if held is None:
            return _finish(SkillResult(
                ok=False,
                errors=[
                    f"approval required ({source}): {approval.reason}. "
                    f"{capability} was not run, and could not be queued for a "
                    f"human either. Nothing is waiting; re-run it once the "
                    f"approval store is reachable."
                ],
            ))
        return _finish(SkillResult(
            ok=False,
            errors=[
                f"approval required ({source}): {approval.reason}. "
                f"{capability} is held as {held} awaiting a human. "
                f"Answer it with '{cli} approve ok {held}', or reject it with "
                f"'{cli} approve no {held} --reason ...'."
            ],
            value={"held_action_id": held, "status": "pending_approval"},
        ))

    return _finish(holder["result"])


def _brand_cli() -> str:
    """The command the operator actually typed.

    Hardcoding "axi" tells a consumer distribution's operator to run a command
    that does not exist on their machine. The CLI name follows branding; only
    the environment variable is a fixed literal, so a runbook can name it.
    """
    try:
        from axiom.infra.branding import get_branding

        return get_branding().cli_name
    except Exception:  # noqa: BLE001 — a label never takes the command down
        return "axi"


def _hold_for_approval(
    capability: str,
    params: dict[str, Any],
    ctx: SkillContext | None,
    *,
    reason: str,
) -> str | None:
    """Put a refused call on the durable approval queue. Returns its id.

    Imported here rather than at module scope because the orchestrator's runner
    imports this module, and a top-level import would close the cycle.

    Returns ``None`` when the store cannot be written. The caller then says so
    plainly. Reporting a held id for something that was never recorded would be
    the worst outcome available: a person waiting on a queue entry that does
    not exist.
    """
    from axiom.infra.orchestrator.actions import Action, ActionCategory
    from axiom.infra.orchestrator.approval import ApprovalGate
    from axiom.infra.orchestrator.approval_store import (
        FileActionStore,
        default_approval_path,
    )

    state_dir = getattr(ctx, "state_dir", None)
    path = (
        Path(state_dir) / "orchestrator" / "approvals.json"
        if state_dir
        else default_approval_path()
    )
    action = Action(
        name=capability,
        params=dict(params),
        category=ActionCategory.WRITE,
        reason=reason,
        requested_by=getattr(ctx, "actor", None),
    )
    try:
        from axiom.infra.orchestrator.actions import plain_words

        registry = getattr(ctx, "registry", None)
        spec = registry.spec(capability) if registry is not None else None
        words = plain_words(spec, params)
        action.title, action.description = words["title"], words["description"]
        action.consequence = words["consequence"]
    except Exception:  # noqa: BLE001 - plain words are a courtesy; holding never fails on them
        log.debug("no plain words for held %s", capability, exc_info=True)
    try:
        ApprovalGate(FileActionStore(path)).submit(action)
    except Exception:  # noqa: BLE001 — an unwritable queue is reported, not raised
        log.exception("could not hold %s for approval at %s", capability, path)
        return None
    return action.action_id


__all__ = [
    "CHAT_SURFACE",
    "TELEMETRY_TOPIC",
    "publish_capability_telemetry",
    "CLI_SURFACE",
    "RUNNER_SURFACE",
    "DIRECT_INVOKE_EXEMPT",
    "MCP_SURFACE",
    "TELEMETRY_FIELDS",
    "UNSET",
    "WEB_SURFACE",
    "capability_namespace",
    "invoke_capability",
    "principal_handle",
    "telemetry_projection",
]
