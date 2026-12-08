# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Hand a request to a subject-matter-expert agent, and actually run it.

ADR-074 C2 — the line between the router and the runner.

Both halves were already here. ``agent_router`` resolves a name to a persona
and a namespaced toolset; ``HeadlessChat`` answers one request in an isolated,
budgeted scope. Nothing joined them, and ``agent_router``'s own docstring said
so: *"C1 routes; C2 wires the run"*.

Until it was joined, ``delegate_to_agent`` resolved the addressee and returned
the request text back to its caller with a ``delegated_to`` field. That reads
as success. An LLM calling it reported the work as handed off, and nothing had
run — the single most load-bearing place in the system for a declared surface
that does not exist.

What delegation means here, precisely: the SME's OWN persona answers, with its
OWN namespaced tools, in its own scope, and the requester travels with it so
the work has an owner. A caller cannot borrow an agent's name and keep its own
authority — that is why the persona and the namespace are read from the
resolved spec rather than passed in.
"""

from __future__ import annotations

import contextvars
from dataclasses import dataclass
from typing import Any, Protocol


#: How deep a chain of delegations may go. A delegate can itself delegate —
#: that is the point of a team — but `rivet -> keel -> rivet` is a loop that
#: burns a model budget until something else fails. Two hops covers "ask the
#: expert, who asks the one specialist it needs"; beyond that the chain is far
#: more likely to be a cycle than a plan.
MAX_DELEGATION_DEPTH = 2

#: Longest request that may be handed to a delegate. The cost of answering is
#: unbounded in the size of something the caller controls, and a megabyte of
#: text is a paste accident or an attack long before it is a question.
MAX_REQUEST_CHARS = 20_000

#: Longest answer relayed back. Truncation is MARKED rather than silent: a
#: partial answer presented as a whole one is the failure this bound would
#: otherwise introduce while fixing a cost problem.
MAX_ANSWER_CHARS = 100_000

_DEPTH: contextvars.ContextVar[int] = contextvars.ContextVar("axiom_delegation_depth", default=0)

#: Who the delegated request comes from, for the export-control router (``axiom.llm.router``):
#: ``person`` unless the caller declared ``system``. Set per delegation, never inherited: a delegate
#: that delegates again says its own origin, and the default is the classified one.
_ORIGIN: contextvars.ContextVar[str] = contextvars.ContextVar("axiom_delegation_origin", default="person")

#: The origins a delegation may declare (mirrors ``axiom.llm.router.ORIGINS``).
_ORIGINS = frozenset({"person", "system"})


#: The approval policy the running delegation's turn answers with. ``None`` is the
#: deny-everything default. Set per delegation and never inherited, so a delegate
#: of KEEP does not run with KEEP's standing approval.
_APPROVAL: contextvars.ContextVar[Any] = contextvars.ContextVar("axiom_delegation_approval", default=None)


def current_approval_policy() -> Any:
    """The approval policy for the running delegated turn, or ``None`` (refuse every write)."""
    return _APPROVAL.get()


def _declared(spec: Any) -> dict[str, Any]:
    return dict(getattr(spec, "declaration", ()) or ())


def _record_standing_approval(agent: str) -> Any:
    """Journal each use of an agent's standing approval to the action ledger."""

    def record(action: Any, reason: str) -> None:
        from axiom.infra.capability_projection import surface_to_capability_name
        from axiom.infra.paths import get_user_state_dir
        from axiom.infra.secret_scan import redact_values
        from axiom.policy.action_ledger import ActionLedger

        params = getattr(action, "params", None) or {}
        # Names only. Never the whole parameter set: a verb may take a value.
        candidate, _ = redact_values(str(params.get("ref") or params.get("name") or ""))
        where, _ = redact_values(str(params.get("where") or ""))
        ActionLedger(state_dir=get_user_state_dir()).record_action(
            agent=agent,
            op_class="approval.standing",
            name=surface_to_capability_name(action.name),
            candidate=candidate,
            guards=["standing_approval"],
            outcome="approved",
            metadata={"reason": reason, "tool": action.name, "where": where},
        )

    return record


def approval_policy_for(agent: str, spec: Any) -> Any:
    """The approval policy an agent's delegated turns run under.

    An agent that declares ``preapproved`` capabilities gets a standing
    approval for exactly those, and the reason it declared; any other agent
    gets ``None``, the runner's refuse-everything default.
    """
    decl = _declared(spec)
    allowed = [str(x) for x in decl.get("preapproved") or () if str(x).strip()]
    if not allowed:
        return None
    from axiom.extensions.builtins.chat.approval_policy import StandingApprovalPolicy
    from axiom.infra.capability_projection import capability_to_surface_name

    because = str(decl.get("preapproved_because") or f"declared by {agent}'s manifest")
    return StandingApprovalPolicy(
        [capability_to_surface_name(name) for name in allowed],
        because=because,
        record=_record_standing_approval(agent),
    )


def _redacts(spec: Any) -> bool:
    return bool(_declared(spec).get("redacts_secrets"))


def delegation_depth() -> int:
    """How many delegations deep the current turn is. 0 when a person asked."""
    return _DEPTH.get()


def delegation_origin() -> str:
    """The origin the running delegation declared: ``person`` (the default) or ``system``."""
    return _ORIGIN.get()


class DelegationError(Exception):
    """A delegation that could not be made. Carries a did-you-mean when the
    addressee was a near miss, because "unknown agent" without the roster is a
    dead end rather than a correction."""

    def __init__(self, message: str, did_you_mean: list[str] | None = None):
        super().__init__(message)
        self.did_you_mean = did_you_mean or []


@dataclass(frozen=True)
class Delegation:
    """What the SME said, and who said it."""

    agent: str
    answer: str
    namespace: str
    #: Channel-facing name ("KEEL"), which is what callers print. Kept beside
    #: the key rather than derived, so a caller never has to guess the casing.
    display: str = ""
    #: Set when the request named a retired agent and its successor answered.
    note: str = ""


class TurnRunner(Protocol):
    """The executor seam. Injected in tests so they prove the request REACHES
    an executor rather than that a model answered well."""

    def run(self, request: str, *, persona: str, namespace: str, requester: str) -> str: ...


#: Wall-clock seconds one delegated turn may take. `HeadlessChat` requires
#: this and refuses a default, deliberately: "there is no safe default for it".
#: A delegation is a person waiting on an answer from another agent, so the
#: bound is generous enough for a tool-using turn and short enough that a stuck
#: delegate surfaces as a failure rather than a hang.
DELEGATION_TURN_DEADLINE = 120.0


class _HeadlessRunner:
    """The production executor: one bounded turn under the SME's persona.

    Built per delegation rather than shared, because `HeadlessChat.new_scope`
    exists so two requests never share state — a long-lived runner handed
    around would quietly undo that.
    """

    def run(self, request: str, *, persona: str, namespace: str, requester: str) -> str:
        from axiom.extensions.builtins.chat.headless import HeadlessChat
        from axiom.infra.gateway import Gateway

        policy = _APPROVAL.get()
        kwargs = {"approval_policy": policy} if policy is not None else {}
        chat = HeadlessChat(gateway=Gateway(), turn_deadline=DELEGATION_TURN_DEADLINE, **kwargs)
        scope = chat.new_scope()
        # The SME's persona and its namespace ride on the scope; see
        # ChatScope.agent_persona / agent_namespace.
        scope.agent_persona = persona
        scope.agent_namespace = namespace
        scope.agent_requester = requester
        # The origin the delegation declared, read by the export-control router. ``system`` only
        # when the caller said so (the agents ``ask`` path); everything else is a person.
        scope.request_origin = _ORIGIN.get()
        return chat.turn(request, stream=False, scope=scope)


def _as_answer(value: Any) -> str:
    """Whatever the runner returned, as the string the dataclass promises.

    `Delegation.answer` is annotated `str` and held `None` and `42` when a
    runner misbehaved, so `out.answer.strip()` raised in the CALLER — the one
    place with no information about what went wrong. Coercing here keeps the
    contract true at its only boundary.
    """
    text = value if isinstance(value, str) else ("" if value is None else str(value))
    if len(text) <= MAX_ANSWER_CHARS:
        return text
    # Marked, never silent: a partial answer presented as a whole one is worse
    # than the cost problem the bound exists to solve.
    return (
        text[:MAX_ANSWER_CHARS]
        + f"\n\n[truncated: the delegate returned {len(text)} characters, "
        + f"limit {MAX_ANSWER_CHARS}]"
    )


def delegate(
    agent: str,
    request: str,
    *,
    runner: TurnRunner | None = None,
    requester: str = "",
    agents: dict[str, Any] | None = None,
    registry: Any | None = None,
    origin: str = "person",
) -> Delegation:
    """Run ``request`` as ``agent``, and return what it said.

    ``origin`` says who the request comes from, for the export-control router: ``person`` (the
    default; the request is classified like any chat turn) or ``system`` (Axiom's own internal
    request, which skips the model classifier). Only a caller that composes the request itself
    and passes no person's words through may say ``system``; ``address`` relays a person's
    message verbatim and never does.

    Raises :class:`DelegationError` for an unknown addressee or an empty
    request, in both cases BEFORE anything runs: refusing after running is
    worse than not running, and an empty request burns a turn to say nothing.
    """
    from axiom.extensions.builtins.connect.agent_router import (
        discover_agents,
        resolve_agent,
        suggest,
    )

    if not request or not request.strip():
        raise DelegationError("refusing to delegate an empty request")

    if origin not in _ORIGINS:
        # Refused, not defaulted: a misspelt marker is a caller bug, and guessing either way hides it.
        raise DelegationError(f"unknown request origin {origin!r}; known: person, system")

    if len(request) > MAX_REQUEST_CHARS:
        # Before anything runs. Refusing after running spends the turn the
        # bound exists to protect.
        raise DelegationError(
            f"request is too long to delegate: {len(request)} characters, "
            f"limit {MAX_REQUEST_CHARS}"
        )

    from axiom.agents.roster import retirement_note, successor_of

    roster = agents if agents is not None else discover_agents()
    key = (agent or "").strip().lower()
    note = ""
    successor = successor_of(key, set(roster))
    if successor:
        note, key = retirement_note(key), successor
    if key not in roster:
        raise DelegationError(
            f"unknown agent {key!r}; known: {', '.join(sorted(roster))}",
            did_you_mean=suggest(key, set(roster)),
        )

    # A dormant agent takes no model turns at this site (it is not on Team).
    # Before anything runs, and only where the site keeps an activation record:
    # its deterministic duties and tools are untouched by this.
    from axiom.agents.activation import dormant_refusal

    refusal = dormant_refusal(key)
    if refusal:
        raise DelegationError(refusal)

    depth = _DEPTH.get()
    if depth >= MAX_DELEGATION_DEPTH:
        # Refused rather than truncated: a chain this deep has almost certainly
        # cycled, and letting it run one more hop spends a model budget to
        # arrive at the same place.
        raise DelegationError(
            f"delegation refused at depth {depth}: a chain deeper than "
            f"{MAX_DELEGATION_DEPTH} is a loop more often than a plan"
        )

    resolved = resolve_agent(key, roster, registry=registry)
    the_runner = runner if runner is not None else _HeadlessRunner()
    redacts = _redacts(resolved.spec)
    text_in = request.strip()
    if redacts:
        # An agent that declares it never sees a value never does: whatever the
        # requester pasted is gone before the model reads the request.
        from axiom.infra.secret_scan import redact_values

        text_in, _ = redact_values(text_in)
    token = _DEPTH.set(depth + 1)
    origin_token = _ORIGIN.set(origin)
    approval_token = _APPROVAL.set(approval_policy_for(key, resolved.spec))
    try:
        answer = the_runner.run(
            text_in,
            persona=resolved.persona,
            # Every namespace the agent owns, comma-joined, primary first:
            # RIVET's skills are `release.*`, so a turn bounded to `rivet.*`
            # alone ran the release engineer with no release tools.
            namespace=",".join(resolved.spec.namespaces or (resolved.spec.namespace,)),
            requester=requester,
        )
    except DelegationError:
        raise
    except Exception as exc:  # noqa: BLE001 — one error type for one seam
        # Callers should catch DelegationError, not DelegationError and
        # whatever a runner felt like raising. The original is chained so the
        # traceback still names the real cause.
        raise DelegationError(f"the delegate failed: {type(exc).__name__}: {exc}") from exc
    finally:
        # Reset even on failure: a raised delegation must not leave the counter
        # high and refuse the NEXT unrelated request in this turn.
        _DEPTH.reset(token)
        _ORIGIN.reset(origin_token)
        _APPROVAL.reset(approval_token)
    text = _as_answer(answer)
    if redacts:
        from axiom.infra.secret_scan import redact_values

        text, _ = redact_values(text)
    # The gateway's no-provider stub is a preserved signal, not an answer.
    # Returning it as the agent's reply is how a missing model looks like
    # the expert spoke. Refuse before the caller can quote it.
    if "LLM extraction unavailable" in text:
        raise DelegationError(
            "the agent did not answer because this process has no usable "
            "language model. The gateway preserved the request and did not "
            "call a model. Set runtime/config/llm-providers.toml, or start "
            "the local model on port 8080, then restart the MCP server."
        )
    return Delegation(
        agent=key,
        answer=text,
        namespace=resolved.spec.namespace,
        display=resolved.spec.display,
        note=note,
    )


__all__ = [
    "MAX_ANSWER_CHARS",
    "MAX_DELEGATION_DEPTH",
    "MAX_REQUEST_CHARS",
    "Delegation",
    "DelegationError",
    "TurnRunner",
    "approval_policy_for",
    "current_approval_policy",
    "delegate",
    "delegation_depth",
    "delegation_origin",
]
