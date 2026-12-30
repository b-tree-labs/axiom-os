# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""Chat agent — native tool-use loop with LLM and approval gate.

Drives the conversation with multi-turn tool calling:
  user input → Gateway.complete_with_tools() →
  if tool_use: execute → feed results back → loop
  else: return text response

The agent is LLM-agnostic: it uses the same Gateway as every other
platform capability.

One agent can serve many conversations. Everything that belongs to a
conversation lives on a ``ChatScope`` (see ``scope``), never on the agent, so
an approval one person gave cannot answer another person's request. ``turn``
takes an optional scope: passed, the turn runs in it and touches nothing else;
omitted, the turn runs in the agent's default scope, which is what a terminal
has always been doing. Inside the agent the active scope is threaded through
every private method that needs it, as an argument that is visible at each
call site. It is deliberately not carried in a context variable: per-request
state that is invisible at the call site is the defect being fixed here, and
an ambient carrier would only change its shape.

A turn is bounded twice: by how many tool rounds it may run and by how long it
may take. Both budgets come off the active scope, so a serving worker can hold
one agent and still give a web request a tighter bound than an operator at a
terminal gets. Neither budget is a cancellation; see ``ChatTurnCancelled`` and
``ChatTurnDeadlineExceeded``.

A note with a shelf life: the deadline assumes a turn is a bounded unit with a
start and an end. That is true today. The direction for this system is
full-duplex conversation, where input arrives while the model is still
generating and may redirect a turn rather than end it, and under that model
"the turn started at T and may take D seconds" stops describing anything real.
The bound ships anyway because an unbounded loop on a serving path is a live
hazard now. A reader meeting this later should treat the assumption as a
decision that was made knowingly, not as an oversight.
"""

from __future__ import annotations

from axiom.llm.gateway import predicted_provider

import json
import logging
import re
import threading
import time
import uuid
import contextlib
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

from axiom import REPO_ROOT as _REPO_ROOT
from axiom.infra.bus import EventBus
from axiom.infra.gateway import (
    CompletionResponse,
    Gateway,
    StreamChunk,
)
from axiom.infra.orchestrator.actions import (
    Action,
    ActionCategory,
    ActionStatus,
    create_action,
)
from axiom.infra.orchestrator.session import Session
from axiom.infra.prompt_context import PromptContext
from axiom.infra.prompt_registry import get_registry as _get_prompt_registry
from axiom.infra.router import QueryRouter, RoutingDecision, RoutingTier
from axiom.infra.text_utils import mentions_status

from .approval_policy import ApprovalPolicy
from .permissions import ToolPermissions
from .providers.base import RenderProvider
from .scope import MAX_TOOL_ROUNDS as MAX_TOOL_ROUNDS  # re-export; the loop reads the scope
from .scope import OPERATOR_LOCAL_CORPUS, SHARED_CORPORA, ChatScope
from .turn_timings import step as _step
from .turn_timings import timed as _timed
from .turn_timings import turn as _timed_turn
from .tools import (
    ToolDef,
    execute_tool,
    get_all_tools,
    get_tool_definitions,
)
from .usage import TurnUsage, UsageTracker

#: Where a session keeps its per-turn usage (``session.context``), persisted with the session.
USAGE_CONTEXT_KEY = "usage"

_log = logging.getLogger(__name__)

CONTEXT_TOKEN_BUDGET = 25000
CHARS_PER_TOKEN = 4  # rough estimate

# ADR-157 Phase 0.3: rounds were capped (MAX_TOOL_ROUNDS) while each round's
# call count and each result's size were not, so a single turn could still fan
# out without bound and one oversized result could swallow the context window
# whole (token_window keeps the newest message however large it is). Beyond
# the call cap, calls are answered with an error instead of executed; beyond
# the byte cap, a result's largest list is sampled evenly, so what remains
# still spans what was there.
MAX_TOOL_CALLS_PER_ROUND = 8

#: Seconds before a read the node rate-limited is tried once more (its refill pace).
PRECALL_RETRY_S = 5.5


def _cache_fields_of(response: Any) -> dict[str, Any]:
    """The cache numbers of a response for a ``TurnUsage``: ``None`` where the server reported none.

    Unreported is not 0 (ADR-272 D6). A response that carries a nonzero cache count did report it.
    """
    read = getattr(response, "cache_read_tokens", 0) or 0
    write = getattr(response, "cache_creation_tokens", 0) or 0
    if not (getattr(response, "cache_reported", False) or read or write):
        return {"cache_read_tokens": None, "cache_creation_tokens": None}
    return {
        "cache_read_tokens": read,
        "cache_creation_tokens": write,
        "cache_write_5m_tokens": getattr(response, "cache_write_5m_tokens", 0) or 0,
        "cache_write_1h_tokens": getattr(response, "cache_write_1h_tokens", 0) or 0,
        "input_includes_cache": bool(getattr(response, "input_includes_cache", False)),
    }


def _add_cache_chunk(total: dict[str, Any], chunk: Any) -> None:
    """Sum the cache numbers of one usage chunk into ``total`` (chat sums a stream's usage chunks)."""
    for name in ("cache_creation_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens"):
        total[name] = total.get(name, 0) + (getattr(chunk, name, 0) or 0)
    total["cache_reported"] = bool(
        total.get("cache_reported")
        or getattr(chunk, "cache_reported", False)
        or getattr(chunk, "cache_read_tokens", 0)
        or getattr(chunk, "cache_creation_tokens", 0)
    )
    total["input_includes_cache"] = bool(
        total.get("input_includes_cache") or getattr(chunk, "input_includes_cache", False)
    )


def _rate_limited(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    text = json.dumps([result.get("error"), result.get("errors")], default=str).lower()
    return "rate limit" in text or mentions_status(text, 429)


#: What a bound turn says when the node's reply was empty (its gate withheld the answer).
NODE_SENT_NOTHING = (
    "The node for {where} returned no answer to this question, so nothing here is a reading. "
    "Asking for a named channel and a day usually lets it read one."
)
MAX_TOOL_RESULT_BYTES = 64_000
#: Points of one time series a tool result may put in front of the model: the
#: agent caller's default series budget (``serving_guard``). 500 raw points fit
#: the byte cap and still swamped a turn (#1710).
MAX_TOOL_RESULT_ITEMS = 200


def _earlier_user_turns(messages: list[dict[str, Any]]) -> list[str]:
    """The person's earlier turns in the conversation's window, oldest first, as text.

    The newest user message is this turn and is left out. A deterministic pre-read takes the
    day of a clock range said without one ("from 9:49-9:51") from these.
    """
    users = [m for m in messages if isinstance(m, dict) and m.get("role") == "user"]
    out = []
    for m in users[:-1]:
        content = m.get("content")
        if isinstance(content, list):
            content = " ".join(
                str(p.get("text") or "")
                for p in content
                if isinstance(p, dict) and p.get("type") == "text"
            )
        if isinstance(content, str) and content.strip():
            out.append(content)
    return out


def _turns_before(session: Any, question: str) -> list[str]:
    """The person's turns before ``question``, oldest first, whether or not it is recorded yet."""
    messages = [m if isinstance(m, dict) else {"role": getattr(m, "role", ""), "content": getattr(m, "content", "")}
                for m in list(getattr(session, "messages", None) or [])]
    users = [m for m in messages if m.get("role") == "user"]
    if not (users and users[-1].get("content") == question):
        messages.append({"role": "user", "content": question})
    return _earlier_user_turns(messages)


def _bounded_result_json(result: Any) -> str:
    """A tool result as conversation text, within the byte cap (ADR-157 0.3).

    The bound lives HERE because the trimmer keeps the newest message however
    large it is — so a result that passes this point unbounded swallows the
    context window whole. A dict is reduced by sampling its largest list
    evenly (what remains spans what was there); anything still oversized is
    replaced by an honest stub that says what happened and keeps the head.
    """
    if isinstance(result, dict):
        from axiom.infra.serving_guard import bound_bytes, bound_series_points, hoist_shared_item_key

        result = hoist_shared_item_key(result)
        result, thinned = bound_series_points(result, max_points=MAX_TOOL_RESULT_ITEMS)
        if thinned:
            result = {**result, "notes": [*result.get("notes", []), *thinned]}
        result, note = bound_bytes(result, max_bytes=MAX_TOOL_RESULT_BYTES)
        if note is not None:
            result = {**result, "notes": [*result.get("notes", []), note]}
    text = json.dumps(result, default=str)
    if len(text) > MAX_TOOL_RESULT_BYTES:
        text = json.dumps(
            {
                "truncated": True,
                "note": (
                    f"tool result exceeded {MAX_TOOL_RESULT_BYTES} bytes and "
                    "could not be reduced; ask narrower"
                ),
                "head": text[:2000],
            }
        )
    return text


# How a turn says which budget it ran out of. The two sentences differ because
# a reader has to be able to tell "the model kept asking for tools" from "this
# took too long", and because a surface may want to react differently to each.
#: Said to the model, once, when it answers a data question on a bound install without calling a
#: data tool. Not shown to the person.
_DATA_NUDGE = (
    "Answer that by calling one of the data tools you were given, then answer from the rows it "
    "returns. Do not answer a question about a value or a reading from memory."
)

ROUNDS_EXHAUSTED_MESSAGE = "I've reached the maximum number of tool-use rounds."
NOTHING_CAME_BACK = "No answer came back for this question."


def _note_failures(results: Any, scope: Any) -> None:
    """Keep each failed tool call of a round as ``(tool, what it said)``. Never raises."""
    try:
        for _id, name, result in results or ():
            if not isinstance(result, dict) or result.get("cancelled"):
                continue
            if "error" not in result and result.get("ok") is not False:
                continue
            why = result.get("message") or result.get("error") or result.get("errors") or "refused"
            if isinstance(why, list):
                why = "; ".join(str(w) for w in why)
            scope.failed_turn_tools.append((str(name), str(why)))
    except Exception:  # noqa: BLE001 - bookkeeping for a message; the turn goes on
        pass


def _nothing_came_back(failed: list[tuple[str, str]]) -> str:
    """The reply when a turn produced no text: what failed, in the tools' own words, or that nothing came."""
    if not failed:
        return f"{NOTHING_CAME_BACK} Asking again, or naming a channel and a day, usually helps."
    said: list[str] = []
    for tool, why in reversed(failed):
        line = f"{tool}: {why.removeprefix('this call failed: ')}"
        if line not in said:
            said.append(line)
        if len(said) == 2:
            break
    reads = "read" if len(failed) == 1 else f"{len(failed)} reads"
    return (f"{NOTHING_CAME_BACK} The data {reads} it tried failed; the last said "
            + " and ".join(said) + ". Naming a channel and a day usually lets it read one.")


#: The reads that say which channel answers a question: the catalogue, its roles and its channels.
LOOKUP_CAPABILITIES = frozenset({"data.channels", "data.roles", "data.catalog"})


def _is_lookup(tool: str) -> bool:
    return str(tool).replace("__", ".") in LOOKUP_CAPABILITIES


def lookup_failed_closed(failed: list[tuple[str, str]], answered: list[str]) -> str | None:
    """The reply when this turn's channel lookup failed and none succeeded, else None.

    With the lookup failed nobody knows which channel answers the question, so any value the
    model read afterwards is a guess (a neighbouring channel's reading, a value from another
    day). The turn says the lookup failed and serves no channel's values as the answer.
    """
    if any(_is_lookup(tool) for tool in answered or ()):
        return None
    for tool, why in reversed(failed or ()):
        if _is_lookup(tool):
            reason = str(why).removeprefix("this call failed: ").strip() or "no reason given"
            return (f"I could not look up which channel answers this: {tool} failed ({reason}). "
                    "I have not read any channel's values for it, so I will not give one. "
                    "Asking again, or naming the channel, usually works.")
    return None
DEADLINE_MESSAGE = "I've reached this turn's time limit and stopped before finishing."

# The share of a turn's whole budget held back for wrapping up, used before any
# round has finished and there is nothing yet to measure. See _wrap_up_reserve.
TURN_WRAP_UP_RESERVE = 0.25

# Entry-points group through which any installed extension contributes
# domain/role specialization to the chat agent's system prompt. The platform
# stays domain-agnostic: it composes whatever contributors are installed and
# never names a specific consumer. A contributor returns a list of fragment
# dicts, each:
#   {"layer": "identity"|"policies"|"capabilities"|...,
#    "name": str, "content": str, "source": str, "required": bool}
# (mirrors the ``axiom.portfolio_member`` discovery in axiom.infra.branding.)
#
# A contributor takes either no arguments, which is what the group has always
# accepted, or one positional ``PromptContext`` describing the request it is
# contributing to. See ``_accepts_prompt_context`` for how the two are told
# apart and ``axiom.infra.prompt_context`` for what the context may carry.
PROMPT_CONTRIBUTOR_GROUP = "axiom.chat.prompt_contributor"


def _tools_in_namespace(
    all_tools: dict,
    namespace: str,
    *,
    requester: str = "",
    standing: frozenset[str] = frozenset(),
) -> dict:
    """The subset of *all_tools* an agent in *namespace* may call.

    A tool belongs to a namespace when its name is `<namespace>.<verb>` or
    `<namespace>_<verb>` — the two spellings the registry and the MCP surface
    use for the same thing.

    `delegate_to_agent` is excluded outright. An agent that can delegate onward
    from inside a delegated turn walks around the depth limit one hop at a
    time, and a delegate asking for help is the caller's decision to make, not
    the delegate's.

    WITHOUT AN ESTABLISHED REQUESTER THE DELEGATE IS READ-ONLY. A tool that
    changes something has to be attributable to the person who asked for it,
    and a delegated turn that cannot name its requester cannot provide that.
    Allowing the write anyway would attribute it to the agent — which is how a
    caller performs an action under a name that is not theirs, and how an audit
    trail records the wrong actor. Reads stay available, so a delegate is still
    useful rather than inert.

    The one exception is ``standing``: the writes the agent's own manifest
    pre-approved for turns nobody is at (``preapproved``, ADR-155 ``contain``).
    Those are attributable without a requester, because the attribution is the
    standing approval itself: each use is journaled to the action ledger naming
    the agent and the decision that permits it (``StandingApprovalPolicy``).
    Dropping them here is how KEEP, told about a leak through ``agents ask``,
    was never offered ``vault.exposed``.
    """
    from .tools import ActionCategory

    # One or more namespaces, comma-separated: an agent owns every namespace
    # its manifest declares (KEEP: `keep,vault,secrets`).
    spaces = [s.strip() for s in namespace.split(",") if s.strip()]
    prefixes = tuple(p for s in spaces for p in (f"{s}.", f"{s}_"))
    blocked = {"delegate_to_agent"}
    reads_only = not (requester or "").strip()
    out = {}
    for name, tool in all_tools.items():
        if name in blocked:
            continue
        if not prefixes or not name.startswith(prefixes):
            continue
        if (
            reads_only
            and getattr(tool, "category", None) is ActionCategory.WRITE
            and name not in standing
        ):
            continue
        out[name] = tool
    return out


def _standing_approvals(policy: Any) -> frozenset[str]:
    """The tool names an agent's recorded standing approval covers, or none.

    Only a :class:`StandingApprovalPolicy` counts: it journals every use, which
    is what makes a write with no requester attributable. A site's plain
    headless allowlist records nothing, so it widens nothing here.
    """
    from .approval_policy import StandingApprovalPolicy

    if isinstance(policy, StandingApprovalPolicy):
        return policy.allowed
    return frozenset()


def _action_for(
    tool_name: str, params: dict[str, Any] | None, all_tools: dict[str, ToolDef]
) -> Action:
    """Classify a tool call from the table the model was offered.

    Every ``ToolDef`` in that table already carries the approval category
    the shared projector derived (ADR-072: built-ins, extension tools and
    projected capabilities alike), so the chat surface gates exactly what
    it advertised. A name outside the table falls back to the orchestrator
    registry, where an unknown name stays WRITE.
    """
    tool_def = all_tools.get(tool_name)
    if tool_def is None:
        return create_action(tool_name, params)
    return Action(name=tool_name, params=params or {}, category=tool_def.category)


def _mode_refusal(mode: str, tool_name: str, all_tools: dict[str, ToolDef]) -> str:
    """The reason a call is refused in this interaction mode, or ``""`` when it may proceed."""
    if mode == "ask":
        return (
            f"ask mode offers no tools; {tool_name} was not run. Switch with /agent to use tools."
        )
    if mode == "plan":
        tool_def = all_tools.get(tool_name)
        if tool_def is None or tool_def.category != ActionCategory.READ:
            return (
                f"plan mode refuses anything not classified read-only; {tool_name} was not run. "
                "Switch with /agent to execute the plan."
            )
    return ""


def _hold_for_later(action: Action) -> str | None:
    """Put a chat-refused action on the durable approval queue.

    Returns the action id, or ``None`` when the queue could not be written,
    which the caller reports as "nothing is waiting" rather than inventing an
    id. Telling somebody their action is queued when it is not is worse than
    telling them it failed: they wait instead of retrying.

    The path comes from ``default_approval_path`` so this is the same queue
    ``axi approve`` reads. Any other spelling produces a second queue that
    looks exactly like an empty one.
    """
    try:
        from axiom.infra.orchestrator.approval import ApprovalGate
        from axiom.infra.orchestrator.approval_store import (
            FileActionStore,
            default_approval_path,
        )

        ApprovalGate(FileActionStore(default_approval_path())).record(action)
    except Exception:  # noqa: BLE001 — an unreachable queue is reported, not raised
        _log.exception("could not hold %s for later approval", action.action_id)
        return None
    return action.action_id


def _completion_subject(tool_name: str) -> str:
    """Bus subject announcing a finished tool call: ``write_file`` -> ``write.file.complete``.

    A projected capability keeps its dotted name (``scan__status`` ->
    ``scan.status.complete``): the surface's ``__`` separator collapses to
    one dot, so it never yields the empty token the subject grammar rejects.
    """
    return f"{re.sub(r'_+', '.', tool_name)}.complete"


def _accepts_prompt_context(contribute: Any) -> bool:
    """Whether ``contribute`` has a positional slot for the request context.

    True when the callable declares a positional parameter, with or without a
    default, or accepts ``*args``. False for a callable that declares none,
    for one whose only parameters are keyword-only or ``**kwargs``, and for
    one whose signature cannot be read at all: an unreadable signature is not
    evidence that a context is wanted.

    The alternative was to call the contributor with a context and, on
    ``TypeError``, call it again with none. That reads the wrong signal. A
    ``TypeError`` raised inside a contributor's own body looks exactly like
    one raised by the interpreter for a bad call, so the retry would run the
    contributor's side effects twice and could accept a fragment the
    contributor composed without the context it had asked for. Deciding
    before the call keeps the two apart, and can be tested directly.
    """
    import inspect

    try:
        params = inspect.signature(contribute).parameters
    except (TypeError, ValueError):
        return False
    positional = (
        inspect.Parameter.POSITIONAL_ONLY,
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.VAR_POSITIONAL,
    )
    return any(param.kind in positional for param in params.values())


def _discover_prompt_contributions(context: PromptContext | None = None) -> list[dict]:
    """Collect system-prompt fragments contributed by installed extensions.

    ``context`` describes the request being composed for and is handed to
    every contributor that declares a positional parameter. A contributor
    that declares none is called with no arguments, exactly as it always
    was. Omitting ``context`` stands a neutral empty one in, so a contributor
    that asked for a context always receives one.

    Never raises: a contributor that is missing, broken, returns a bad shape,
    or mishandles the context is logged and skipped so the chat agent always
    builds a prompt.
    """
    import logging
    from importlib.metadata import entry_points

    log = logging.getLogger(__name__)
    ctx = context if context is not None else PromptContext()
    fragments: list[dict] = []
    try:
        eps = entry_points(group=PROMPT_CONTRIBUTOR_GROUP)
    except Exception as exc:
        log.warning("prompt_contributor entry-points lookup failed: %s", exc)
        return fragments
    for ep in eps:
        try:
            contribute = ep.load()
            produced = contribute(ctx) if _accepts_prompt_context(contribute) else contribute()
            for frag in produced or []:
                if frag.get("layer") and frag.get("name") and frag.get("content"):
                    frag.setdefault("source", getattr(ep, "name", "extension"))
                    fragments.append(frag)
        except Exception as exc:
            log.warning("prompt contributor %r failed: %s", getattr(ep, "name", ep), exc)

    # Bound what any one extension can be. Measured on a real install: 69 tools
    # across twelve families and a single contributor, which supplied three of
    # six prompt fragments including one in `identity` — so the assistant's
    # character came from the extension holding 7% of the tools, and it answered
    # telemetry questions with model-catalogue suggestions.
    from axiom.extensions.builtins.chat.prompt_fairness import (
        enforce_contribution_limits,
    )

    return enforce_contribution_limits(fragments)


def _prompt_context_for(scope: ChatScope) -> PromptContext:
    """Project ``scope`` onto the field set a prompt contributor may see.

    This is the whole disclosure, written out one field at a time so a
    reviewer can read it: the acting principal and the conversation
    identifier off the session, the interaction mode, and the workspace
    brief. Everything else a scope holds stays on the scope, and the scope
    itself is never handed to a contributor. See
    ``axiom.infra.prompt_context`` for why each field is in and what is
    deliberately out.

    Reads every field defensively, so building a prompt cannot fail on the
    shape of the object it was given.
    """
    session = getattr(scope, "session", None)
    return PromptContext(
        principal_id=getattr(session, "principal_id", "") or "",
        session_id=getattr(session, "session_id", "") or "",
        interaction_mode=getattr(scope, "interaction_mode", "") or "",
        workspace_context=getattr(scope, "workspace_context", "") or "",
    )


DEFAULT_SCOPE_ATTR = "_default_scope"


def retrieval_principal(scope) -> str | None:
    """Whose access a retrieval for ``scope`` is filtered by: the one rule for the chat and its tools.

    The conversation's principal. Only the operator's own terminal (a scope that
    includes operator-local prompts) falls back to this machine's principal; a
    served conversation with no principal is anonymous (``None``) and reads at the
    public floor, never as the operator.
    """
    principal = getattr(getattr(scope, "session", None), "principal_id", "") or ""
    if principal:
        return principal
    if getattr(scope, "include_operator_local_prompts", False):
        return _local_principal() or None
    return None


def _local_principal() -> str:
    """The handle a locally-created conversation belongs to.

    A session with no principal is a conversation nobody owns: it cannot be
    resumed by its author on another surface, cannot be attributed once it is
    persisted, and has no inbox, so alerts have nowhere to arrive. Nothing set
    this before, so every terminal session was anonymous to everything outside
    the process.

    Falls back to empty rather than raising — an agent that will not start
    because it cannot name the user is worse than one whose conversation is
    unattributed.
    """
    try:
        from axiom.infra.principal import local_handle

        return local_handle()
    except Exception:  # noqa: BLE001
        return ""


def _keep_provenance(scope: Any, summary: Any) -> None:
    """Keep a turn's own reads' machine detail (verb, refs, window) beside the answer, never in
    its words, and what became of any reading the data checks flagged. Never raises."""
    try:
        scope.answer_flagged = getattr(summary, "flagged", "") or ""
        context = getattr(scope.session, "context", None)
        if isinstance(context, dict) and getattr(summary, "provenance", None):
            context.setdefault("turn_data", {})["answer_provenance"] = dict(summary.provenance)
    except Exception:  # noqa: BLE001
        pass


def _plain(scope: Any, text: str) -> str:
    """A data answer in plain words (``plain_words.plain_answer``). Never raises."""
    try:
        from .plain_words import plain_answer

        return plain_answer(text, drop_source_lines=bool(getattr(scope, "answer_footer", "")))
    except Exception as exc:  # noqa: BLE001 - the model's words still stand
        _log.debug("plain answer failed: %s", exc)
        return text


def _note_data_read(scope: Any, name: str, args: Any) -> None:
    """Remember a data tool's call (its name and arguments) as one of this turn's reads.

    Only a bound turn knows its data tools (``turn_data.data_tools``); anywhere else
    this records nothing. Never raises: provenance is noted, not enforced, here.
    """
    try:
        turn_data = (getattr(scope.session, "context", None) or {}).get("turn_data")
        if not isinstance(turn_data, dict) or name not in (turn_data.get("data_tools") or ()):
            return
        turn_data.setdefault("data_reads", []).append(
            {"tool": name, "args": dict(args) if isinstance(args, dict) else {}}
        )
    except Exception:  # noqa: BLE001
        pass


def _read_as_provenance(reads: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The parameters of the newest data read the model made with a window, as a subject's
    provenance (``referents.subject_from_provenance``): what it read and over when, never a value."""
    for read in reversed(reads):
        args = read.get("args") if isinstance(read, dict) else None
        if not isinstance(args, dict):
            continue
        window = None
        if args.get("start") and args.get("end"):
            window = {"from": str(args["start"]), "to": str(args["end"])}
        elif isinstance(args.get("window"), dict) and args["window"].get("start") and args["window"].get("end"):
            window = {"from": str(args["window"]["start"]), "to": str(args["window"]["end"])}
        target = args.get("target") or args.get("channel")
        if not window or not target:
            continue
        ref = f"{args['feed']}:{target}" if args.get("feed") else str(target)
        return {"verb": str(read.get("tool") or "").replace("__", "."), "site": str(args.get("site") or ""),
                "refs": [ref], "window": window, **({"fn": [args["fn"]]} if args.get("fn") else {})}
    return None


def _silver_refusal(name: str, args: Any) -> str | None:
    """Chat never reads silver (DC-12, MVP-02-A4): a call naming it is refused with a reason.

    The rule lives with the tiers (``data_platform.tiers.serving_refusal``); chat only asks.
    """
    try:
        from axiom.extensions.builtins.data_platform.tiers import serving_refusal

        return serving_refusal(name, args)
    except Exception:  # noqa: BLE001 - the data platform absent means nothing to refuse
        return None


def _collect_served_read(scope: Any, name: str, args: Any, result: Any) -> None:
    """Keep a data read's result for the answer's served values. Never raises.

    A served data read (``charts.answer.DATA_READS``) or a bound turn's data tool. The
    result is held on the scope for this turn only and never written to the session.
    """
    try:
        from axiom.extensions.builtins.charts.answer import is_data_read

        turn_data = (getattr(scope.session, "context", None) or {}).get("turn_data") or {}
        if not (is_data_read(name) or name in (turn_data.get("data_tools") or ())):
            return
        scope.served_reads.append((name, dict(args) if isinstance(args, dict) else {}, result))
        # The citation for this read opens the gold object it answered from (MVP-02-A2).
        from .served_values import envelope_of, gold_source

        env = envelope_of(result)
        gold = gold_source(env) if env is not None else None
        for read in reversed(turn_data.get("data_reads") or []):
            if read.get("tool") == name and "source" not in read:
                if gold:
                    read["source"] = gold
                break
    except Exception:  # noqa: BLE001 - a value card is chrome; the answer stands without it
        pass


def record_mode_change(scope: Any, change: str, previous: str, source: str, *, basis: str = "") -> None:
    """Write a local-only mode change, a hold, or a release of a held question to the audit log, with
    who did it (the session's principal) and, for a hold or a release, the hold's basis. Never raises."""
    try:
        from axiom.infra.audit_log import AuditLog

        session = getattr(scope, "session", None)
        AuditLog.get().write_mode_change(
            session_id=getattr(session, "session_id", "") or "",
            change=change,
            previous=previous,
            actor=getattr(session, "principal_id", None) or None,
            source=source,
            basis=basis,
        )
    except Exception:  # noqa: BLE001 - the audit is best-effort; it never blocks the chat
        _log.debug("mode change audit failed", exc_info=True)


#: The reason a held question the person sent anyway carries (ADR-293), read for proof of public.
_SENT_ANYWAY = "the person sent a held question anyway (/send-to-cloud)"
#: The reason a held question the person chose to answer on the on-site model carries.
_ANSWERED_ON_SITE = "the person chose to answer a held question on the on-site model (/answer-on-site)"


def _session_content_tier(scope: Any) -> str:
    """The label a conversation's retrieval query is embedded at: what the session holds, or its mode.

    ``content_tier`` is sticky (``where.note_content_tier``), and a session put in controlled mode
    is controlled from its first turn.
    """
    from .where import content_tier_of

    if getattr(scope, "session_mode", "auto") in ("export_controlled", "local_only"):
        return "export_controlled"
    try:
        from axiom.llm import provenance

        if provenance.decide("any", proof=False).tightened:  # an enclave node, a labelled source, a tainted session
            return "export_controlled"
    except Exception:  # noqa: BLE001 - the restrictive reading
        return "export_controlled"
    return content_tier_of(getattr(scope, "session", None))


def _active_scope(agent: Any, scope: ChatScope | None) -> ChatScope:
    """Return the conversation this call runs in.

    Two candidates and no others: the scope handed to the call, which wins,
    and otherwise the agent's own default. Nothing here consults ambient
    state, so reading a call site tells you which conversation it touches.

    The default is resolved out of the instance dictionary and created on
    first use, so it exists however the agent was built.
    """
    if scope is not None:
        return scope
    default = agent.__dict__.get(DEFAULT_SCOPE_ATTR)
    if default is None:
        default = ChatScope()
        agent.__dict__[DEFAULT_SCOPE_ATTR] = default
    return default


def set_default_scope(agent: Any, scope: ChatScope) -> None:
    """Install *scope* as the conversation this agent's unscoped calls run in.

    A surface that answers somebody other than the operator has to say so
    BEFORE its first turn, and the alternative was reaching into the instance
    dictionary from outside. `_active_scope` creates a default on first use,
    so this must run before any turn — the caller owns that ordering.
    """
    agent.__dict__[DEFAULT_SCOPE_ATTR] = scope


def _scoped(field: str, doc: str) -> property:
    """Expose one of the default scope's fields as an agent attribute.

    Every caller that has always reached for ``agent.session`` (or any other
    name below) keeps working unchanged; the value it reads and writes is the
    default scope's. A request that brought its own scope never comes through
    here at all.
    """

    def _get(self: ChatAgent) -> Any:
        return getattr(_active_scope(self, None), field)

    def _set(self: ChatAgent, value: Any) -> None:
        setattr(_active_scope(self, None), field, value)

    return property(_get, _set, doc=doc)


class ChatTurnCancelled(Exception):
    """Raised when a turn is interrupted by the user via threading.Event."""


def _cancellable_stream(chunks, cancel_event, poll: float = 0.05):
    """Yield from a blocking stream while staying answerable to cancellation.

    A provider generator blocks until it has something to say, and the poll
    that watches for Ctrl+C lived *inside* the loop over it. So for as long as
    the model took to produce its first token — precisely the window in which a
    person reaches for Ctrl+C — the flag was set and nothing read it.

    The provider call cannot be interrupted from outside. What can be stopped
    is *waiting* on it: a worker pumps the stream into a queue while the
    consumer polls that queue on a timeout and answers the cancel flag between
    polls. On cancellation the consumer raises immediately and the worker is
    left to finish into a queue nobody reads. The abandoned request costs one
    connection until the provider is done with it, which is the price of
    answering the user now rather than whenever the model gets around to it.

    An exception raised by the producer is carried across the thread boundary
    and re-raised here: moving iteration onto a worker must not turn a provider
    error into silence.
    """
    import queue as _queue
    import threading as _threading

    handoff: _queue.Queue = _queue.Queue()
    done = object()

    def _pump():
        try:
            for chunk in chunks:
                handoff.put((None, chunk))
        except BaseException as exc:  # noqa: BLE001 — re-raised in the consumer
            handoff.put((exc, None))
        finally:
            handoff.put((None, done))

    # The provider's generator runs on the worker, so it carries this turn's trace (its session id
    # among it): a routing row written inside the stream names the conversation, not ``anonymous``.
    from axiom.infra.trace import carry_trace

    worker = _threading.Thread(target=carry_trace(_pump), daemon=True)
    worker.start()

    while True:
        try:
            error, item = handoff.get(timeout=poll)
        except _queue.Empty:
            # Only when there is nothing to hand on. A chunk the provider
            # already produced is delivered first, because the surrounding
            # contract is that a produced chunk is never lost to a race with
            # cancellation or the clock — the consumer's own polls decide what
            # to do about it afterwards. This wrapper's job is narrower: stop
            # *waiting* forever on a provider that has not spoken yet.
            if cancel_event.is_set():
                raise ChatTurnCancelled("Turn cancelled by user")
            continue
        if error is not None:
            raise error
        if item is done:
            return
        yield item


class ChatTurnDeadlineExceeded(Exception):
    """Raised inside a turn that has used up its wall-clock budget.

    Deliberately not a ``ChatTurnCancelled``: nobody interrupted, the clock
    ran out, and a handler for one must never swallow the other. ``turn``
    catches this and returns ``DEADLINE_MESSAGE`` rather than raising, so a
    caller sees a message for a timeout and an exception for an interruption.
    """


def _wall_clock() -> datetime:
    """The current time, aware. One seam, so a test can pin "today"."""
    return datetime.now(UTC)


#: Setting that selects the cache-stable request layout (RS-P8, ADR-272 D2). Ships off.
STABLE_LAYOUT_SETTING = "chat.prompt.stable_layout"


def _stable_layout_enabled() -> bool:
    """``chat.prompt.stable_layout``; any settings trouble reads as off, today's layout."""
    try:
        from axiom.extensions.builtins.settings.store import SettingsStore

        value = SettingsStore().get(STABLE_LAYOUT_SETTING, False)
    except Exception:  # noqa: BLE001 - the layout never costs a turn
        return False
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return value is True


def _add_turn_note(system: str, tail: str, note: str, stable_layout: bool) -> tuple[str, str]:
    """``(system, tail)`` with ``note`` appended to the tail in the stable layout, else to the system."""
    if not note:
        return system, tail
    return (system, tail + note) if stable_layout else (system + note, tail)


def _with_turn_tail(message: dict[str, Any], tail: str, kind: str) -> dict[str, Any]:
    """``message`` (the newest user turn) with the labelled ``tail`` after the person's words.

    Anthropic format: a separate text content block, so a marker can later sit before it. Any other
    format: the tail is appended to the text (a string stays a string; a list, as with images,
    gets one more text part). The stored session is never touched.
    """
    content = message.get("content", "")
    if kind == "anthropic" or isinstance(content, list):
        blocks = (
            [{"type": "text", "text": content}] if isinstance(content, str) else list(content)
        )
        blocks.append({"type": "text", "text": tail})
        return {**message, "content": blocks}
    return {**message, "content": f"{content}\n\n{tail}"}


def current_time_line(now: datetime | None = None) -> str:
    """What the model is told about the current date and time.

    Without it a model resolves "last week" against whatever year its training
    suggests: asked on 2026-11-10 how the last week went, a chat queried
    2026-03-08 to 03-15 and reported that week as last week.
    """
    now = now or _wall_clock()
    local = now.astimezone()
    zone = local.tzname() or "local"
    return (
        f"Current date and time: {now:%A %Y-%m-%d %H:%M} UTC "
        f"({local:%Y-%m-%d %H:%M} {zone}, this node's local time). Resolve relative "
        'dates such as "today", "yesterday" or "last week" from this, pass the '
        "resulting dates to tools explicitly, and say which dates you used."
    )


def _now() -> float:
    """Read the monotonic clock.

    One seam, so a test can drive a turn past its deadline without sleeping.
    """
    return time.monotonic()


def _wrap_up_reserve(deadline: float, slowest_round: float) -> float:
    """Seconds held back at the end of a turn for the model to answer in.

    Below this much remaining, the loop stops offering tools so the model
    synthesizes an answer from what it already gathered instead of opening a
    tool round it has no time to finish and being cut off mid-thought.

    "Too little time" is judged from the turn's own behaviour: enough for
    another round as slow as the slowest one this turn has already run. Before
    any round has finished there is nothing to measure, so a fixed share of the
    whole budget stands in, and that share is also the floor once measurements
    exist, because a run of quick rounds says little about the next one.
    """
    return max(slowest_round, TURN_WRAP_UP_RESERVE * deadline)


def _raise_if_out_of_time(scope: ChatScope) -> None:
    """Raise ``ChatTurnDeadlineExceeded`` once ``scope``'s turn is out of time.

    A scope with no deadline never raises, which is what makes an unbounded
    conversation behave exactly as it did before deadlines existed.
    """
    remaining = scope.time_remaining(_now())
    if remaining is not None and remaining <= 0:
        raise ChatTurnDeadlineExceeded(f"turn exceeded its {scope.turn_deadline}s budget")


class _ChunkNotifier:
    """Hands each streaming chunk to a scope's consumer, and absorbs its failures.

    The consumer belongs to whoever made the request and sits downstream of a
    network this process does not control: a browser reading server-sent
    events closes the tab and the next write raises. The turn is still worth
    finishing, because its answer goes into the session and its tool calls
    have already run, so a consumer that fails is reported and generation
    carries on rather than dying with it.

    Reported once per stream rather than once per chunk. A consumer that has
    gone away fails on every token, and one log line per token turns a
    disconnected browser into a denial of service against the log. The
    failure is never swallowed silently: the first one is logged with its
    traceback.

    ``close`` is the end-of-stream signal for a consumer that holds buffered
    state. It runs exactly once, from the streaming helper's ``finally``, so
    it happens whether the stream ended normally, was cancelled, or ran out
    of time. A consumer with no ``close`` is left alone.
    """

    def __init__(self, consumer: Callable[[StreamChunk], None] | None) -> None:
        self._consumer = consumer
        self._reported = False

    def __call__(self, chunk: StreamChunk) -> None:
        if self._consumer is None:
            return
        try:
            self._consumer(chunk)
        except Exception:
            self._report()

    def close(self) -> None:
        consumer, self._consumer = self._consumer, None
        close = getattr(consumer, "close", None)
        if close is None:
            return
        try:
            close()
        except Exception:
            self._report()

    def _report(self) -> None:
        if self._reported:
            return
        self._reported = True
        _log.warning(
            "chat stream consumer raised; the turn continues and further "
            "failures on this stream are not logged",
            exc_info=True,
        )



#: Said under the served facts when a model's reply contradicted what the server showed.
MODEL_SET_ASIDE = "(The model's reply was set aside: it did not use the data shown above.)"
#: A question that asks more than to be shown, plotted or tabulated: the model answers it.
_ASKS_MORE = re.compile(
    r"\?|\b(?:why|how|explain\w*|compar\w*|versus|vs|differ\w*|caus\w*|mean\w*|interpret\w*|analy[sz]\w*|"
    r"summar\w*|trend\w*|what|which|when|who|does|did|is|are|was|were|should|could|would|can)\b",
    re.IGNORECASE)
#: A reply that denies having the data or a tool, or invents a function call, beside a served block.
_DENIES = re.compile(
    r"\b(?:provided|available)\s+(?:tools?|functions?|json)\b|"
    r"\bdo(?:es)?\s+not\s+(?:have|include|contain)\s+(?:any\s+|a\s+|the\s+)?(?:data|access|functions?|tools?)\b|"
    r"\bdon'?t\s+have\s+(?:access|any\s+data|the\s+data|a\s+tool|a\s+function)\b|"
    r"\b(?:cannot|can't|can\s+not|unable\s+to)\s+(?:access|retrieve|find|read|show|query)\b|"
    r"\bhypothetical\s+function\b|```(?:json)?\s*\{\s*\"name\"|\bwhich\s+tool\b|\bspecify\s+(?:the\s+|which\s+)?tool\b",
    re.IGNORECASE)


def _asks_more(question: str) -> bool:
    """Whether a question asks more than to be shown its chart or table (why, compare, explain...)."""
    return bool(_ASKS_MORE.search(question or ""))


def _denies_served(text: str) -> bool:
    """Whether a reply denies having the data or a tool, or invents a function call."""
    return bool(_DENIES.search(text or ""))


def _served_a_block(scope: Any) -> bool:
    """Whether the server already sent this turn's chart or table (a prebuilt match drawn)."""
    led = getattr(scope, "prebuilt_chart", None)
    return isinstance(led, dict) and led.get("outcome") == "chart"


def _without_data_reads(all_tools: dict[str, Any], data_turn: Any) -> dict[str, Any]:
    """The tools with every data read taken out (the served reads and a bound turn's data tools)."""
    from axiom.extensions.builtins.charts.answer import is_data_read

    bound = set(getattr(data_turn, "data_tools", None) or ())
    return {n: t for n, t in all_tools.items() if not (is_data_read(n) or n in bound)}

def _timed_model(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Time a model call as step ``model``, and hand the turn's steps so far to the gateway's trace."""
    import functools

    @functools.wraps(fn)
    def inner(self: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            from .turn_timings import current

            rec = current()
            if rec is not None:
                self.gateway.note_steps(rec.snapshot())
        except Exception:  # noqa: BLE001 - tracing never costs a turn
            pass
        with _step("model"):
            return fn(self, *args, **kwargs)

    return inner


class ChatAgent:
    """Interactive agent with native tool calling and approval gates.

    Holds only what belongs to the process. Everything that belongs to a
    conversation is on a ``ChatScope``; the agent keeps one default scope for
    the surface that built it, and serves any number of others through the
    ``scope`` argument on ``turn``.
    """

    #: Agent attribute -> the ``ChatScope`` field it reads and writes. Every
    #: name here used to be instance state on the agent and is now a view of
    #: one conversation's state, so no caller had to change.
    SCOPED_ATTRIBUTES: dict[str, str] = {
        "session": "session",
        "permissions": "permissions",
        "gate": "gate",
        "last_turn_tools": "last_turn_tools",
        "_session_allowlist": "allowlist",
        "_session_mode": "session_mode",
        "_interaction_mode": "interaction_mode",
        "_pending_images": "pending_images",
        "_workspace_context": "workspace_context",
        "_last_retrieved": "last_retrieved",
        "_last_composer": "last_composer",
        "_turn_query": "turn_query",
        "_turn_start": "turn_start",
        "_cancel_event": "cancel_event",
    }

    session = _scoped("session", "The default scope's message history.")
    permissions = _scoped(
        "permissions",
        "The default scope's per-tool allow/ask/deny map. Set by the operator "
        "choosing 'A'/'D' at an approval prompt or via /permissions, and "
        "persisted to $AXI_STATE_DIR/tool_permissions.json.",
    )
    gate = _scoped("gate", "The default scope's approval gate.")
    last_turn_tools = _scoped(
        "last_turn_tools",
        "Names of the tools the default scope's most recent turn ran, in "
        "order. Read by the post-turn advisor hook; reset at every turn.",
    )
    _session_allowlist = _scoped(
        "allowlist", "Tools the default scope approved for the rest of its life."
    )
    _session_mode = _scoped("session_mode", "The default scope's routing tier hint (--mode flag).")
    _interaction_mode = _scoped("interaction_mode", "The default scope's ask/plan/agent mode.")
    _pending_images = _scoped(
        "pending_images",
        "Images queued by `/image <path>` for the default scope's next turn. "
        "Injected into the API messages list, not the session history, so "
        "storage stays text-only while the model sees the image.",
    )
    _workspace_context = _scoped("workspace_context", "The default scope's workspace brief.")
    _last_retrieved = _scoped(
        "last_retrieved", "Chunks retrieved for the default scope's in-flight turn."
    )
    _last_composer = _scoped(
        "last_composer", "PromptComposer from the default scope's last system prompt."
    )
    _turn_query = _scoped("turn_query", "The default scope's in-flight query.")
    _turn_start = _scoped("turn_start", "When the default scope's turn started.")
    _cancel_event = _scoped("cancel_event", "Cancellation for the default scope's in-flight turn.")

    def __init__(
        self,
        gateway: Gateway | None = None,
        bus: EventBus | None = None,
        session: Session | None = None,
        render: RenderProvider | None = None,
        permissions: ToolPermissions | None = None,
        approval_policy: ApprovalPolicy | None = None,
    ):
        self.gateway = gateway or Gateway()
        self.bus = bus or EventBus()
        self.usage = UsageTracker()
        try:  # a resumed session keeps its per-turn usage, so /stats and `--stats <session>` can read it back
            kept = (getattr(session, "context", None) or {}).get(USAGE_CONTEXT_KEY)
            if kept:
                self.usage = UsageTracker.from_dict(kept)
        except Exception:  # noqa: BLE001 - unreadable saved usage is dropped, never a reason not to start
            self.usage = UsageTracker()
        # The conversation this agent runs when a caller passes no scope. A
        # terminal never passes one, so this is the whole of its state. Its
        # permission map is the operator's persisted file (a bare ChatScope
        # starts in memory instead) unless a caller injects its own.
        self._default_scope = ChatScope(
            session=session or Session(principal_id=_local_principal()),
            permissions=(
                permissions if permissions is not None else ToolPermissions.load_default()
            ),
        )
        self._render = render
        # How this surface answers the approval gate. Left unset, a pending
        # write prompts an operator exactly as it always has. Set, the policy
        # decides instead and nothing prompts, which is how a surface with no
        # keyboard declares itself. The platform never infers this from
        # ``isatty`` or any other property of the process.
        self._approval_policy = approval_policy
        self._router = QueryRouter()
        # Backward-compat: bare callback for tests
        self._renderer_callback: Callable[[Iterator[StreamChunk]], str] | None = None
        # RAG store — lazily initialized if rag.database_url is configured
        self._rag_store: Any | None = None
        self._rag_init_attempted = False

    @property
    def scope(self) -> ChatScope:
        """The conversation this agent runs when a caller passes no scope."""
        return _active_scope(self, None)

    def cancel(self, *, scope: ChatScope | None = None) -> None:
        """Signal cancellation of the in-flight turn in ``scope``."""
        _active_scope(self, scope).cancel_event.set()

    def is_cancelled(self, *, scope: ChatScope | None = None) -> bool:
        """Return True if a cancellation has been requested for ``scope``."""
        return _active_scope(self, scope).cancel_event.is_set()

    def reset_cancel(self, *, scope: ChatScope | None = None) -> None:
        """Clear ``scope``'s cancellation flag before starting a new turn."""
        _active_scope(self, scope).cancel_event.clear()

    def allowlisted_tools(self, *, scope: ChatScope | None = None) -> list[str]:
        """Return sorted list of tools ``scope`` always approves."""
        return sorted(_active_scope(self, scope).allowlist)

    def revoke_allowlist(
        self, tool_name: str | None = None, *, scope: ChatScope | None = None
    ) -> None:
        """Remove a tool from ``scope``'s allowlist, or clear all if None."""
        allowlist = _active_scope(self, scope).allowlist
        if tool_name is None:
            allowlist.clear()
        else:
            allowlist.discard(tool_name)

    def set_renderer(self, callback: Callable[[Iterator[StreamChunk]], str]) -> None:
        """Set a streaming renderer callback (backward-compat)."""
        self._renderer_callback = callback

    def set_render_provider(self, render: RenderProvider) -> None:
        """Set the render provider for rich output."""
        self._render = render

    @property
    def approval_policy(self) -> ApprovalPolicy | None:
        """The declared approval policy, or ``None`` while approvals prompt."""
        return self._approval_policy

    def set_approval_policy(self, policy: ApprovalPolicy | None) -> None:
        """Declare how this surface answers approvals.

        A policy decides without asking anyone, so a surface with no operator
        stops depending on a prompt. ``None`` restores the interactive path.
        """
        self._approval_policy = policy

    INTERACTION_MODES = ("ask", "plan", "agent")

    def set_interaction_mode(self, mode: str, *, scope: ChatScope | None = None) -> None:
        """Set ``scope``'s chat interaction mode.

        - ``ask``  : single completion, no tools at all (Q&A only)
        - ``plan`` : tools listed but model directed to plan-then-stop
        - ``agent``: full autonomous tool-use loop (default)
        """
        if mode not in self.INTERACTION_MODES:
            raise ValueError(
                f"unknown interaction mode {mode!r} (expected one of {self.INTERACTION_MODES})"
            )
        _active_scope(self, scope).interaction_mode = mode

    def request_next_turn_mode(self, mode: str, *, scope: ChatScope | None = None) -> None:
        """Run the next turn in ``mode`` and then return to the standing mode (unchanged)."""
        if mode not in self.INTERACTION_MODES:
            raise ValueError(
                f"unknown interaction mode {mode!r} (expected one of {self.INTERACTION_MODES})"
            )
        _active_scope(self, scope).next_turn_mode = mode

    def _begin_turn_mode(self, *, scope: ChatScope | None = None) -> str:
        """Resolve and record the mode of the turn starting now, consuming a one-shot request."""
        scope = _active_scope(self, scope)
        mode = scope.next_turn_mode or scope.interaction_mode
        scope.next_turn_mode = ""
        scope.turn_mode = mode
        return mode

    def turn(
        self,
        user_input: str,
        stream: bool = True,
        *,
        raw: bool = False,
        scope: ChatScope | None = None,
    ) -> str:
        """Process one user turn in ``scope`` and return the assistant response.

        ``scope`` is the conversation this turn belongs to. Passed, the turn
        reads and writes that scope and nothing else: a worker serving many
        people builds one per request and no answer given in one can reach
        another. Omitted, the turn runs in the agent's default scope, which is
        what a terminal has always done.

        Thin wrapper that applies any per-prompt provider override
        (spec-chat-model-picker §3) before dispatching to the impl. The
        override is restored when the turn finishes, success or failure.
        """
        from axiom.chat.picker import apply_per_prompt_override

        scope = _active_scope(self, scope)
        # A release of a held question (a button's prompt, or the command typed) is answered here,
        # deterministically, on every surface: the model never sees it, and nothing held is said so.
        from . import held_question

        action = held_question.release_action(user_input) if not raw else None
        if action is not None:
            released = held_question.release(scope, action)
            if released.prompt is None:
                return self._say(released.text, scope=scope, stream=stream)
            user_input = released.prompt
        self.reset_cancel(scope=scope)
        scope.last_turn_tools = []
        scope.answered_turn_tools = []
        scope.failed_turn_tools = []
        scope.last_reasoning = ""
        scope.last_reasoning_only = False
        from . import view_drive
        from .checkpoints import turn_binding

        scope.ui_commands = []
        scope.drive_said = []
        scope.chart_reads = []
        scope.prebuilt_chart = None
        scope.chart_progress = None
        scope.served_reads = []
        scope.answer_footer = ""
        scope.answer_facts = ""
        scope.answered_by_reads = False
        scope.resolution = None
        scope.answer_lead = ""
        scope.lead_streamed = False
        scope.answer_flagged = ""
        from axiom.infra.trace import session_scope

        # The ui_* tools validate against THIS turn's view; the tool dispatcher has no scope.
        active = view_drive.ACTIVE_SCOPE.set(scope)
        conversation_id = getattr(scope.session, "session_id", "") or ""
        # Every step of the turn is timed (ST-3); a surface that opened the turn first (the web
        # route) owns it and this joins, so there is one timings line per turn.
        timing = _timed_turn(scope.session)
        timing.__enter__()
        _prior = (getattr(scope.session, "context", None) or {}).get("turn_data")
        if isinstance(_prior, dict):  # the last turn's retrieval kind is not this one's
            _prior.pop("retrieval", None)
        try:
            # The conversation id reaches the gateway for this turn only (#2226), on every surface,
            # and is unbound when the turn ends so the next request on this worker never sees it.
            # One binding per turn: file writes the tools make inside it are checkpointed for /diff and /undo.
            from axiom.llm import local_only, provenance
            from axiom.llm.router import LOCAL_ONLY_MODES

            # A local-only conversation is local-only for every call its turn makes (ADR-293), and the
            # turn records where its content came from, so a labelled source keeps it local (ADR-304).
            with session_scope(conversation_id), turn_binding(conversation_id, strict=False), \
                    local_only.scoped(scope.session_mode in LOCAL_ONLY_MODES
                                      or bool(scope.answer_on_site and scope.answer_on_site == user_input)), \
                    provenance.turn(conversation_id):
                with apply_per_prompt_override(user_input, self.gateway) as picker:
                    if picker.error_message:
                        return picker.error_message
                    return self._turn_impl(
                        picker.stripped_prompt, stream=stream, raw=raw, scope=scope
                    )
        finally:
            view_drive.ACTIVE_SCOPE.reset(active)
            timing.__exit__(None, None, None)

    def _turn_impl(
        self,
        user_input: str,
        stream: bool = True,
        *,
        raw: bool = False,
        scope: ChatScope | None = None,
    ) -> str:
        """Process one user turn and return the assistant response.

        Multi-turn tool-use loop:
        1. Add user message to session
        2. Build messages + system prompt
        3. Call Gateway with tools
        4. If tool_use in response: execute, store results, loop
        5. Return final text response

        When ``raw=True`` (the benchmarking bypass for Issue 2):

        - the system prompt is empty (no identity, policies, RAG, CLAUDE.md);
        - messages contain only the single user turn;
        - no tools are exposed (single gateway call, no tool-use loop);
        - the session is not mutated (fully ephemeral — no pollution of
          durable history with benchmark traffic).

        The routing-classifier audit log still fires under ``raw=True`` —
        that's metadata, not augmentation. Default is ``raw=False``.

        The loop runs at most ``scope.max_tool_rounds`` rounds and, when the
        scope carries a deadline, stops once ``scope.turn_deadline`` seconds
        have passed. A budget that could not run a turn raises ``ValueError``
        before any model call is made.
        """
        scope = _active_scope(self, scope)

        # --- imported-session hold: content read from another harness has no classification, so it does
        # not go to a cloud or remote provider until the person confirms it (/renew confirm-tier).
        from .commands_ext.renew_sources import send_refusal

        held = send_refusal(scope.session, self.gateway)
        if held:
            return held

        # --- self-knowledge fast path (deterministic, no model round trip) ---
        # A question about THIS node is answered from the live registries in
        # milliseconds — the same doctrine as the oversight courier
        # (deterministic to the words). Carrying the facts in the system
        # prompt is necessary but NOT sufficient: observed live, a small
        # model with a long tool list still wandered off and spent two
        # minutes. This runs BEFORE classification and budget validation
        # because it spends no model tokens and needs no retrieval.
        # Precision-first: an uncertain match returns None and the turn
        # proceeds normally, with the facts still in the prompt.
        if not raw:
            # Asked to update this install: a change, so it goes through the approval gate, here, on
            # this machine. (A bound laptop's model is the node's and ignores a client's tools, so the
            # model is not how this reaches the right install.)
            try:
                from axiom.extensions.builtins.status.selfanswer import wants_update

                _wants_update = wants_update(user_input)
            except Exception:  # noqa: BLE001
                _wants_update = False
            if _wants_update:
                return self._confirmed_update_turn(user_input, stream, scope=scope)
            try:
                from axiom.extensions.builtins.status.selfanswer import (
                    answer_with_source,
                )

                with _step("self_answer"):
                    _found = answer_with_source(user_input)
                _self_answer, _self_source = _found if _found else (None, "")
            except Exception:  # noqa: BLE001 — never break a turn for this
                _self_answer, _self_source = None, ""
            if _self_answer:
                # Say what answered: this reply came from the node's own facts, not a model, and
                # a surface (the one-shot JSON, the eval) lists it with the tools that ran.
                _ctx = getattr(scope.session, "context", None)
                if isinstance(_ctx, dict):
                    _ctx["turn_data"] = {"self_answered_by": _self_source}
                scope.session.add_message("user", user_input)
                scope.session.add_message("assistant", _self_answer)
                if stream:
                    from axiom.llm.gateway import StreamChunk

                    chunk = StreamChunk(type="text", text=_self_answer)
                    try:
                        if self._render:
                            self._render.stream_text(iter([chunk]))
                        elif self._renderer_callback:
                            self._renderer_callback(_self_answer)
                        if getattr(scope, "on_chunk", None):
                            scope.on_chunk(chunk)
                    except Exception:  # noqa: BLE001 — the answer still returns
                        _log.debug("self-answer render failed", exc_info=True)
                self._emit_self_answer_status(_self_source)
                return _self_answer

        scope.validate_budgets()

        # Classify before adding to session so context window = prior turns only
        with _step("route"):
            routing = self._router.classify(
                user_input,
                session_mode=scope.session_mode,
                context=scope.session.messages[-10:],
                origin=getattr(scope, "request_origin", "person"),
            )
        # The classifier holds, never reroutes (local-only, ADR-293): a confident verdict on
        # a session nobody declared waits for the person; the held question goes nowhere meanwhile.
        if scope.answer_on_site and scope.answer_on_site == user_input:
            # The person chose the on-site model for this held question: local, whatever this
            # classification said, once.
            routing = RoutingDecision(
                tier=RoutingTier.EXPORT_CONTROLLED,
                reason=_ANSWERED_ON_SITE,
                classifier="session",
            )
        elif routing.hold:
            if scope.send_anyway and scope.send_anyway == user_input:
                routing = RoutingDecision(
                    tier=RoutingTier.PUBLIC,
                    reason=_SENT_ANYWAY,
                    classifier="session",
                )
            else:
                # A prebuilt chart is drawn from this node's own served data and sends nothing to
                # any model, so a held question still gets its picture; only the model waits.
                self._begin_prebuilt_chart(user_input, scope=scope, announce=False)
                return self._hold_turn(user_input, routing, scope=scope, stream=stream)
        scope.send_anyway = ""
        scope.answer_on_site = ""
        routing_tier = routing.tier.value
        try:
            from .where import note_content_tier

            # An unchecked verdict routed local is not a finding about the content: the session's
            # content tier stays what was examined.
            if routing.basis != "unchecked":
                note_content_tier(scope.session, routing_tier)
        except Exception:  # noqa: BLE001 - tracking the tier must never block a turn
            pass
        if routing.tier == RoutingTier.PUBLIC and routing.reason.startswith(_SENT_ANYWAY):
            # The person's recorded determination meets the tripwire part of proof of public (ADR-304).
            from axiom.llm import provenance

            provenance.note_verdict("send_anyway")

        # Audit log — record routing decision (no plaintext).
        # Fires in BOTH normal and raw modes; the audit is metadata, not
        # augmentation.
        try:
            from axiom.infra.routing_audit import hash_query, log_routing_decision

            log_routing_decision(
                session_id=getattr(scope.session, "session_id", "") or "",
                query_hash=hash_query(user_input),
                tier=routing_tier,
                classifier=routing.classifier,
                provider=getattr(self.gateway, "_provider_override", ""),
                matched_terms=routing.matched_terms,
                reason=routing.reason,
            )
        except Exception:
            pass  # audit is best-effort; never block the chat loop

        # ---- raw bypass --------------------------------------------------
        # Single-shot, ephemeral, no augmentation. Used by benchmark
        # harnesses to compare wrapped vs. naked model output.
        self.usage.begin_turn()
        self._decide_effort(user_input, scope=scope)
        if raw:
            with self._with_effort(scope=scope):
                return self._raw_turn(
                    user_input,
                    routing_tier=routing_tier,
                    routing_decision=routing,
                    reasoning_effort=scope.reasoning_effort or None,
                )

        scope.session.add_message("user", user_input)

        # Stash for T0-1 retrieval audit log (written at turn completion).
        scope.turn_query = user_input
        scope.turn_start = _now()

        # A request to set a setting of a chart on the person's screen is answered by this turn
        # itself (below): it is not a question a chart answers, so no chart leads it.
        sets_a_setting = self._asks_a_chart_setting(user_input, scope=scope)
        # A question a prebuilt chart already answers gets that chart now, as the answer's first
        # event, before anything slower (retrieval, the model) is started.
        chart_note = "" if sets_a_setting else self._begin_prebuilt_chart(user_input, scope=scope)

        system = self._build_system_prompt(scope=scope)
        # The cache-stable layout (RS-P8): what changes per request rides as a tail on the newest
        # user turn, so the system prompt and the history are the same from turn to turn. Off by
        # default; with it off `tail` stays "" and every line below behaves as it always has.
        stable_layout = _stable_layout_enabled()
        tail = ""
        if stable_layout and scope.last_composer is not None:
            parts = scope.last_composer.render_parts()
            system, tail = parts.system, parts.tail
        messages = self._build_messages(scope=scope)
        all_tools = get_all_tools()
        # A DELEGATED turn runs with the addressed agent's own toolset, not the
        # caller's. Without this the namespace was decoration: the delegate got
        # the expert's persona and every tool the platform has, so asking a
        # read-only agent a question handed it the vault and the release verbs.
        # That is the confused deputy — a caller reaches capabilities it does
        # not hold by routing a request through someone who does.
        #
        # Unknown-namespace is NOT fail-open. A namespace matching nothing
        # yields an empty toolset, so a typo produces an agent that cannot act
        # rather than one that can do anything.
        if getattr(scope, "agent_namespace", ""):
            all_tools = _tools_in_namespace(
                all_tools,
                scope.agent_namespace,
                requester=getattr(scope, "agent_requester", ""),
                standing=_standing_approvals(self._approval_policy),
            )
        # What "this", "that" and "the previous one" point to, decided before the model from the
        # person's screen and what earlier answers showed (referents). A close call is a question
        # to the person, answered here: nothing is read and no model is asked until they pick.
        asked = self._resolve_referents(user_input, messages, scope=scope, stream=stream)
        if asked is not None:
            return asked
        # In the web app: a clear request to change the screen is planned here, before the model,
        # because a model that runs its own verbs ignores the tools a client offers. When the
        # planner answered, the ui_* tools are withheld so a command is never sent twice;
        # otherwise the tools the view accepts are offered.
        drive_note = self._begin_drive(user_input, all_tools, scope=scope)
        if scope.drive_said:
            # The planner already knows what changed and what it was, or why nothing did. The turn
            # says so in those words and asks no model: a model adds a way to say it wrong, and a
            # turn whose model failed never finished, so the page never applied what it was sent.
            return self._say_setting(scope=scope, stream=stream)
        # Bound to a site node: data questions go through the node's data tools, and the tools
        # are chosen to fit the model's context when it cannot hold them all.
        data_turn, all_tools = self._begin_data_turn(
            user_input, all_tools, system + tail, messages, scope=scope
        )
        if _served_a_block(scope):
            # The server already showed this turn's data (a prebuilt chart or table) and handed the
            # model its facts. The model describes it: no data read is offered to fetch the same
            # data again, and the turn is not one a read must back (it was measured, by the block).
            all_tools = _without_data_reads(all_tools, data_turn)
            data_turn = None
            context = getattr(scope.session, "context", None)
            if isinstance(context, dict):
                context.setdefault("turn_data", {})["measured"] = True
        # A per-turn note goes where the layout says: the end of the system prompt as always, or,
        # in the stable layout, the turn tail.
        if data_turn is not None:
            system, tail = _add_turn_note(system, tail, data_turn.rule(), stable_layout)
        system, tail = _add_turn_note(system, tail, drive_note, stable_layout)
        system, tail = _add_turn_note(system, tail, chart_note, stable_layout)
        if scope.resolution is not None and scope.resolution.subject is not None:
            system, tail = _add_turn_note(system, tail, scope.resolution.facts(), stable_layout)
        tools = get_tool_definitions(all_tools)
        if stable_layout:
            # One fixed order for every turn of the conversation, so the tools never break the prefix.
            tools = sorted(tools, key=lambda t: t["function"]["name"])

        # Inject queued image attachments into the just-added user message.
        # Session storage stays text-only; only the API call sees the bytes.
        if scope.pending_images and messages and messages[-1].get("role") == "user":
            from .attachments import build_user_message, detect_provider_kind

            provider = predicted_provider(self.gateway)
            kind = detect_provider_kind(provider) if provider else "openai"
            last_text = messages[-1].get("content", "")
            if isinstance(last_text, str):
                messages[-1] = build_user_message(last_text, scope.pending_images, kind)
            scope.pending_images = []

        # Apply interaction mode (ask/plan/agent) — see set_interaction_mode.
        turn_mode = self._begin_turn_mode(scope=scope)
        if turn_mode == "ask":
            tools = None  # no tool surface; pure Q&A turn
        elif turn_mode == "plan":
            # Build comma-joined list of tool names for the system prompt,
            # then strip tools from the API call so no tool_use blocks fire.
            all_tool_names = ", ".join(t["function"]["name"] for t in (tools or []))
            system, tail = _add_turn_note(system, tail, (
                "\n\n--- PLAN MODE ---\n"
                "You are in PLAN mode. Produce a numbered plan describing what "
                "you would do, which tools you would call (by name) and in what "
                "order, and what the user should review before approval. "
                "DO NOT call any tools in this turn — output the plan as text only. "
                f"Available tools you can name in the plan: {all_tool_names}\n"
                "End with a single line: `Reply 'go' (or switch to agent mode) to execute.`"
            ), stable_layout)
            tools = None  # hard-strip: prevent any tool_use blocks in plan mode

        self.usage.note_overhead(
            system_chars=len(system) + len(tail),
            tools_chars=len(json.dumps(tools, default=str)) if tools else 0,
            tool_count=len(tools or []),
        )

        # A question naming a promoted verb runs it before the model answers: the verb is the
        # answer's source, whether or not the model would have called it. A node's model that
        # runs its own verbs ignores the tools a client offers, so asking it to was not enough.
        if data_turn is not None and data_turn.named_tool and tools:
            from .bound_tools import precall_block

            planned = CompletionResponse(text="", tool_use=[precall_block(data_turn.named_tool)])
            results = self._process_tool_calls(planned, all_tools, scope=scope)
            self._record_tool_round(planned, results, messages, scope=scope)

        # A turn whose words resolved to a subject reads that subject: its window, its channels,
        # its site. The read-today default never runs for it (below).
        resolved = scope.resolution is not None and scope.resolution.subject is not None
        if resolved and tools:
            system, tail = _add_turn_note(
                system, tail, self._read_subject(user_input, all_tools, messages, scope=scope),
                stable_layout,
            )
            if scope.answered_by_reads:
                tools = None
        # A question about the focused chart is answered from that chart's own series, read
        # before the model answers, so the number is a measurement and says where it came from.
        if scope.view_context is not None and tools and not resolved:
            system, tail = _add_turn_note(
                system,
                tail,
                self._read_focused_chart(user_input, all_tools, messages, scope=scope),
                stable_layout,
            )
        # A bound data question that names a channel the site has, where nothing has read it yet:
        # read it here. A node whose model has no tools for this site answers nothing otherwise.
        if (
            data_turn is not None
            and data_turn.is_data
            and tools
            and not scope.answer_footer
            and not data_turn.named_tool
            and not resolved
        ):
            system, tail = _add_turn_note(
                system,
                tail,
                self._read_named_series(
                    user_input, all_tools, messages, scope=scope, site=data_turn.site
                ),
                stable_layout,
            )
            if scope.answered_by_reads:
                # The chart is drawn from what was just read; the model only describes it. About a
                # hundred tool definitions were most of the prompt and invited a second, wrong read.
                tools = None

        # The tail goes on the newest user turn once, here, after every note above has joined it.
        # It stays on that turn for every round of the loop (tool results come after it), and the
        # session, which holds the person's words only, never sees it.
        if tail:
            from .attachments import detect_provider_kind

            for index in range(len(messages) - 1, -1, -1):
                if messages[index].get("role") == "user":
                    kind = detect_provider_kind(predicted_provider(self.gateway))
                    messages[index] = _with_turn_tail(messages[index], tail, kind)
                    break

        # The answer's first line says what the turn used; streamed, it goes out before the model's words.
        if scope.answer_lead and stream and (self._render or self._renderer_callback or scope.on_chunk):
            self._say(scope.answer_lead + "\n\n", scope=scope, stream=True)
            scope.lead_streamed = True

        response = None
        nudged = False
        max_rounds = scope.max_tool_rounds
        slowest_round = 0.0
        for _round in range(max_rounds):
            # A round that starts after the user cancelled must not start at
            # all — the same rule the deadline check below already applies.
            #
            # Without this, cancellation was only ever read between streaming
            # chunks and between tool executions. Only round 0 streams (see
            # ``use_stream`` below), so once a turn made a tool call nothing
            # read the flag again and Ctrl+C did nothing for the rest of the
            # turn. A single in-flight provider call still cannot be
            # interrupted from outside; the round is the granularity a
            # tool-using turn actually has.
            if scope.cancel_event.is_set():
                raise ChatTurnCancelled("Turn cancelled by user")

            # A round that starts after the deadline must not start at all.
            round_started = _now()
            remaining = scope.time_remaining(round_started)
            if remaining is not None and remaining <= 0:
                return self._out_of_time(
                    response, scope=scope, routing_tier=routing_tier, question=user_input
                )

            # First round streams to show immediate output.
            # Subsequent rounds (after tool results) use non-streaming to
            # prevent the model from re-rendering text it already showed.
            # A turn the server already answered with a block is rendered whole, so a reply that
            # contradicts the block can be set aside before anybody reads it.
            served = _served_a_block(scope)
            use_stream = stream and _round == 0 and not self._answers_whole() and not served

            # On the final allowed round, withhold the tool surface so the
            # model is forced to synthesize a text answer from everything it
            # has already retrieved — rather than requesting yet another tool
            # call, exhausting the loop, and returning the apology fallback as
            # if it were a real answer.
            #
            # Running low on time does the same thing for the same reason: a
            # tool round started with no time to finish it ends as a cut-off
            # turn, where wrapping up now ends as an answer.
            is_final_round = _round == max_rounds - 1
            out_of_time_for_tools = remaining is not None and remaining <= _wrap_up_reserve(
                scope.turn_deadline or 0.0, slowest_round
            )
            round_tools = None if (is_final_round or out_of_time_for_tools) else tools

            try:
                # Stream only when something is watching. A chunk consumer on
                # the scope counts: a serving surface installs one and no
                # renderer at all, and without this it would take the
                # non-streaming path and the consumer would never fire.
                if served and scope.answer_facts and not _asks_more(user_input):
                    # Asked only to be shown: what was shown, in one sentence, is the answer.
                    response = CompletionResponse(text=scope.answer_facts, provider="served", success=True)
                elif (
                    use_stream
                    and not is_final_round
                    and self.gateway.available
                    and (self._render or self._renderer_callback or scope.on_chunk)
                ):
                    with self._with_effort(scope=scope):
                        response = self._streaming_turn(
                            messages, system, round_tools, routing_tier, scope=scope
                        )
                elif self.gateway.available:
                    with self._with_effort(scope=scope):
                        response = self._non_streaming_turn(
                            messages,
                            system,
                            round_tools,
                            routing_tier,
                            routing_decision=routing,
                            reasoning_effort=scope.reasoning_effort or None,
                        )
                else:
                    response = self._legacy_turn(
                        user_input, system + (f"\n\n{tail}" if tail else ""), scope=scope
                    )
            except ChatTurnDeadlineExceeded:
                # The clock ran out mid-round. Nobody interrupted, so this
                # ends as a message rather than as a cancellation.
                return self._out_of_time(
                    response, scope=scope, routing_tier=routing_tier, question=user_input
                )
            except ChatTurnCancelled:
                raise
            except Exception as exc:  # noqa: BLE001 - re-raised unless a chart already answers
                if not scope.prebuilt_chart:
                    raise
                # No model answered a question whose chart is already on the page: the answer
                # is that chart and what it shows, never an error.
                _log.warning("no model answered a turn a prebuilt chart leads: %s", exc)
                response = CompletionResponse(text="", success=False, error=str(exc))

            if (
                scope.prebuilt_chart
                and not response.tool_use
                and scope.answer_facts
                and not (response.success and (response.text or "").strip())
            ):
                response.text = scope.answer_facts
                if use_stream and self._render:
                    from axiom.infra.gateway import StreamChunk as _Facts

                    self._render.stream_text(iter([_Facts(type="text", text=scope.answer_facts)]))

            slowest_round = max(slowest_round, _now() - round_started)

            # Every round's reasoning, in order, for a surface that shows it; the answer is untouched.
            reasoning = getattr(response, "reasoning", "")
            if isinstance(reasoning, str) and reasoning:
                scope.last_reasoning = "\n\n".join(
                    r for r in (scope.last_reasoning, reasoning) if r
                )
            scope.last_reasoning_only = getattr(response, "reasoning_only", False) is True

            # Record usage for this API call
            self._record_usage(response, latency_ms=(_now() - round_started) * 1000.0)
            if data_turn is not None and getattr(response, "served_verbs", None):
                scope.session.context.setdefault("turn_data", {}).setdefault(
                    "served_verbs", []
                ).extend(response.served_verbs)

            # A turn the server answered with a block: a reply denying the data or a tool, or
            # inventing a function call, is set aside for the served facts (it never reads as
            # the answer, and a call it invents is not recovered: the data is already shown).
            if served and scope.answer_facts and not response.tool_use and _denies_served(response.text or ""):
                response.text = f"{scope.answer_facts}\n\n{MODEL_SET_ASIDE}"
            # A provider may accept `tools` and ignore it, leaving the model to
            # improvise the protocol: it writes a fenced block naming a tool and
            # the turn ends with no tool calls and a paragraph that reads like an
            # answer. Recover what is runnable — validated against the tool table,
            # never against the text — so this works for every extension's tools
            # without per-extension wiring.
            # A response the gateway wrote because the call failed is not model
            # output, so there is no tool call in it to recover.
            if not response.tool_use and response.text and response.success:
                from axiom.extensions.builtins.chat.tool_call_recovery import (
                    looks_like_a_tool_attempt,
                    recover_tool_calls,
                )

                recovered = recover_tool_calls(response.text, all_tools or {})
                if recovered:
                    _log.info(
                        "recovered %d tool call(s) the model wrote as text (provider=%s model=%s)",
                        len(recovered),
                        response.provider,
                        response.model,
                    )
                    response.tool_use = recovered
                elif looks_like_a_tool_attempt(response.text, all_tools or {}):
                    # Nothing runnable — an invented tool, or a payload that
                    # will not parse. Serving this would describe an action
                    # that never happened, which is worse than saying so.
                    _log.warning(
                        "model attempted an unrunnable tool call (provider=%s model=%s)",
                        response.provider,
                        response.model,
                    )
                    message = self._unrunnable_tool_attempt(response, all_tools or {}, scope=scope)
                    self._emit_status(routing_tier=routing_tier)
                    return message

            # If no tool calls, we're done
            if not response.tool_use:
                if not use_stream and response.text:
                    # Not yet shown (only a first round streams): an opening that declines to
                    # share the model's reasoning is not part of the answer. Nobody asked for it.
                    from axiom.llm.reasoning import drop_reasoning_disclaimer

                    response.text = drop_reasoning_disclaimer(response.text)
                # An empty answer is not an answer. A node that suppressed its own reply sends
                # nothing; said plainly, a reader knows to ask again rather than wait.
                if data_turn is not None and response.success and not (response.text or "").strip():
                    # What this turn read itself still stands: the model added nothing to it.
                    response.text = scope.answer_facts or NODE_SENT_NOTHING.format(
                        where=data_turn.site or "the node"
                    )
                # A channel lookup that failed, and none that succeeded: what the model read or
                # recalled after it is a guess, so the turn says the lookup failed and serves
                # no values (no lead facts, no value cards). Only a round after a tool call gets
                # here with a failure, and those rounds do not stream.
                failed_closed = lookup_failed_closed(scope.failed_turn_tools, scope.answered_turn_tools)
                if failed_closed and response.success:
                    response.text = failed_closed
                    scope.answer_facts = ""
                    scope.served_reads = []
                if response.success and not (response.text or "").strip():
                    # No text at all is not an answer: say what happened, so nobody waits on a
                    # blank reply (a small model that fumbled every read ends exactly here).
                    response.text = scope.answer_facts or _nothing_came_back(scope.failed_turn_tools)
                    if use_stream and self._render:
                        from axiom.infra.gateway import StreamChunk as _Said

                        self._render.stream_text(iter([_Said(type="text", text=response.text)]))
                if data_turn is not None and data_turn.is_data and response.success and not failed_closed:
                    measured = data_turn.measured(
                        scope.answered_turn_tools,
                        scope.session.context.get("turn_data", {}).get("served_verbs", []),
                    )
                    if not measured and not nudged and round_tools and not use_stream:
                        # Once: ask again for the tool call, rather than serve a number from
                        # the model's memory as if it were read.
                        nudged = True
                        messages.append({"role": "user", "content": _DATA_NUDGE})
                        continue
                    scope.session.context.setdefault("turn_data", {})["measured"] = measured
                    if not measured and response.text:
                        from .bound_tools import NOT_A_MEASUREMENT

                        response.text = f"({NOT_A_MEASUREMENT})\n\n{response.text}"
                # A data answer reads as plain words: the site's labels for ids, no tool names, no
                # inline code, the site's clock. The machine detail stays in the turn's provenance.
                turn_data_now = (getattr(scope.session, "context", None) or {}).get("turn_data") or {}
                if response.success and response.text and (
                    (data_turn is not None and data_turn.is_data)
                    or scope.served_reads
                    or scope.answer_footer
                    or turn_data_now.get("measured")
                ):
                    response.text = _plain(scope, response.text)
                # The turn's own reads lead an answer that does not use them. A node's model can
                # ignore what it was handed and say it has no value; the reading still stands.
                if scope.answer_facts and response.text and scope.answer_facts not in response.text:
                    from .view_drive import uses_facts

                    if not uses_facts(response.text, scope.answer_facts):
                        response.text = f"{scope.answer_facts}\n\n{response.text}"
                        if use_stream and self._render:
                            from axiom.infra.gateway import StreamChunk as _Lead

                            self._render.stream_text(
                                iter([_Lead(type="text", text="\n\n" + scope.answer_facts)])
                            )
                # A value read from a span the chart hatches is named in words, so the answer
                # cannot read as if the line were continuous (MVP-18).
                marked = self._marked_spans_line(scope=scope)
                drawn = (scope.prebuilt_chart or {}).get("drawn")
                says = (scope.prebuilt_chart or {}).get("says") or (drawn,)
                if drawn and response.text and not all(s in response.text for s in says):
                    scope.answer_footer = f"{scope.answer_footer}\n\n{drawn}"
                if marked and response.text and marked not in response.text:
                    scope.answer_footer = f"{scope.answer_footer}\n\n{marked}"
                if scope.answer_footer and response.text:
                    response.text += scope.answer_footer
                    if use_stream and self._render:
                        from axiom.infra.gateway import StreamChunk as _Chunk

                        self._render.stream_text(
                            iter([_Chunk(type="text", text=scope.answer_footer)])
                        )
                # The first line says what the turn used (referents), whatever the model wrote first.
                if scope.answer_lead and response.text and not response.text.startswith(scope.answer_lead):
                    response.text = f"{scope.answer_lead}\n\n{response.text}"
                # If this was a non-streamed round, render the final text now
                if not use_stream and response.text and self._render:
                    shown = response.text
                    if scope.lead_streamed and shown.startswith(scope.answer_lead):
                        shown = shown[len(scope.answer_lead):].lstrip("\n")
                    self._render.render_message("assistant", shown)
                scope.session.add_message("assistant", response.text)
                self._note_subjects(user_input, scope=scope)
                self._schedule_session_index(scope=scope)
                self._emit_chart_suggestions(user_input, scope=scope)
                self._emit_served_values(scope=scope)
                self._emit_citations(scope=scope)
                self._emit_status(routing_tier=routing_tier)
                self._check_answer_provenance(response.text, scope=scope)
                self._log_rag_audit(response.text, scope=scope)
                self._log_prompt_observability(scope=scope)
                return response.text

            # Process tool calls, classified from the table the model was offered
            tool_results = self._process_tool_calls(response, all_tools, scope=scope)
            _note_failures(tool_results, scope)
            self._record_tool_round(response, tool_results, messages, scope=scope)

            # Rebuild messages for next round (trim for context window)
            messages = self._trim_messages(messages, system)

        # Exceeded max rounds
        fallback = lookup_failed_closed(scope.failed_turn_tools, scope.answered_turn_tools) or (
            (response.text if response else None)
            or (_nothing_came_back(scope.failed_turn_tools) if scope.failed_turn_tools else ROUNDS_EXHAUSTED_MESSAGE)
        )
        scope.session.add_message("assistant", fallback)
        self._schedule_session_index(scope=scope)
        # Every turn that reached a model ends with its footer, however it ended:
        # the footer is how the reader learns which model said this.
        self._emit_status(routing_tier=routing_tier)
        return fallback

    def _answers_whole(self) -> bool:
        """The provider is a site node, which buffers its gated answer and reports its verbs whole.

        A node's chat endpoint validates the complete answer before it sends any of it, so a
        stream brings nothing early, and the stream drops ``x_verbs_called``: a bound answer the
        node read with its own verbs was labelled "not a measurement". Asked whole, the verbs come
        back with the answer.
        """
        try:
            provider = self.gateway.preview_provider("any")
        except Exception:  # noqa: BLE001
            return False
        return getattr(provider, "placement", "") == "remote-node"

    @_timed("tool_select")
    def _begin_drive(
        self, user_input: str, all_tools: dict[str, ToolDef], *, scope: ChatScope
    ) -> str:
        """Plan the screen change a clear request asks for, or offer the ui_* tools. Web turns only."""
        from . import view_drive

        view = scope.view_context
        if not view or not view.get("actions"):
            return ""
        try:
            plan = view_drive.plan_ui_commands(user_input, view, view_drive.catalogue())
        except Exception as exc:  # noqa: BLE001 - a turn still runs without a plan
            _log.debug("view drive planner failed: %s", exc)
            plan = view_drive.Plan()
        scope.drive_said = list(plan.said)
        if plan.commands:
            emit = getattr(self._render, "render_ui_command", None)
            for command in plan.commands:
                scope.ui_commands.append(command)
                if callable(emit):
                    emit(command)
        else:
            all_tools.update(view_drive.ui_tools(view))
        return plan.note

    def _asks_a_chart_setting(self, user_input: str, *, scope: ChatScope) -> bool:
        """Whether this turn asks to set a setting of a chart on the person's screen. Web turns only."""
        from . import view_drive, view_settings

        view = scope.view_context
        if not view or "set_control" not in (view.get("actions") or []):
            return False
        try:
            return view_settings.plan(user_input.strip(), view_drive.graphs_of(view),
                                      view_drive.graph(view, view.get("focus"))) is not None
        except Exception as exc:  # noqa: BLE001 - a turn still runs without the check
            _log.debug("chart setting check failed: %s", exc)
            return False

    def _say_setting(self, *, scope: ChatScope, stream: bool) -> str:
        """End the turn with what the planner said of a chart's setting; no model is asked."""
        text = "\n".join(scope.drive_said)
        if self._render:
            if stream:
                from axiom.infra.gateway import StreamChunk as _Said

                self._render.stream_text(iter([_Said(type="text", text=text)]))
            else:
                self._render.render_message("assistant", text)
        scope.session.add_message("assistant", text)
        self._schedule_session_index(scope=scope)
        return text

    def _read_focused_chart(
        self,
        user_input: str,
        all_tools: dict[str, ToolDef],
        messages: list[dict[str, Any]],
        *,
        scope: ChatScope,
    ) -> str:
        """Read the focused chart's series with data.show and return the prompt block."""
        from axiom.infra.gateway import ToolUseBlock

        from . import view_drive

        calls = view_drive.focus_calls(
            user_input, scope.view_context, all_tools, earlier=_earlier_user_turns(messages)
        )
        if not calls:
            return ""
        planned = CompletionResponse(
            text="",
            tool_use=[
                ToolUseBlock(
                    tool_id=f"call_{uuid.uuid4().hex[:12]}", name=view_drive.SHOW_TOOL, input=call
                )
                for call in calls
            ],
        )
        before = len(scope.chart_reads)
        results = self._precall_reads(planned, all_tools, messages, scope=scope)
        # The question is about a chart already on screen: its reads are not a new chart.
        del scope.chart_reads[before:]
        summary = view_drive.summarize_focus(calls, results, scope.view_context)
        if summary is None:
            return ""
        scope.answer_footer = summary.footer
        scope.answer_facts = summary.facts
        scope.answered_by_reads = summary.answers_whole
        _keep_provenance(scope, summary)
        if summary.answers_whole:
            # The model only describes these reads, and their numbers are in the prompt. The full
            # rows (a day at five minutes is about 8k tokens a line) were most of what a small model
            # read before its first word. The chart and the session keep them; the model gets the facts.
            ids = {b.tool_id for b in planned.tool_use}
            compact = json.dumps(
                {
                    "ok": True,
                    "read": summary.facts,
                    "note": "the answer's chart is drawn from the full rows",
                }
            )
            for m in messages:
                if m.get("role") == "tool" and m.get("tool_call_id") in ids:
                    m["content"] = compact
        return summary.prompt

    def _resolve_referents(
        self, user_input: str, messages: list[dict[str, Any]], *, scope: ChatScope, stream: bool
    ) -> str | None:
        """Decide what the turn's words point at (``scope.resolution``) and its first line.

        Returns the turn's whole answer when the candidates are too close to pick between: a short
        question with the candidates as structured choices (a ``clarify`` frame), and no read, no
        tool and no model. ``None`` otherwise. Never raises: a resolver failure resolves nothing.
        """
        from . import referents as rf
        from . import view_drive
        from .subject_log import SubjectLog

        if scope.subject_log is None:
            scope.subject_log = SubjectLog()
        log = scope.subject_log
        question = user_input
        try:
            # A pick typed after a question ("the second one") chooses among the choices it offered,
            # and the question that was asked is the one answered.
            choices = log.pending()
            if choices:
                picked = next((m for m in rf.load_table().match(user_input) if m.phrase.family == "ordinal"), None)
                index = picked.phrase.arg("index") if picked else None
                if index is not None and int(index) < len(choices):
                    log.set_current(choices[int(index)].id, pinned=True)
                    earlier = _earlier_user_turns(messages)
                    question = earlier[-1] if earlier else user_input
            res = rf.resolve(question, scope.view_context, log, catalogue=view_drive.catalogue)
        except Exception as exc:  # noqa: BLE001 - a turn still runs without a resolution
            _log.debug("referent resolution failed: %s", exc)
            res = rf.Resolution()
        scope.resolution = res
        context = getattr(scope.session, "context", None)
        if isinstance(context, dict) and (res.forms or res.subject):  # content-free: families and an op
            context.setdefault("turn_data", {})["referents"] = {
                "forms": list(res.forms), "operation": res.operation, "confidence": round(res.confidence, 2),
                "source": res.subject.source if res.subject else "", "asked": bool(res.clarify)}
        if res.clarify:
            log.offer(res.alternatives)
            emit = getattr(self._render, "render_clarify", None)
            if callable(emit):
                emit(res.clarify)
            text = res.clarify["question"]
            self._say(text, scope=scope, stream=stream)
            if not stream and self._render:
                self._render.render_message("assistant", text)
            scope.session.add_message("assistant", text)
            return text
        if res.subject is not None:
            scope.answer_lead = res.lead()
        return None

    def _read_subject(
        self,
        user_input: str,
        all_tools: dict[str, ToolDef],
        messages: list[dict[str, Any]],
        *,
        scope: ChatScope,
    ) -> str:
        """Read the resolved subject (its window, channels and site) and return the prompt block."""
        from axiom.infra.gateway import ToolUseBlock

        from . import referents as rf
        from . import view_drive

        calls = rf.subject_calls(scope.resolution, user_input, all_tools)
        if not calls:
            return ""
        planned = CompletionResponse(
            text="",
            tool_use=[
                ToolUseBlock(tool_id=f"call_{uuid.uuid4().hex[:12]}", name=c["tool"], input=c["params"])
                for c in calls
            ],
        )
        results = self._precall_reads(planned, all_tools, messages, scope=scope)
        summary = view_drive.summarize_named(calls, results, scope.resolution.site)
        if summary is None:
            return ""
        scope.answer_footer = summary.footer
        scope.answer_facts = summary.facts
        scope.answered_by_reads = summary.answers_whole
        _keep_provenance(scope, summary)
        return summary.prompt

    def _note_subjects(self, user_input: str, *, scope: ChatScope) -> None:
        """Record what this turn showed in the subject log and send the current subject (the chip)."""
        from . import referents as rf

        log = scope.subject_log
        if log is None:
            return
        try:
            turn_data = (getattr(scope.session, "context", None) or {}).get("turn_data") or {}
            provenance = turn_data.get("answer_provenance") if scope.answer_footer else None
            if not provenance:
                provenance = _read_as_provenance(turn_data.get("data_reads") or [])
            turn = sum(1 for m in scope.session.messages if getattr(m, "role", "") == "user")
            current = rf.note_turn(log, user_input, scope.resolution or rf.Resolution(), turn=turn,
                                   provenance=provenance)
        except Exception as exc:  # noqa: BLE001 - the answer stands without its subject
            _log.debug("subject log update failed: %s", exc)
            return
        emit = getattr(self._render, "render_subject", None)
        if callable(emit) and current is not None:
            emit(current.chip())

    def _precall_reads(
        self,
        planned: CompletionResponse,
        all_tools: dict[str, ToolDef],
        messages: list[dict[str, Any]],
        *,
        scope: ChatScope,
    ) -> list:
        """Run reads the turn makes itself; once more, after a pause, those a rate limit refused.

        A node limits how fast one caller may read, and a turn that has just discovered the
        node's tools can arrive with its allowance spent. One retry at the refill pace, inside
        the turn's deadline, is the difference between a reading and "refused".
        """
        results = self._process_tool_calls(planned, all_tools, scope=scope)
        limited = [i for i, (_t, _n, r) in enumerate(results) if _rate_limited(r)]
        remaining = scope.time_remaining(_now())
        if limited and (remaining is None or remaining > PRECALL_RETRY_S + 10):
            time.sleep(PRECALL_RETRY_S)
            again = CompletionResponse(text="", tool_use=[planned.tool_use[i] for i in limited])
            for i, redo in zip(
                limited, self._process_tool_calls(again, all_tools, scope=scope), strict=False
            ):
                results[i] = redo
        self._record_tool_round(planned, results, messages, scope=scope)
        return results

    def _read_named_series(
        self,
        user_input: str,
        all_tools: dict[str, ToolDef],
        messages: list[dict[str, Any]],
        *,
        scope: ChatScope,
        site: str,
    ) -> str:
        """Read the channels a bound data question names, with the gold reads, and return the block."""
        from axiom.infra.gateway import ToolUseBlock

        from . import view_drive

        calls = view_drive.named_calls(
            user_input, view_drive.catalogue(), all_tools, earlier=_earlier_user_turns(messages)
        )
        if not calls:
            return ""
        planned = CompletionResponse(
            text="",
            tool_use=[
                ToolUseBlock(
                    tool_id=f"call_{uuid.uuid4().hex[:12]}", name=c["tool"], input=c["params"]
                )
                for c in calls
            ],
        )
        results = self._precall_reads(planned, all_tools, messages, scope=scope)
        summary = view_drive.summarize_named(calls, results, site)
        if summary is None:
            return ""
        scope.answer_footer = summary.footer
        scope.answer_facts = summary.facts
        scope.answered_by_reads = summary.answers_whole
        _keep_provenance(scope, summary)
        if summary.answers_whole:
            # The model only describes these reads, and their numbers are in the prompt. The full
            # rows (a day at five minutes is about 8k tokens a line) were most of what a small model
            # read before its first word. The chart and the session keep them; the model gets the facts.
            ids = {b.tool_id for b in planned.tool_use}
            compact = json.dumps(
                {
                    "ok": True,
                    "read": summary.facts,
                    "note": "the answer's chart is drawn from the full rows",
                }
            )
            for m in messages:
                if m.get("role") == "tool" and m.get("tool_call_id") in ids:
                    m["content"] = compact
        return summary.prompt

    @_timed("tool_select")
    def _begin_data_turn(
        self,
        user_input: str,
        all_tools: dict[str, ToolDef],
        system: str,
        messages: list[dict[str, Any]],
        *,
        scope: ChatScope,
    ) -> tuple[Any, dict[str, ToolDef]]:
        """``(data turn, tools)``: the bound turn's view, and the tools that fit the model.

        The data turn is None on an install that is not bound. Either way, when the model's
        context window is known and cannot hold every tool, the tools are chosen by the question
        and the session says so (``turn_data.tool_selection``), which the footer prints.
        """
        from . import bound_tools as bt

        turn = None
        try:
            turn = bt.data_turn(user_input, all_tools)
        except Exception as exc:  # noqa: BLE001 - a turn still runs on the tools it has
            _log.debug("bound data turn unavailable: %s", exc)
        context = getattr(scope.session, "context", None)
        if isinstance(context, dict):
            # A fresh record for this turn, keeping what this turn already noted before tools were
            # chosen: its retrieval kind (``note_kind``, set while the prompt was built) and its effort
            # decision (``_decide_effort``, made where the turn opened).
            previous = context.get("turn_data")
            kept = {k: previous[k] for k in ("retrieval", "effort") if k in previous} if isinstance(previous, dict) else {}
            context["turn_data"] = kept
        provider = None
        try:
            provider = self.gateway.preview_provider("any")
        except Exception:  # noqa: BLE001
            provider = None
        window = getattr(provider, "context_window", 0)
        # Only a window somebody stated: a stand-in provider's attribute is not one.
        window = window if isinstance(window, int) and not isinstance(window, bool) else 0
        if window:
            prompt_chars = len(system) + len(json.dumps(messages, default=str))
            chosen, note = bt.fit_to_context(
                all_tools,
                user_input,
                window=window,
                prompt_chars=prompt_chars,
                model=str(getattr(provider, "model", "") or ""),
                prefer=turn.data_tools if turn is not None and turn.is_data else frozenset(),
                keep=frozenset({turn.named_tool})
                if turn is not None and turn.named_tool
                else frozenset(),
            )
            if note:
                all_tools = chosen
                if isinstance(context, dict):
                    context["turn_data"]["tool_selection"] = note
                if turn is not None:
                    turn = bt.DataTurn(
                        site=turn.site,
                        data_tools=frozenset(n for n in turn.data_tools if n in chosen),
                        is_data=turn.is_data,
                        named_tool=turn.named_tool if turn.named_tool in chosen else None,
                    )
        if turn is not None and isinstance(context, dict):
            context["turn_data"]["data_question"] = turn.is_data
            # Which tools read data, so the answer's sources can name the reads it made.
            context["turn_data"]["data_tools"] = sorted(turn.data_tools)
        return turn, all_tools

    def _record_tool_round(
        self,
        response: CompletionResponse,
        tool_results: list,
        messages: list[dict[str, Any]],
        *,
        scope: ChatScope,
    ) -> None:
        """Store a round's tool calls and their results in the session and the working messages."""

        # Build the assistant message with tool calls
        assistant_tool_calls = [
            {"name": t.name, "id": t.tool_id, "input": t.input} for t in response.tool_use
        ]

        # Store in session
        scope.session.add_message(
            "assistant",
            response.text,
            tool_calls=assistant_tool_calls,
        )

        # Add to working messages for next API round
        messages.append(
            {
                "role": "assistant",
                "content": response.text or "",
                "tool_calls": [
                    {
                        "id": t.tool_id,
                        "type": "function",
                        "function": {
                            "name": t.name,
                            "arguments": json.dumps(t.input),
                        },
                    }
                    for t in response.tool_use
                ],
            }
        )

        # Add tool results as messages (both session and working list)
        for tool_id, name, result in tool_results:
            result_json = _bounded_result_json(result)
            scope.session.add_message(
                "tool",
                result_json,
                tool_calls=[
                    {"tool_call_id": tool_id, "name": name},
                ],
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tool_id,
                    "name": name,
                    "content": result_json,
                }
            )

    def _out_of_time(
        self,
        response: CompletionResponse | None,
        *,
        scope: ChatScope | None = None,
        routing_tier: str | None = None,
        question: str = "",
    ) -> str:
        """End a turn that used up its wall-clock budget.

        Keeps whatever the model managed to say and appends the time-limit
        notice, so the reader gets the partial work and knows why it stopped.
        The notice is its own sentence and differs from the round-exhaustion
        one, because those are different failures with different fixes.
        What the turn already read still stands: its chart and served values
        are drawn from those reads, not from the model, so they are shown.
        """
        scope = _active_scope(self, scope)
        partial = ((response.text if response else "") or "").strip()
        facts = (getattr(scope, "answer_facts", "") or "").strip()
        if facts and facts not in partial:
            partial = f"{partial}\n\n{facts}".strip()
        message = f"{partial}\n\n{DEADLINE_MESSAGE}" if partial else DEADLINE_MESSAGE
        scope.session.add_message("assistant", message)
        self._schedule_session_index(scope=scope)
        # A page shows only what is rendered, and the cut-off text may already be on it: the
        # notice (and what the turn read) is appended there, or a partial answer reads as whole.
        if self._render is not None:
            from axiom.infra.gateway import StreamChunk as _Chunk

            tail = f"{facts}\n\n{DEADLINE_MESSAGE}" if facts else DEADLINE_MESSAGE
            try:
                self._render.stream_text(iter([_Chunk(type="text", text=f"\n\n{tail}")]))
            except Exception:  # noqa: BLE001 - a notice never costs the turn its result
                pass
        self._emit_chart_suggestions(question, scope=scope)
        self._emit_served_values(scope=scope)
        self._emit_citations(scope=scope)
        if response is not None:  # a model answered this turn, so its footer prints
            self._emit_status(routing_tier=routing_tier)
        return message

    def _decide_effort(self, user_input: str, *, scope: ChatScope) -> Any:
        """Decide this user turn's reasoning effort, once, and keep it on the scope. Never raises.

        An explicit choice (the request's ``reasoning_effort``, then the session's) wins; otherwise the kind of
        work decides through the strategy's table (``axiom.llm.effort_seat``). No model is called. Every model
        call of the turn, including a round that returns a tool result, is shaped to this one decision
        (:meth:`_with_effort`): changing effort inside a turn would break the provider's prompt cache.
        """
        decision = None
        try:
            from axiom.llm.effort_seat import decide_from_settings

            from .retrieval_scope import question_kind

            ctx = getattr(scope.session, "context", None)
            ctx = ctx if isinstance(ctx, dict) else {}
            decision = decide_from_settings(
                user_input,
                request=scope.reasoning_effort or "",
                session=str(ctx.get("reasoning_effort") or ""),
                question_kind=question_kind(user_input),
            )
            turn_data = ctx.setdefault("turn_data", {})
            if isinstance(turn_data, dict):  # content-free: codes and levels, none of the question's words
                turn_data["effort"] = {
                    "level": decision.level, "rule": decision.rule, "kind": decision.kind,
                    "model_class": decision.model_class, "lowered_by": decision.lowered_by,
                }
        except Exception:  # noqa: BLE001 - a turn with no effort decision is shaped as before
            decision = None
        scope.effort_decision = decision
        return decision

    @contextlib.contextmanager
    def _with_effort(self, *, scope: ChatScope) -> Iterator[None]:
        """Shape the model calls made inside the block to this turn's effort decision, when the gateway takes one."""
        decision = getattr(scope, "effort_decision", None)
        hold = getattr(self.gateway, "effort", None) if decision is not None else None
        manager = None
        if callable(hold):
            try:
                manager = hold(decision)
                manager.__enter__()
            except Exception:  # noqa: BLE001 - a gateway that takes no decision shapes the call as before
                manager = None
        try:
            yield
        finally:
            if manager is not None:
                try:
                    manager.__exit__(None, None, None)
                except Exception:  # noqa: BLE001
                    pass

    @_timed_model
    def _raw_turn(
        self,
        user_input: str,
        routing_tier: str = "any",
        routing_decision: Any = None,
        reasoning_effort: str | None = None,
    ) -> str:
        """Single-shot bypass — no system prompt, no RAG, no tools, no session.

        Raw-model benchmark support: lets benchmarks measure raw
        model quality through Axiom's HTTP wrapper without any of the
        augmentation layers that the normal path adds.

        Behavior contract:

        - ``system=""`` (no identity, policies, retrieved context);
        - ``messages=[{"role": "user", "content": user_input}]`` (the bare
          user turn — no prior history, no RAG block);
        - ``tools=None`` (no tool surface, single gateway call, no loop);
        - no session is mutated, in any scope (no add_message before,
          during, or after). This helper is handed no scope for that reason.

        The routing-classifier audit still fires (it's emitted in
        :meth:`turn` before this helper runs). Usage tokens are still
        recorded against the agent's ``UsageTracker`` for cost accounting.
        """
        # Checked HERE, at the capability, not at whichever transport asked.
        # An in-process caller is trusted today; the gate exists so that a new
        # way to reach this is not automatically a new way around governance.
        from axiom.infra.raw_mode import require_raw_allowed

        require_raw_allowed()

        messages = [{"role": "user", "content": user_input}]

        call_started = _now()
        if self.gateway.available:
            response = self.gateway.complete_with_tools(
                messages=messages,
                system="",
                tools=None,
                routing_tier=routing_tier,
                routing_decision=routing_decision,
                reasoning_effort=reasoning_effort,
            )
        else:
            # Stub mode — no provider configured. Fall back to plain
            # complete() so the endpoint still produces something.
            stub = self.gateway.complete(
                prompt=user_input,
                system="",
                task="chat",
                max_tokens=2000,
            )
            response = CompletionResponse(
                text=stub.text,
                provider=stub.provider,
                model=stub.model,
                success=stub.success,
                error=stub.error,
            )

        self._record_usage(response, latency_ms=(_now() - call_started) * 1000.0)
        return response.text or ""

    def _answering_provider(self, response: CompletionResponse) -> Any:
        """The provider config that produced ``response``: what its price and placement come from."""
        gw = self.gateway
        for p in getattr(gw, "providers", None) or []:
            if getattr(response, "provider", "") and p.name == response.provider:
                return p
        return getattr(gw, "last_selected", None)

    def _record_usage(self, response: CompletionResponse, latency_ms: float | None = None) -> None:
        """Record usage from a completion response.

        ``latency_ms`` is the model call's duration, ``None`` when the caller did not time it. The
        answering provider prices the call; with no price the call is recorded unpriced.
        """
        provider = self._answering_provider(response)
        fallback_model = getattr(provider, "model", "")
        model = response.model or (fallback_model if isinstance(fallback_model, str) else "")
        self.usage.record_turn(
            TurnUsage(
                input_tokens=response.input_tokens,
                output_tokens=response.output_tokens,
                **_cache_fields_of(response),
                model=model,
                provider=getattr(response, "provider", "") or "",
                latency_ms=latency_ms,
                tool_calls=len(getattr(response, "tool_use", None) or []),
            ),
            provider=provider,
        )
        try:
            self.session.context[USAGE_CONTEXT_KEY] = self.usage.to_dict()
        except Exception:  # noqa: BLE001 - recording usage for later never costs the caller the answer
            pass

    @_timed_model
    def _streaming_turn(
        self,
        messages: list[dict[str, Any]],
        system: str,
        tools: list[dict[str, Any]],
        routing_tier: str = "any",
        *,
        scope: ChatScope | None = None,
    ) -> CompletionResponse:
        """Execute a streaming turn and collect the full response.

        Polls ``scope``'s cancellation, so cancelling one conversation never
        interrupts another's stream, and ``scope``'s deadline, because one
        round can be long on its own and a bound that only fires between
        rounds is not a bound. Cancellation is checked first: a person who
        interrupted gets the interrupted message even if the clock also ran
        out.

        Two ways to watch the stream, and they run together. The render
        function is handed the iterator and owns the loop, which is the right
        shape for a terminal and no use to a caller that has to act per delta.
        ``scope.on_chunk`` is that caller's seam: it is called with every
        chunk, in whichever branch below runs, and before the cancellation and
        deadline checks, so a chunk that was produced is delivered rather than
        lost to a race with the clock. It is told the stream is over from the
        ``finally``, so a consumer holding a partial clause flushes it whether
        the turn finished, was interrupted, or ran out of time.
        """
        scope = _active_scope(self, scope)
        cancel_event = scope.cancel_event
        notify = _ChunkNotifier(scope.on_chunk)
        chunks = self.gateway.stream_with_tools(
            messages=messages,
            system=system,
            tools=tools,
            routing_tier=routing_tier,
            reasoning_effort=scope.reasoning_effort or None,
        )
        # Answerable to Ctrl+C while the provider is still thinking — the polls
        # below only run once a chunk exists, and the wait for the first one is
        # exactly when a person interrupts.
        chunks = _cancellable_stream(chunks, cancel_event)

        # Collect chunks into a CompletionResponse
        text_parts = []
        tool_blocks: dict[str, dict[str, str]] = {}  # tool_id -> {name, input_json}
        thinking_parts = []
        usage_input = 0
        usage_output = 0
        usage_cache = 0
        usage_cache_extra: dict[str, Any] = {}

        # Render callback: prefer provider, fall back to bare callback
        render_fn = None
        if self._render:
            render_fn = self._render.stream_text
        elif self._renderer_callback:
            render_fn = self._renderer_callback

        try:
            if render_fn:
                # Create a tee iterator — render while collecting
                collected_chunks = []

                def tee_chunks():
                    for c in chunks:
                        collected_chunks.append(c)
                        # Push before the polls below, so a consumer is handed
                        # the chunk that was produced even when it is the last
                        # one the clock allows.
                        notify(c)
                        yield c
                        # Poll between chunks; raise after yielding so the
                        # renderer sees at most one chunk before cancellation.
                        if cancel_event.is_set():
                            raise ChatTurnCancelled("Turn cancelled by user")
                        _raise_if_out_of_time(scope)

                render_fn(tee_chunks())

                # Reconstruct from collected chunks
                for c in collected_chunks:
                    if c.type == "text":
                        text_parts.append(c.text)
                    elif c.type == "tool_use_start":
                        tool_blocks[c.tool_id] = {"name": c.tool_name, "input_json": ""}
                    elif c.type == "tool_input_delta":
                        if c.tool_id in tool_blocks:
                            tool_blocks[c.tool_id]["input_json"] += c.tool_input_json
                    elif c.type == "tool_use_end":
                        if c.tool_id in tool_blocks:
                            tool_blocks[c.tool_id]["input_json"] = c.tool_input_json
                    elif c.type == "thinking_delta":
                        thinking_parts.append(c.text)
                    elif c.type == "usage":
                        usage_input += c.input_tokens
                        usage_output += c.output_tokens
                        usage_cache += c.cache_read_tokens
                        _add_cache_chunk(usage_cache_extra, c)
            else:
                for c in chunks:
                    # Same push, same reason, and it has to be here too: this
                    # is the branch a surface with no renderer takes, which is
                    # every serving surface.
                    notify(c)
                    if cancel_event.is_set():
                        raise ChatTurnCancelled("Turn cancelled by user")
                    _raise_if_out_of_time(scope)
                    if c.type == "text":
                        text_parts.append(c.text)
                    elif c.type == "tool_use_start":
                        tool_blocks[c.tool_id] = {"name": c.tool_name, "input_json": ""}
                    elif c.type == "tool_input_delta":
                        if c.tool_id in tool_blocks:
                            tool_blocks[c.tool_id]["input_json"] += c.tool_input_json
                    elif c.type == "tool_use_end":
                        if c.tool_id in tool_blocks:
                            tool_blocks[c.tool_id]["input_json"] = c.tool_input_json
                    elif c.type == "thinking_delta":
                        thinking_parts.append(c.text)
                    elif c.type == "usage":
                        usage_input += c.input_tokens
                        usage_output += c.output_tokens
                        usage_cache += c.cache_read_tokens
                        _add_cache_chunk(usage_cache_extra, c)
        finally:
            # The stream is over however it ended. A consumer holding a
            # partial clause flushes it here, so the last one is not lost to
            # a cancellation or to the clock.
            notify.close()

        # Render thinking block if present
        if thinking_parts and self._render:
            self._render.render_thinking("".join(thinking_parts))

        from axiom.infra.gateway import ToolUseBlock

        tool_use_list = []
        for tid, info in tool_blocks.items():
            try:
                parsed_input = json.loads(info["input_json"]) if info["input_json"] else {}
            except json.JSONDecodeError:
                parsed_input = {}
            tool_use_list.append(
                ToolUseBlock(
                    tool_id=tid,
                    name=info["name"],
                    input=parsed_input,
                )
            )

        # The provider the gateway selected for this stream, not the first usable one: it is the one
        # that prices the turn, and an unpriced model must not borrow a free neighbour's price (P0.6-A3).
        selected = getattr(self.gateway, "last_selected", None)
        answered = (
            selected
            if isinstance(getattr(selected, "name", None), str)
            else predicted_provider(self.gateway)
        )
        thinking = "".join(thinking_parts)
        return CompletionResponse(
            text="".join(text_parts),
            tool_use=tool_use_list,
            provider=answered.name if answered else "stub",
            model=answered.model if answered else "",
            success=True,
            input_tokens=usage_input,
            output_tokens=usage_output,
            cache_read_tokens=usage_cache,
            cache_creation_tokens=usage_cache_extra.get("cache_creation_tokens", 0),
            cache_write_5m_tokens=usage_cache_extra.get("cache_write_5m_tokens", 0),
            cache_write_1h_tokens=usage_cache_extra.get("cache_write_1h_tokens", 0),
            cache_reported=usage_cache_extra.get("cache_reported", False),
            input_includes_cache=usage_cache_extra.get("input_includes_cache", False),
            reasoning=thinking,
            reasoning_only=bool(thinking) and not "".join(text_parts).strip() and not tool_use_list,
        )

    @_timed_model
    def _non_streaming_turn(
        self,
        messages: list[dict[str, Any]],
        system: str,
        tools: list[dict[str, Any]],
        routing_tier: str = "any",
        routing_decision: Any = None,
        reasoning_effort: str | None = None,
    ) -> CompletionResponse:
        """Execute a non-streaming turn with tool-use.

        ``routing_decision`` is plumbed through to the gateway so that
        if the request is blocked (e.g. EC content with no EC provider
        configured), the user-visible error message can surface the
        matched keyword + classifier stage.
        """
        return self.gateway.complete_with_tools(
            messages=messages,
            system=system,
            tools=tools,
            routing_tier=routing_tier,
            routing_decision=routing_decision,
            reasoning_effort=reasoning_effort,
        )

    @_timed_model
    def _legacy_turn(
        self,
        user_input: str,
        system: str,
        *,
        scope: ChatScope | None = None,
    ) -> CompletionResponse:
        """Fallback: text-only prompt without native tool-use.

        Used when the gateway has no providers (stub mode) or provider
        doesn't support tool-use. The recent history it flattens into the
        prompt is ``scope``'s, never another conversation's.
        """
        # Build a flat text prompt with tool descriptions
        all_tools = get_all_tools()
        tools_desc = "\n".join(
            f"- {t.name}: {t.description} ({'read' if t.category == ActionCategory.READ else 'write'})"
            for t in all_tools.values()
        )

        recent = _active_scope(self, scope).session.messages[-6:]
        parts = []
        for msg in recent[:-1]:
            parts.append(f"[{msg.role}] {msg.content}")
        parts.append(f"[user] {user_input}")
        parts.append(f"\nAvailable tools:\n{tools_desc}")
        prompt = "\n".join(parts)

        response = self.gateway.complete(
            prompt=prompt,
            system=system,
            task="chat",
            max_tokens=2000,
        )

        # Parse text-based tool calls for legacy mode
        tool_use = self._parse_legacy_tool_calls(response.text)

        return CompletionResponse(
            text=response.text,
            tool_use=tool_use,
            provider=response.provider,
            model=response.model,
            success=response.success,
            error=response.error,
        )

    def _unrunnable_tool_attempt(
        self,
        response: CompletionResponse,
        all_tools: dict[str, Any],
        *,
        scope: ChatScope | None = None,
    ) -> str:
        """Say that the model tried to act and could not, naming what it tried.

        The alternative is printing its attempt, which reads as a result: the
        user takes away a tool name and arguments that were never executed and
        may not exist. Naming the real tools turns a dead end into the next
        step.
        """
        from axiom.extensions.builtins.chat.tool_call_recovery import _candidates

        attempted = sorted({name for name, _ in _candidates(response.text or "")})
        known = ", ".join(sorted(all_tools)[:12]) or "none are registered"
        message = (
            "I tried to look that up and could not: the model asked for "
            f"{', '.join(repr(a) for a in attempted) or 'a tool'}, which did not "
            "run. Nothing below was measured, so I am not going to report it as "
            f"though it was.\n\nTools actually available here: {known}."
        )
        if self._render:
            self._render.render_message("assistant", message)
        if scope is not None:
            scope.session.add_message("assistant", message)
        return message

    def _parse_legacy_tool_calls(self, text: str) -> list:
        """Extract tool calls from legacy [tool: name] {params} format."""
        from axiom.infra.gateway import ToolUseBlock

        calls = []
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("[tool:"):
                try:
                    name_end = line.index("]")
                    name = line[6:name_end].strip()
                    params_str = line[name_end + 1 :].strip()
                    params = json.loads(params_str) if params_str else {}
                    calls.append(
                        ToolUseBlock(
                            tool_id=f"legacy_{name}",
                            name=name,
                            input=params,
                        )
                    )
                except (ValueError, json.JSONDecodeError):
                    continue
        return calls

    @_timed("tools")
    def _process_tool_calls(
        self,
        response: CompletionResponse,
        all_tools: dict[str, ToolDef] | None = None,
        *,
        scope: ChatScope | None = None,
    ) -> list[tuple[str, str, dict[str, Any]]]:
        """Execute ``scope``'s tool calls through ``scope``'s approval gate.

        ``all_tools`` is the tool table the model was offered this turn; each
        call is classified READ/WRITE from it (see ``_action_for``). It is
        rescanned when the caller holds none.

        Every approval decision made here is read from, and written back to,
        the conversation that asked: its permission map, its allowlist, its
        gate. An "always allow" answered in one conversation therefore says
        nothing about any other, which is what lets one agent serve many
        people.

        Returns list of (tool_id, tool_name, result_dict).
        """
        results = []
        if all_tools is None:
            all_tools = get_all_tools()
        scope = _active_scope(self, scope)

        for call_index, tool_block in enumerate(response.tool_use):
            if scope.cancel_event.is_set():
                results.append((tool_block.tool_id, tool_block.name, {"cancelled": True}))
                continue

            # One turn cannot fan out without bound (ADR-157 Phase 0.3): the
            # round cap bounded rounds while each round could carry any number
            # of calls, so rounds × calls was still unbounded. Beyond the cap
            # the calls are answered, not executed, and the answer says why —
            # the model can carry on with what it has or ask smaller.
            if call_index >= MAX_TOOL_CALLS_PER_ROUND:
                results.append(
                    (
                        tool_block.tool_id,
                        tool_block.name,
                        {
                            "error": (
                                f"tool budget: only the first {MAX_TOOL_CALLS_PER_ROUND} "
                                "tool calls of a round are executed; continue with "
                                "these results or ask for less at once"
                            )
                        },
                    )
                )
                continue

            # A name nobody registered. Small local models invent plausible
            # ones ("node_describ", "telemetry_metric"); answering through the
            # approval gate and the dispatcher meant the user was either asked
            # to approve a tool that does not exist or shown a red
            # "Unknown tool" line before any answer. It is the model's mistake
            # to correct, so it is answered to the model, with the nearest
            # real names, and nothing is painted. It is never run either: a
            # name outside the table this turn offered — a delegated turn's
            # narrowed one included — is not a tool this conversation holds.
            if tool_block.name not in all_tools:
                from .tools import unknown_tool_message

                _log.info("model called unregistered tool %r", tool_block.name)
                results.append(
                    (
                        tool_block.tool_id,
                        tool_block.name,
                        {"error": unknown_tool_message(tool_block.name, all_tools)},
                    )
                )
                continue

            # Interaction modes that withheld the tool surface also refuse at dispatch: a provider can
            # ignore ``tools=None`` and a model can write a call as text that recovery turns into a real
            # one. ``ask`` refuses every call; ``plan`` refuses what the table classifies as not READ.
            refusal = _mode_refusal(scope.turn_mode, tool_block.name, all_tools) or _silver_refusal(
                tool_block.name, tool_block.input
            )
            if refusal:
                results.append((tool_block.tool_id, tool_block.name, {"error": refusal}))
                continue

            # A data read the model left without a window or site takes the turn's resolved
            # subject's (referents): never today's by default when the person pointed at a time.
            if scope.resolution is not None:
                from .referents import apply_tool_defaults

                apply_tool_defaults(tool_block.name, tool_block.input, scope.resolution)
            scope.last_turn_tools.append(tool_block.name)
            _note_data_read(scope, tool_block.name, tool_block.input)

            action = _action_for(tool_block.name, tool_block.input, all_tools)
            scope.gate.submit(action)

            # Per-tool persisted permission overrides the prompt entirely.
            perm = scope.permissions.get(tool_block.name)
            # Test mode (invented sample data): an action that only makes sense on a real site asks
            # every time. A standing "always allow" or an allowlist does not answer it.
            from .real_site_actions import must_ask_in_test_mode, warning_for

            ask_in_test_mode = must_ask_in_test_mode(tool_block.name, all_tools)
            if perm == "deny":
                scope.gate.reject(
                    action.action_id, "Denied by tool permission", decided_by="rule:tool_permission"
                )
                if self._render:
                    self._render.render_action_result(action)
                else:
                    from .renderer import render_action_result

                    render_action_result(action)
                results.append(
                    (
                        tool_block.tool_id,
                        tool_block.name,
                        {"error": "Denied by tool permission (set via /permissions)"},
                    )
                )
                continue
            if perm == "allow" and action.status == ActionStatus.PENDING and not ask_in_test_mode:
                # User previously chose "Always allow" for this tool.
                scope.gate.approve(action.action_id, decided_by="rule:tool_permission")

            # If still pending (i.e. write action with no override), prompt.
            if action.status == ActionStatus.PENDING:
                if ask_in_test_mode and self._render and self._approval_policy is None:
                    self._render.render_message("system", warning_for(tool_block.name))
                # Who decides, named on the record: a rule, or the person at the prompt.
                decider = (
                    getattr(getattr(scope, "session", None), "principal_id", "")
                    or _local_principal()
                    or "@unknown:local"
                )
                if tool_block.name in scope.allowlist and not ask_in_test_mode:
                    # Previously allowlisted — auto-approve without prompting
                    choice = "a"
                    decider = "rule:allowlist"
                elif self._approval_policy is not None:
                    # This surface declared how it answers. No prompt is shown,
                    # on any front end, and the decision carries its reason.
                    choice = self._approval_policy.decide(action)
                    decider = "rule:approval_policy"
                elif self._render:
                    choice = self._render.render_approval_prompt(action)
                else:
                    from .renderer import render_approval_prompt

                    choice = render_approval_prompt(action)
                if ask_in_test_mode and choice == "A":
                    choice = "a"  # a standing yes is not kept in test mode

                if choice == "A":
                    # Persist across sessions (tool_permissions.json).
                    scope.permissions.set(tool_block.name, "allow")
                    scope.gate.approve(action.action_id, decided_by=decider)
                elif choice == "a":
                    scope.gate.approve(action.action_id, decided_by=decider)
                elif choice == "h":
                    # Hold: the only outcome that does not decide. The action
                    # goes to the durable queue and this turn ends without
                    # running it, so a person can answer from a terminal, a
                    # phone or a channel, minutes or hours later.
                    #
                    # scope.gate is process-local by design — it is this
                    # conversation's working set. Writing to the durable store
                    # as well is the whole point: an approval nobody can reach
                    # from another process is not deferred, it is lost.
                    held = _hold_for_later(action)
                    if self._render:
                        self._render.render_action_result(action)
                    results.append(
                        (
                            tool_block.tool_id,
                            tool_block.name,
                            {
                                "error": (
                                    f"Held for human approval as {held}. "
                                    "Not run. Do not retry this call; say that "
                                    "it is waiting on a person and continue "
                                    "with anything that does not depend on it."
                                )
                                if held
                                else (
                                    "Could not be held for approval: the queue "
                                    "was unreachable. Nothing is waiting. Not run."
                                ),
                                "held_action_id": held,
                            },
                        )
                    )
                    continue
                elif choice == "D":
                    # Persist deny across sessions (tool_permissions.json).
                    scope.permissions.set(tool_block.name, "deny")
                    scope.gate.reject(action.action_id, "Denied (Always)", decided_by=decider)
                    if self._render:
                        self._render.render_action_result(action)
                    else:
                        from .renderer import render_action_result

                        render_action_result(action)
                    results.append(
                        (
                            tool_block.tool_id,
                            tool_block.name,
                            {"error": "Denied (Always) by user"},
                        )
                    )
                    continue
                else:
                    # A policy says why it refused; an operator's "r" does not.
                    # Either way the caller reads the same field.
                    why = getattr(choice, "reason", "")
                    refusal = f"Rejected by approval policy: {why}" if why else "Rejected by user"
                    scope.gate.reject(action.action_id, why or "User rejected", decided_by=decider)
                    if self._render:
                        self._render.render_action_result(action)
                    else:
                        from .renderer import render_action_result

                        render_action_result(action)
                    results.append(
                        (
                            tool_block.tool_id,
                            tool_block.name,
                            {"error": refusal},
                        )
                    )
                    continue

            # Execute approved action with timing
            t0 = time.monotonic()
            if self._render:
                self._note_progress("reading", scope=scope, tool=tool_block.name)
                self._render.render_tool_start(tool_block.name, tool_block.input)
            from axiom.infra.authority import (
                record_tool_refusal,
                register_authority_hook,
            )
            from axiom.infra.hooks import ApprovalRequired, HookDenied
            from axiom.infra.skill_dispatch import (
                CHAT_SURFACE,
                publish_capability_telemetry,
            )
            from axiom.infra.tool_gateway import dispatch_tool as _dispatch

            from .tool_errors import plain_refusal, refused_as_error, safe_run
            from .tools import acting_as

            # Declared authority (P5): every chat tool call consults GUARD.
            # Idempotent; default-allow with a receipt until a site policy loads.
            register_authority_hook()

            principal_id = getattr(scope.session, "principal_id", "") or ""

            def _invoke_tool(
                _name=tool_block.name,
                _input=tool_block.input,
                _principal=principal_id,
            ):
                # Hook deny / approval-required are non-retryable structured
                # responses, NOT real exceptions. They short-circuit safe_run
                # by returning the dict directly so the LLM sees them as
                # tool results rather than typed errors.
                try:
                    return _dispatch(
                        tool_name=_name,
                        args=_input,
                        principal=_principal,
                        eventbus=self.bus,
                        dispatcher=execute_tool,
                        ext_origin="chat",
                    )
                except HookDenied as denial:
                    # A refusal is a first-class record, not just an error string.
                    record_tool_refusal(
                        tool_name=_name,
                        principal=_principal,
                        reason=denial.reason,
                        hook_source=denial.hook_source,
                        args=_input,
                    )
                    return {"error": f"denied by hook: {denial.reason}"}
                except ApprovalRequired as approval:
                    return {"error": f"approval required: {approval.reason}"}

            # safe_run handles the typed-error + jittered-retry policy and
            # NEVER raises — every result either is the tool's success dict
            # or a typed error dict the LLM can reason about.
            # The call runs as the conversation's principal on the chat surface (the serving
            # guard budgets by both); a refusal is then reported as one, to the model and the page.
            with acting_as(principal_id or _local_principal()):
                result = plain_refusal(
                    refused_as_error(safe_run(_invoke_tool, tool_name=tool_block.name))
                )

            elapsed = time.monotonic() - t0
            # Chat dispatches beneath invoke_capability (the turn loop needs the
            # gateway's full payload on its own per-agent bus), so it publishes
            # the shared content-free projection here instead. Without it a
            # capability used in a conversation never reaches the series that
            # CLI and MCP invocations land in, and chat — the surface this is
            # most worth proving out on — stays unmeasurable. Never raises.
            publish_capability_telemetry(
                tool_name=tool_block.name,
                principal=principal_id,
                surface=CHAT_SURFACE,
                args=tool_block.input,
                result=result,
                latency_ms=int(elapsed * 1000),
            )
            if "error" in result and "error_type" in result:
                action.fail(result["message"])
            elif isinstance(result, dict) and result.get("ok") is False:
                action.fail(str(result.get("error") or "refused"))
            else:
                action.complete(result)
            if isinstance(result, dict) and "error" not in result and result.get("ok") is not False:
                scope.answered_turn_tools.append(tool_block.name)

            if self._render:
                self._render.render_tool_result(tool_block.name, result, elapsed)
            else:
                from .renderer import render_action_result

                render_action_result(action)

            self.bus.publish(
                _completion_subject(tool_block.name),
                {"action_id": action.action_id, "result": result},
                source="chat",
            )

            results.append((tool_block.tool_id, tool_block.name, result))
            self._collect_chart_read(tool_block.name, tool_block.input, result, scope=scope)
            _collect_served_read(scope, tool_block.name, tool_block.input, result)

        return results

    def _get_rag_store(self) -> Any | None:
        """Lazily initialize the RAG store from settings.

        Resolves through ``axiom.rag.store_factory.create_store`` so the
        URL scheme picks the backend: ``postgresql://``
        gives a local store; ``http(s)://`` gives the served retrieval
        store of the site node this node is joined to. Chat never grows
        retrieval logic of its own. A bad or unreachable URL degrades to
        "no RAG context" and the turn still runs.
        """
        if self._rag_init_attempted:
            return self._rag_store
        self._rag_init_attempted = True
        try:
            from axiom.rag.store_factory import create_store, resolve_store_url

            # The setting, else the site binding (a bound laptop grounds on its node's
            # documents). ``DATABASE_URL`` is not this surface's store, but it still counts as
            # configured, so a node with a database never starts asking a binding.
            url = resolve_store_url(honour_env=False).url
            if not url:
                return None

            # Read-only open: a chat turn reads the corpus the indexer built and never
            # migrates it. Schema-ensure runs DDL, and Postgres checks CREATE on the
            # schema before ``IF NOT EXISTS`` can no-op, so a serving role that may only
            # read (ADR-052) lost retrieval on every turn. Install and index ensure it.
            store = create_store(url, ensure_schema=False)
            connect = getattr(store, "connect", None)
            if callable(connect):
                connect()
            self._rag_store = store
        except Exception as exc:  # noqa: BLE001 — RAG not available; chat still works
            _log.warning(
                "RAG store unavailable; continuing without RAG context (%s: %s)",
                type(exc).__name__,
                exc,
            )
        return self._rag_store

    def _log_prompt_observability(self, *, scope: ChatScope | None = None) -> None:
        """Emit the T0-3 prompt-composition observability record for ``scope``."""
        try:
            scope = _active_scope(self, scope)
            composer = scope.last_composer
            if composer is None:
                return
            from axiom.infra.prompt_observability import log_prompt_composition

            log_prompt_composition(
                composer.observability_payload(),
                session_id=getattr(scope.session, "session_id", "") or "",
                principal_id=getattr(scope.session, "principal_id", "") or "",
                composition=getattr(self, "_composition", None),
            )
        except Exception:
            pass

    def _check_answer_provenance(
        self, response_text: str, *, scope: ChatScope | None = None
    ) -> None:
        """Record whether this answer's citations name sources that exist.

        Separate from the audit below on purpose. The audit writes a row and
        so needs a store and something retrieved; this needs neither, and the
        turn it most needs to examine is exactly the one the audit skips —
        an answer carrying ``[C1]`` when the retriever returned nothing has
        invented its evidence outright, and returning early on an empty
        retrieval is how that case stayed invisible.

        Records the finding on the scope. It does not change what is
        returned: what a surface should do about an ungrounded answer differs
        by surface and is not decided here.
        """
        try:
            scope = _active_scope(self, scope)
            from axiom.rag.answer_gate import check_answer_provenance

            scope.last_provenance = check_answer_provenance(response_text, scope.last_retrieved)
        except Exception:
            # Never block an answer on the check itself failing. The finding
            # being absent is visible as ``last_provenance`` staying None,
            # which is not the same as a finding that says GROUNDED.
            pass

    def _render_trace(self, turn: Any, routing_tier: str | None, where_dict: dict | None) -> None:
        """The administrator's per-turn trace (``/trace on``): what answered, how, and what it cost.

        Display only. The routing audit log is written regardless of this setting.
        """
        try:
            from .where import label_from_dict, retrieval_from_dict

            scope = _active_scope(self, None)
            chunks = len(getattr(scope, "last_retrieved", None) or [])
            latency = getattr(turn, "latency_ms", None)
            lines = ["Trace"]
            if where_dict:
                lines.append(
                    f"  answered by  {where_dict.get('provider')} / {where_dict.get('model')}"
                    f"  ({label_from_dict(where_dict)})"
                )
            lines.append(f"  routing      tier {routing_tier or 'unknown'}")
            lines.append(
                f"  retrieval    {retrieval_from_dict(where_dict) if where_dict else 'unknown'}, {chunks} passages"
            )
            lines.append(
                f"  tokens       {getattr(turn, 'input_tokens', 0)} in / {getattr(turn, 'output_tokens', 0)} out"
            )
            lines.append(
                f"  latency      {int(latency)} ms" if latency else "  latency      not recorded"
            )
            self._render.render_message("system", "\n".join(lines))
        except Exception:  # noqa: BLE001 - a diagnostic must never cost the caller the answer
            pass

    def _confirmed_update_turn(self, user_input: str, stream: bool, scope: ChatScope) -> str:
        """Update this install, only after the person says yes.

        Shows what an update would change (``update.check``, a dry run), then puts ``update.apply`` through
        the same approval gate every write goes through: the person is asked, "always allow" is honoured as
        for any tool, and a surface with nobody to ask (headless) refuses. Nothing changes without that yes.
        """
        from axiom.infra.gateway import CompletionResponse, ToolUseBlock

        from .tools import execute_tool

        scope.session.add_message("user", user_input)
        check = execute_tool("update__check", {})
        check_text = str(
            (check.get("value") or {}).get("text") or "; ".join(check.get("errors") or [])
        )
        if self._render and check_text:
            self._render.render_message("system", check_text)
        call = CompletionResponse(
            text="",
            provider="install-health",
            success=True,
            tool_use=[ToolUseBlock(tool_id="update-1", name="update__apply", input={})],
        )
        results = self._process_tool_calls(call, scope=scope)
        outcome = results[0][2] if results else {"error": "nothing ran"}
        if outcome.get("error"):
            reply = f"Not updated. {outcome['error']}\n\n{check_text}".strip()
        elif outcome.get("ok") is False:
            reply = "The update did not finish.\n" + "; ".join(outcome.get("errors") or [])
        else:
            reply = "Updated.\n" + str((outcome.get("value") or {}).get("text") or "")
        scope.session.add_message("assistant", reply)
        _ctx = getattr(scope.session, "context", None)
        if isinstance(_ctx, dict):
            _ctx["turn_data"] = {"self_answered_by": "update.apply"}
        if stream and self._render:
            from axiom.llm.gateway import StreamChunk

            try:
                self._render.stream_text(iter([StreamChunk(type="text", text=reply)]))
            except Exception:  # noqa: BLE001 - the answer still returns
                _log.debug("update reply render failed", exc_info=True)
        self._emit_self_answer_status("update.apply")
        return reply

    def _hold_turn(self, user_input: str, routing: Any, *, scope: ChatScope, stream: bool) -> str:
        """Hold a question a confident verdict flagged: nothing sent, nothing in the history.

        The question is saved with the conversation (``held_question``), so a release in a later
        request (the web chat's next message) finds it. The message says what was held and why, and
        the two choices go to the page as suggested actions it draws as buttons.
        """
        from . import held_question

        held = held_question.save(scope.session, user_input, routing)
        scope.send_anyway = ""
        scope.answer_on_site = ""
        record_mode_change(scope, "hold", scope.session_mode, routing.classifier, basis=held.basis)
        # A prebuilt chart already drawn for it is said in its own facts, read from this node.
        drawn = scope.prebuilt_chart and scope.prebuilt_chart.get("outcome") == "chart" and scope.answer_facts
        said = held_question.message(held)
        line = f"{scope.answer_facts}\n\n{said}" if drawn else said
        self._say(line, scope=scope, stream=stream)
        try:
            offer = getattr(self._render, "render_suggested_actions", None) if self._render else None
            if offer is not None:
                offer([dict(a) for a in held_question.SUGGESTED_ACTIONS])
        except Exception:  # noqa: BLE001 - the keyboard commands are in the message
            _log.debug("suggested actions render failed", exc_info=True)
        return line

    def _say(self, line: str, *, scope: ChatScope, stream: bool) -> str:
        """Show one line the install wrote itself (no model): a held question, or a release with
        nothing held. Never raises."""
        if stream:
            from axiom.llm.gateway import StreamChunk

            chunk = StreamChunk(type="text", text=line)
            try:
                if self._render:
                    self._render.stream_text(iter([chunk]))
                elif self._renderer_callback:
                    self._renderer_callback(line)
                if getattr(scope, "on_chunk", None):
                    scope.on_chunk(chunk)
            except Exception:  # noqa: BLE001 - the line still returns
                _log.debug("line render failed", exc_info=True)
        return line

    def _emit_self_answer_status(self, source: str) -> None:
        """The footer for a reply the install answered from its own facts: where data and documents come
        from, and that no model answered. Without it a self-answer had no footer, and so no test-mode
        colour either. Never raises."""
        try:
            if self._render is None:
                return
            from .where import self_answered, to_dict, where_report

            where_dict = self_answered(to_dict(where_report(self)), source)
            self._render.render_status(
                model="", tokens_in=0, tokens_out=0, cost=0.0, tier=None, where=where_dict
            )
        except Exception:  # noqa: BLE001 - chrome never costs the caller the answer
            pass

    def _emit_status(self, *, routing_tier: str | None = None) -> None:
        """Report the turn's model, tier, tokens and cost to the renderer.

        This lived in the terminal CLI and nowhere else, so a browser user
        could not see which model answered them, at which tier, or what it
        cost. Emitting from the agent gives every provider the same facts, the
        way ``_emit_citations`` does.

        Never raises: a status line is the least important thing in a turn and
        must not be able to cost the caller their answer.
        """
        try:
            # What /renew shows and restores (provider last used, modes) is recorded whether or not
            # anything renders the status line.
            from .commands_ext.renew import remember_settings

            remember_settings(self)
            if self._render is None:
                return
            usage = getattr(self, "usage", None)
            turns = getattr(usage, "turns", None) or []
            if not turns:
                return
            last = turns[-1]
            # Report what the gateway actually selected for this turn, with where that provider runs
            # (ADR-168). active_provider is only the first usable provider in the list: it ignores an
            # override and the request's tier, so it could name a model that never answered.
            where_dict = None
            model = ""
            try:
                from .where import to_dict, where_report

                report = where_report(self)
                if report.provider and report.basis == "answered":
                    where_dict = to_dict(report)
                    model = report.model
            except Exception:  # noqa: BLE001 - the stamp is chrome; never cost the caller the answer
                where_dict = None
            # No model is named when nothing answered: the first usable provider is not a stand-in for
            # the one that answered, and naming it is the wrong stamp RS-B7 forbids (P0.4-A3).
            self._render.render_status(
                model=model,
                tokens_in=getattr(last, "input_tokens", 0) or 0,
                tokens_out=getattr(last, "output_tokens", 0) or 0,
                cost=getattr(last, "cost", None),
                tier=routing_tier,
                where=where_dict,
            )
            if (getattr(getattr(self, "session", None), "context", None) or {}).get("trace"):
                self._render_trace(last, routing_tier, where_dict)
        except Exception:
            pass  # a status line must never break answering

    @_timed("chart")
    def _begin_prebuilt_chart(self, question: str, *, scope: ChatScope, announce: bool = True) -> str:
        """Lead the answer with the prebuilt chart the question asks for; return the model's note.

        Decided from the question's words against the groups the asker sees
        (``charts.prebuilt_match``), with no model call. On a match the chart block is sent now,
        the chart's facts are read once and kept as ``scope.answer_facts`` (the whole answer when
        no model replies), and the note hands them to the model. With no match the turn runs as
        it always has, and says what it is doing if it builds a chart. Never raises; a renderer
        without a chart surface (a terminal) is skipped; off unless the flag is on.
        """
        emit = getattr(self._render, "render_chart_suggestions", None)
        if not callable(emit):
            return ""
        try:
            from axiom.extensions.builtins.charts import prebuilt_match as pm

            if not pm.enabled():
                return ""
            principal = getattr(scope.session, "principal_id", "") or ""
            table_note = self._begin_filed_table(question, principal=principal, scope=scope, emit=emit)
            if table_note:
                return table_note
            table_note = self._begin_prebuilt_table(question, principal=principal, scope=scope, emit=emit)
            if table_note:
                return table_note
            # A clock range said with no day takes its day from the person's earlier turns (PM-1).
            every = pm.all_for_question(question, principal=principal,
                                        earlier=_turns_before(scope.session, question))
            if not every:
                scope.chart_progress = -1 if announce else None
                if announce and pm.wants_picture(question):
                    self._note_progress("looking", scope=scope)
                return ""
            found = every[0]
            scope.prebuilt_chart = {"outcome": found.outcome, "group": found.group, "chart": found.chart,
                                    "channels": ()}
            if found.outcome != "chart":
                scope.answer_facts = found.sentence
                return pm.note(found)
            # One block per chart asked for ("flow and inlet temperature" is two), each drawn now.
            channels: list[str] = []
            sentences: list[str] = []
            prompts: list[str] = []
            for m in every:
                emit(pm.block(m, question))
                channels.extend(m.channels)
                facts = pm.facts(m)
                sentences.append(facts.sentence)
                prompts.append(facts.prompt)
            scope.prebuilt_chart["channels"] = tuple(channels)
            # The reply names what was drawn, so a wrong match is plain to the person (PM-3).
            scope.prebuilt_chart["drawn"] = pm.drawn(*every)
            scope.prebuilt_chart["says"] = tuple({s for m in every for s in (m.group_name, m.when())})
            scope.answer_facts = " ".join(sentences)
            return "".join(prompts)
        except Exception as exc:  # noqa: BLE001 - a chart is chrome; the turn runs without it
            _log.debug("prebuilt chart match failed: %s", exc)
            return ""

    def _begin_filed_table(self, question: str, *, principal: str, scope: ChatScope, emit: Any) -> str:
        """Lead with a chart that reads a filed table, when the question names one.

        A chart of a registered table group is named by its title; for a question asking for rows,
        a filed table the reader can read is also named by its name or label. The block reads the
        table through the table verb when it is drawn, as the person looking at it, and its rows
        are read once here, as the asker, for the model's facts. "" when nothing is named.
        """
        from axiom.extensions.builtins.charts import answer_table as at
        from axiom.extensions.builtins.charts import prebuilt_match as pm
        from axiom.extensions.builtins.charts import table_groups as tg

        if not principal:
            return ""
        found = at.match_group_chart(question, tg.provider(pm.state_dir()))
        if found is not None:
            g, graph = found["group"], found["graph"]
            spec, where = graph["spec"], f"the prebuilt group \"{g['name']}\""
            ref = {"group": g["id"], "group_name": g["name"], "site": g.get("site") or "", "chart": graph["id"]}
        elif at.asks_for_table(question):
            try:
                listed = tg.catalog_for(principal)
            except (LookupError, ValueError) as exc:  # no catalog: the other routes still answer
                _log.debug("filed tables unavailable: %s", exc)
                return ""
            table = at.match_filed_table(question, listed)
            if table is None:
                return ""
            spec = at.filed_spec(table)
            where = f"the filed table {table.get('name') or spec['title']}"
            ref = {"group": "", "group_name": where, "site": "", "chart": spec["id"]}
        else:
            return ""
        emit(at.served_block(spec, question, **ref))
        scope.prebuilt_chart = {"outcome": "chart", "group": ref["group"], "chart": ref["chart"], "channels": ()}
        try:
            drawn = tg.resolver(principal=principal)(spec, spec["data"], None)
        except LookupError as exc:
            scope.answer_facts = f"{spec['title']}: {str(exc).rstrip('.')}."
            return f"\n\n--- THE CHART WITH THIS ANSWER ---\n{scope.answer_facts}"
        sentence, prompt = at.served_facts(str(spec["title"]), where, drawn)
        scope.answer_facts = sentence
        return prompt

    def _begin_prebuilt_table(self, question: str, *, principal: str, scope: ChatScope, emit: Any) -> str:
        """Lead with a prebuilt chart's readings as a table when the question asks for rows.

        The chart is matched with the table words taken out, its data read once as for the chart,
        and the rows sent as the table chart kind (``charts.answer_table``). Returns the model's
        note, or "" when the question asks for no table or names no prebuilt chart.
        """
        from axiom.extensions.builtins.charts import answer_table as at
        from axiom.extensions.builtins.charts import prebuilt_match as pm
        from axiom.extensions.builtins.charts import role_groups as rg

        if not at.asks_for_table(question):
            return ""
        found = at.match_for_table(question, pm.index(pm.state_dir(), principal=principal), now=pm._now(),  # noqa: SLF001
                                   earlier=_turns_before(scope.session, question))
        if found is None:
            return ""
        minutes = at.bucket_minutes(question)
        data = rg.resolve_data(found.params(), state_dir=pm.state_dir())
        table = at.rows_of(data, minutes=minutes)
        emit(at.block(found, table, question, minutes=minutes))
        scope.prebuilt_chart = {"outcome": "chart", "group": found.group, "chart": found.chart,
                                "channels": tuple(found.channels), "drawn": pm.drawn(found),
                                "says": (found.group_name, found.when())}
        sentence, prompt = at.facts(found, table, minutes=minutes)
        scope.answer_facts = sentence
        return prompt

    def _note_progress(self, stage: str, *, scope: ChatScope, tool: str = "") -> None:
        """Say a stage of building a chart for the question, once, in order. Never raises.

        ``tool`` given, the stage is said only when that tool is a data read. Nothing is said
        on a turn a prebuilt chart leads, with the flag off, or to a renderer with no progress
        surface.
        """
        emit = getattr(self._render, "render_progress", None)
        if scope.chart_progress is None or not callable(emit):
            return
        try:
            from axiom.extensions.builtins.charts import prebuilt_match as pm
            from axiom.extensions.builtins.charts.answer import is_data_read

            if tool:
                turn_data = (getattr(scope.session, "context", None) or {}).get("turn_data") or {}
                if not (is_data_read(tool) or tool in (turn_data.get("data_tools") or ())):
                    return
            at = pm.STAGES.index(stage)
            if at <= scope.chart_progress:
                return
            scope.chart_progress = at
            emit(pm.progress(stage, (_now() - (scope.turn_start or _now())) * 1000.0))
        except Exception as exc:  # noqa: BLE001 - a progress line never costs the turn
            _log.debug("chart progress failed: %s", exc)

    def _collect_chart_read(self, name: str, args: Any, result: Any, *, scope: ChatScope) -> None:
        """Keep a data read for the answer's chart. Never raises.

        A turn collects when its renderer has a chart surface (the browser), not when the page
        published a ``view_context``: the plain chat page publishes no view, so it sends none.
        """
        if not callable(getattr(getattr(self, "_render", None), "render_chart_suggestions", None)):
            return
        try:
            from axiom.extensions.builtins.charts.answer import collect

            collect(scope.chart_reads, name, args, result)
        except Exception:  # noqa: BLE001 - a chart is chrome; the answer stands without it
            pass

    def _emit_chart_suggestions(self, question: str, *, scope: ChatScope) -> None:
        """Attach the one chart this answer's data suits (ADR-216), when it suits one.

        Decided from what the turn read, never by asking the model or the person which chart:
        the block carries the kinds that fit, ranked for the question, the first already drawn,
        and the page switches between them from the same data. Quiet when nothing draws
        honestly. A renderer without a chart surface (a terminal) is skipped.
        """
        emit = getattr(self._render, "render_chart_suggestions", None)
        if not callable(emit) or not scope.chart_reads:
            return
        try:
            from axiom.extensions.builtins.charts.answer import block_for_turn

            led = (scope.prebuilt_chart or {}).get("channels")
            if led:
                # The answer already carries its one chart (ADR-216). Reads of what that chart
                # draws add nothing; only data it does not hold is another chart.
                from axiom.extensions.builtins.charts.prebuilt_match import same_data

                scope.chart_reads = [r for r in scope.chart_reads if not same_data(led, r[1])]
                if not scope.chart_reads:
                    return
            self._note_progress("drawing", scope=scope)
            from axiom.extensions.builtins.charts.prebuilt_match import state_dir

            # The asker and the node's state: the block offers the event layers this person may read.
            block = block_for_turn(question, scope.chart_reads, state_dir=state_dir(),
                                   principal=getattr(scope.session, "principal_id", "") or "")
            if block:
                emit(block)
        except Exception as exc:  # noqa: BLE001 - never costs the person their answer
            _log.debug("chart suggestions failed: %s", exc)
        finally:
            scope.chart_reads = []

    def _marked_spans_line(self, *, scope: ChatScope) -> str:
        """The marked spans this turn's served values carry, in words, or ``""``. Never raises."""
        try:
            from .plain_words import site_zone, zone_name
            from .served_values import marked_spans_sentence

            named = zone_name(site_zone()) in (scope.answer_footer or "")
            return marked_spans_sentence(
                scope.served_reads,
                left_out=scope.answer_flagged == "left_out",
                zone_named=named,
            )
        except Exception:  # noqa: BLE001 - naming a span must never cost the answer
            return ""

    def _emit_served_values(self, *, scope: ChatScope) -> None:
        """Hand the renderer each value this answer served, with its unit, source, as-of,
        quality and mark (MVP-02-A1), lifted from the turn's own gold reads.

        Only a renderer that implements ``render_served_values`` receives them (the browser);
        the terminal already prints the read. Quiet when the turn served no value, and never
        raises: a value card must not cost the person their answer.
        """
        emit = getattr(getattr(self, "_render", None), "render_served_values", None)
        try:
            if not callable(emit) or not scope.served_reads:
                return
            from .served_values import served_values

            values = served_values(scope.served_reads)
            if values:
                emit(values)
        except Exception as exc:  # noqa: BLE001 - never costs the person their answer
            _log.debug("served values failed: %s", exc)
        finally:
            scope.served_reads = []

    def _emit_citations(self, *, scope: ChatScope | None = None) -> None:
        """Hand this turn's retrieved chunks to the renderer, as sources.

        The retriever has always computed ``citation_key`` and the agent has
        always parked the chunks on ``scope.last_retrieved``; nothing consumed
        them, so no surface could say what grounded an answer. Every provider
        implements ``render_citations``, so this one call reaches the terminal,
        the TUI and the browser alike.

        An ungrounded turn emits nothing rather than an empty Sources heading,
        and a renderer that raises never costs the caller their answer — the
        same rule the provenance check and the audit follow.
        """
        try:
            scope = _active_scope(self, scope)
            retrieved = scope.last_retrieved or []
            try:
                from .answer_sources import record as _record_answer_sources

                _record_answer_sources(scope.session, retrieved)  # so /compact can keep them
            except Exception:  # noqa: BLE001 - never costs the surface its citations
                pass
            if self._render is None:
                return
            # A data answer cites the reads it made, and a document only when the answer
            # used it (its marker is in the text). Everything else the retriever happened to
            # surface did not ground this answer, so it is not one of its sources.
            from .answer_sources import sources_for_answer

            session = getattr(scope, "session", None)
            turn_data = (getattr(session, "context", None) or {}).get("turn_data") or {}
            messages = getattr(session, "messages", None) or []
            answer = messages[-1].content if messages and messages[-1].role == "assistant" else ""
            sources = sources_for_answer(
                answer or "",
                retrieved,
                reads=turn_data.get("data_reads") or [],
                served=turn_data.get("served_verbs") or [],
            )
            if not sources:
                return
            self._render.render_citations(sources)
        except Exception:
            pass  # showing sources must never break answering

    def _log_rag_audit(self, response_text: str, *, scope: ChatScope | None = None) -> None:
        """Record what the retriever surfaced this turn vs what the model cited.

        Runs after the response completes. Every field of the record comes
        from ``scope``, so an audit row is never written against one person's
        session with another person's retrieved chunks. Swallows all errors:
        audit logging must never block the chat path.
        """
        try:
            scope = _active_scope(self, scope)
            retrieved = scope.last_retrieved or []
            if not retrieved:
                return
            store = self._rag_store
            if store is None:
                return
            from axiom.rag.citation import postprocess_citations
            from axiom.rag.retrieval_audit import log_retrieval_audit

            envelope = postprocess_citations(response_text, retrieved)
            latency_ms = int((time.monotonic() - (scope.turn_start or time.monotonic())) * 1000)
            log_retrieval_audit(
                store,
                query_text=scope.turn_query,
                retrieved=retrieved,
                envelope=envelope,
                session_id=getattr(scope.session, "session_id", "") or "",
                principal_id=getattr(scope.session, "principal_id", "") or "",
                latency_ms=latency_ms,
            )
        except Exception:
            pass  # audit is best-effort

    @_timed("retrieval")
    def _rag_context(self, query: str, limit: int = 4, *, scope: ChatScope | None = None) -> str:
        """Retrieve relevant RAG chunks for *query*. Returns formatted string or ''.

        Uses the T0-1 retriever (RRF fusion over vector + text rankings,
        citation keys) and the ``rag_context_block`` formatter so the model
        sees stable [C<n>] markers the citation postprocessor can verify. What
        comes back is recorded on ``scope`` for that conversation's citation
        audit and nowhere else.

        Candidates are drawn from ``scope.retrieval_corpora`` and from nothing
        else. ``None`` is every corpus, which is what a terminal has always
        sent; a surface answering other people names the corpora it may read,
        and the node's own corpus, where this machine's chat transcripts are
        indexed, is not among them. ``/rag shared`` narrows a terminal's
        candidates the same way.

        Every chunk is also held to the asking person's access: its own tier
        and classification against what that person may read
        (``access_context_for_principal``), fail closed. The person is the
        conversation's principal. Only the operator's own terminal (a scope that
        includes operator-local prompts) falls back to this machine's principal;
        a served conversation with no principal reads as nobody, never as the
        operator. The terminal's ``None`` corpora are still bounded by the
        node's served-corpora declaration (``axiom.rag.readable``).
        """
        scope = _active_scope(self, scope)
        # /rag off: the person asked for an answer from the model alone. Checked before the store is
        # touched, so nothing is retrieved, embedded or audited as retrieval for this turn.
        if (getattr(scope.session, "context", None) or {}).get("rag") == "off":
            scope.last_retrieved = []
            return ""
        # A data, chart or table question is answered by a data tool or a prebuilt chart: no
        # documents. Asking for both keeps retrieval, with weak hits dropped below (#2676).
        # Small talk ("good morning", "thanks") has nothing in the documents to find: no embedding,
        # no retrieval, no sources.
        from .retrieval_scope import (
            BOTH,
            CONVERSATION,
            DATA,
            note_kind,
            question_kind,
            strong_enough,
        )

        prebuilt = getattr(scope, "prebuilt_chart", None)
        kind = question_kind(query, prebuilt_matched=bool(prebuilt and prebuilt.get("outcome") == "chart"))
        note_kind(scope, kind)
        if kind in (DATA, CONVERSATION):
            scope.last_retrieved = []
            return ""
        store = self._get_rag_store()
        if store is None or not query.strip():
            scope.last_retrieved = []
            return ""
        try:
            from axiom.rag.context_block import build_rag_context_block
            from axiom.rag.retriever import access_context_for_principal, retrieve

            # A store that runs hybrid search server-side (the served
            # retrieval store of a joined site node) takes the query as
            # text in one round-trip; embedding here would put retrieval
            # logic on the client. Same rule as ``axiom_rag__retrieve``.
            #
            # Against a local store, embed the query so the retriever
            # fuses vector + keyword rankings (RRF). Text-only ranking has
            # poor recall on semantic queries and silently degrades
            # grounding. Falls back to keyword-only when no embedding
            # provider is configured, or none is cleared for what this
            # session holds; the person is told when it is the latter.
            query_embedding = None
            keyword_only: tuple[str, ...] = ()
            corpora = scope.retrieval_corpora
            if corpora is None:
                from axiom.rag.readable import readable_corpora

                bounded = readable_corpora(None, operator_local=True)
                corpora = list(bounded) if bounded is not None else None
            # /rag shared: the shared corpora only, never this machine's own, where its chat
            # transcripts are indexed, so an answer cannot be grounded in an earlier answer.
            if (getattr(scope.session, "context", None) or {}).get("rag") == "shared":
                corpora = [
                    c
                    for c in (corpora if corpora is not None else SHARED_CORPORA)
                    if c != OPERATOR_LOCAL_CORPUS
                ]
            if not getattr(store, "does_own_hybrid", False):
                from axiom.rag.embeddings import embed_query

                embedded = embed_query(
                    query,
                    routing_tier=_session_content_tier(scope),
                    store=store,
                    corpora=list(corpora) if corpora is not None else None,
                )
                query_embedding = embedded.vector
                keyword_only = embedded.keyword_only
                if embedded.note and getattr(self, "_render", None) is not None:
                    try:
                        self._render.render_message("system", embedded.note)
                    except Exception:  # noqa: BLE001 - the note is chrome; retrieval goes on
                        pass
            # Enforce access at retrieval: a fail-closed context for the person asking. Only the
            # operator's own terminal reads as this machine's principal; a served conversation
            # without one reads as nobody (anonymous), never as the operator.
            principal = retrieval_principal(scope)
            retrieved = retrieve(
                store=store,
                query_text=query,
                query_embedding=query_embedding,
                corpora=list(corpora) if corpora is not None else None,
                limit=limit,
                access_context=access_context_for_principal(principal),
                # A question asking for a whole table or list brings the chunks next to a
                # table-like hit (#1984); any other question retrieves exactly as before.
                expand_for=query,
                # A corpus whose recorded embedding model is not the query's: keyword only.
                keyword_only_corpora=keyword_only,
            )
            if kind == BOTH:
                # Beside a data answer a weak passage is left out before it reaches the prompt,
                # where its labels would set the route of an answer that never needed it.
                retrieved = strong_enough(retrieved)
            scope.last_retrieved = retrieved
            try:  # the turn's trace says what it was grounded in (trace contract)
                self.gateway.note_grounding(
                    retrieved=len(retrieved),
                    corpora=sorted({getattr(r, "corpus", "") for r in retrieved if getattr(r, "corpus", "")}),
                )
            except Exception:  # noqa: BLE001 - tracing never costs a turn
                pass
            block = build_rag_context_block(retrieved)
            if not block:
                return ""
            # Low-confidence hint — surface when the best match is weak.
            if retrieved and retrieved[0].similarity < 0.15:
                block = block + (
                    "\n\n[Low RAG confidence — run `neut rag index` or "
                    '`neut note "..."` to add more context]'
                )
            return block
        except Exception:
            scope.last_retrieved = []
            return ""

    def _schedule_session_index(self, *, scope: ChatScope | None = None) -> None:
        """Fire-and-forget: index ``scope``'s session file after every turn.

        Runs in a daemon thread so it never blocks the response path.

        Only when ``scope.index_transcript`` says this conversation belongs in
        the node's corpus. A terminal says yes, which is why an operator can
        ask next week about what they discussed today. A surface answering
        other people says no: one person's conversation indexed where every
        later conversation retrieves from is a disclosure, and the corpus
        filter on the read side is the other half of the same fix.

        What lands in the corpus is the session file as the surface last saved
        it. The surfaces that persist a conversation call ``SessionStore.save``
        after ``turn`` returns and this runs inside ``turn``, so the turn in
        flight is not in the file yet and arrives with the next one. A
        conversation no surface has saved has no file and is never indexed,
        which is the whole of the protection the shipped serving path had
        before ``index_transcript`` existed.

        ``/rag shared`` keeps the conversation out of the corpus on this side
        too: a session testing what the documents say is not written where a
        later conversation would find it.
        """
        scope = _active_scope(self, scope)
        if not scope.index_transcript:
            # The saved file carries the decision, so a later bulk index (``rag index``, the
            # watcher) skips it too. Sticky: a session that once held unindexed turns is never
            # indexed whole later (#2009).
            context = getattr(scope.session, "context", None)
            if isinstance(context, dict):
                context["index_transcript"] = False
            return
        if (getattr(scope.session, "context", None) or {}).get("rag") == "shared":
            return
        session_id = getattr(scope.session, "session_id", None)
        if not session_id:
            return

        def _run():
            try:
                from axiom.extensions.builtins.settings.store import SettingsStore
                from axiom.rag.store_factory import WriteUrlUnavailable, configured_write_url

                # A writer: the writers' store (rag.write_database_vault, rag.write_database_url),
                # else the readers' setting. An unusable vault entry indexes nothing (fail closed).
                try:
                    url = configured_write_url().url or SettingsStore().get("rag.database_url", "")
                except WriteUrlUnavailable:
                    return
                if not url:
                    return
                session_path = _REPO_ROOT / "runtime" / "sessions" / f"{session_id}.json"
                if not session_path.exists():
                    return
                from axiom.rag.personal import ingest_session_file
                from axiom.rag.store import CORPUS_INTERNAL
                from axiom.rag.store_factory import create_store

                store = create_store(url)
                if not hasattr(store, "upsert_chunks"):
                    # Served retrieval (a joined node) is read-only from
                    # here: there is no local corpus to index into.
                    return
                store.connect()
                ingest_session_file(session_path, store, corpus=CORPUS_INTERNAL)
                store.close()
            except Exception:
                pass  # best-effort

        t = threading.Thread(target=_run, daemon=True)
        t.start()

    @_timed("prompt")
    def _build_system_prompt(self, *, scope: ChatScope | None = None) -> str:
        """Build ``scope``'s system prompt via T0-3 PromptComposer.

        Each contribution is routed to one of the seven named layers;
        cache boundaries and compaction behavior come for free. The
        composer instance is stashed on ``scope.last_composer`` so the
        turn-completion hook can emit the observability fragment.

        Everything person-specific in the prompt (the workspace brief, the
        session context, the retrieved block, the long-term memory) is read
        from ``scope``, so no part of one person's prompt can be built from
        another's material.

        Three sources are read from the operator's machine instead of from the
        request, and ``scope.include_operator_local_prompts`` decides whether
        they belong in this conversation's prompt: the repository's project
        file, the personal context file under that root's dotted config
        directory, and the operator's prompt library. Each is guarded on its
        own. Nothing here reads the environment or the terminal to decide it.
        """
        from axiom.infra.prompt_composer import PREFIX_LAYERS
        from axiom.infra.prompt_composer import SCOPES as PROMPT_SCOPES

        # Who a stable contribution belongs to (platform, site, person, conversation): the stable
        # layout renders them widest first, so a narrower one never breaks a wider prefix.
        PROMPT_OWNERS = PREFIX_LAYERS[:-1]  # noqa: N806 - a constant of this method
        from axiom.infra.prompt_composer import PromptComposer

        scope = _active_scope(self, scope)
        composer = PromptComposer()

        # Layer 1 — identity ---------------------------------------------------
        # Who the person is talking to comes first, from branding: the product
        # they installed, not the platform's internal agent names below it.
        from .identity import product_identity

        composer.add(
            "identity",
            name="product_identity",
            content=product_identity(),
            source="branding",
            required=True,
            scope="session",
            owner="platform",
        )
        base = _get_prompt_registry().resolve("agent_base")
        composer.add(
            "identity",
            name="agent_base",
            content=base.content,
            source="prompt_registry",
            required=True,
            scope="session",
            owner="platform",
        )

        # Layer 1 — AXI persona (persona.md → identity).  Best-effort:
        # if the persona file is missing or unreadable, the prompt-registry
        # base above keeps chat working.
        try:
            from pathlib import Path as _Path

            from axiom.agents.persona_loader import load_agent_persona

            _persona_dir = _Path(__file__).parent / "agents" / "axi"
            _persona_text = load_agent_persona(_persona_dir)
            if _persona_text:
                composer.add(
                    "identity",
                    name="persona:axi",
                    content=_persona_text,
                    source="agent:axi",
                    required=True,
                    scope="session",
                    owner="platform",
                )
        except Exception:
            pass

        # The capability layer, generated from the live tool registry.
        #
        # What the model is told it can do has to come from what it can
        # actually do. The base preamble used to name a fixed set, so a
        # deployment that installed extensions got an assistant that denied
        # holding their tools — observed against a real node, which answered
        # that `telemetry_metrics` was "not available in the current
        # environment" while that tool was in the table and being offered.
        #
        # Building it here is what makes integration free for every extension,
        # including one a site ships that the platform has never heard of:
        # registering the tool is the whole of it.
        try:
            from axiom.extensions.builtins.chat.tool_summary import (
                describe_available_tools,
            )
            from axiom.extensions.builtins.chat.tools import get_all_tools

            composer.add(
                "capabilities",
                name="registered_tools",
                content=describe_available_tools(get_all_tools()),
                source="registry",
                scope="session",
                owner="platform",
            )
        except Exception:  # noqa: BLE001 — orientation must never block a turn
            # WARNING, not debug. Losing this fragment is how the assistant
            # goes back to denying it holds tools it holds, and the first
            # version of this block named a layer that does not exist and said
            # nothing about it — the failure looked exactly like success.
            _log.warning(
                "the system prompt could not describe the registered tools; "
                "the assistant may deny holding tools it has",
                exc_info=True,
            )

        # Layer 2b — self-knowledge (the node knows itself, first person).
        # Composed fresh each turn; node_summary is cached (~5s) so this is
        # near-free — the founder's "wicked fast": common self-questions
        # (version, federation, site, what's installed) answer in ONE turn
        # with zero tool calls; node_describe is the drill-down.
        try:
            from axiom.extensions.builtins.status.selfknowledge import (
                self_prompt_fragment,
            )

            _selfk = self_prompt_fragment()
            composer.add(
                _selfk["layer"],
                name=_selfk["name"],
                content=_selfk["content"],
                source=_selfk["source"],
                required=_selfk["required"],
                scope="session",
                owner="site",
            )
        except Exception:  # noqa: BLE001 — a turn must compose even without it
            _log.warning(
                "the system prompt could not carry the node's self-knowledge; "
                "the assistant may speculate about its own configuration",
                exc_info=True,
            )

        # Layer 3 — grounding & honesty (Axiom default policy). Domain-agnostic:
        # prefer tools over recall, never fabricate, report tool failures. A
        # consumer layers more specific directives on top via domain_context
        # (e.g. "use these deterministic tools for a calculation").
        try:
            from axiom.extensions.builtins.chat.grounding_prompt import (
                grounding_policy_fragment,
            )

            _grounding = grounding_policy_fragment()
            composer.add(
                _grounding["layer"],
                name=_grounding["name"],
                content=_grounding["content"],
                source=_grounding["source"],
                required=_grounding["required"],
                scope="session",
                owner="platform",
            )
        except Exception:  # noqa: BLE001 — a turn must compose even without it
            _log.warning("grounding policy fragment could not be added", exc_info=True)

        # Layer 3 — the deployment's own conventions (the prompt registry's
        # templates tagged ``conventions``, from the site layer). Every turn, every
        # surface, every scope: this is deployment material, not the operator's
        # local files, so it is not behind ``include_operator_local_prompts``.
        # Required, and deliberately NOT guarded: a convention the node declared but
        # cannot read raises ``DeclaredPromptUnreadable`` here, so the turn fails
        # loudly instead of being answered without (say) a non-disclosure rule.
        for convention in _get_prompt_registry().conventions():
            composer.add(
                "policies",
                name=f"conventions:{convention.template_id}",
                content=convention.content,
                source="prompt_registry:conventions",
                required=True,
                scope="session",
                owner="site",
            )

        # Layers 1/2/3 — role/policy/capability specialization contributed by
        # installed extensions (domain-agnostic: the platform composes whatever
        # consumers registered via the prompt_contributor entry-point, and names
        # none of them). Each contributor that wants to know which request it is
        # contributing to is handed this scope's declared field set, built fresh
        # per prompt so no two requests share one. See _prompt_context_for /
        # _discover_prompt_contributions / PROMPT_CONTRIBUTOR_GROUP.
        for frag in _discover_prompt_contributions(_prompt_context_for(scope)):
            # A scope the composer does not know is treated as undeclared (per_request), never
            # raised: an extension's typo must not cost every turn its prompt.
            declared = frag.get("scope")
            if declared is not None and declared not in PROMPT_SCOPES:
                _log.warning(
                    "prompt contribution %r declares unknown scope %r; treated as per_request",
                    frag.get("name"),
                    declared,
                )
                declared = None
            composer.add(
                frag["layer"],
                name=frag["name"],
                content=frag["content"],
                source=frag.get("source", "extension"),
                required=bool(frag.get("required", False)),
                scope=declared,
                owner=frag.get("owner") if frag.get("owner") in PROMPT_OWNERS else None,
            )

        # Layer 4 — domain_context (CLAUDE.md, workspace, personal, context files)
        #
        # Three of the sources composed here are read from the machine this
        # process runs on rather than from the request: the project file just
        # below, the personal context file after the workspace brief, and the
        # operator's prompt library at the end of this method. Each is guarded
        # separately by the scope's declaration, so dropping one guard is a
        # visible edit rather than a silent widening. See
        # ``ChatScope.include_operator_local_prompts``.
        claude_md = _REPO_ROOT / "CLAUDE.md"
        if scope.include_operator_local_prompts and claude_md.exists():
            try:
                content = claude_md.read_text(encoding="utf-8")[:8000]
                composer.add(
                    "domain_context",
                    name="claude_md",
                    content=f"--- Project context (CLAUDE.md) ---\n{content}",
                    source="workspace",
                    required=False,
                    scope="session",
                    owner="site",
                )
            except OSError:
                pass

        if scope.workspace_context:
            composer.add(
                "domain_context",
                name="active_workspace",
                content=f"--- Active workspace ---\n{scope.workspace_context}",
                source="workspace",
                required=False,
                scope="session",
                owner="conversation",
            )

        # A delegated turn is answered BY the subject-matter expert, so its
        # persona is part of the prompt rather than a label on the reply.
        # `required=True`: a delegation whose persona was dropped under budget
        # pressure would answer as the default assistant while the result still
        # said which agent it came from, which is the one wrong thing this can
        # report.
        if getattr(scope, "agent_persona", ""):
            composer.add(
                "domain_context",
                name="agent_persona",
                content=f"--- You are answering as this agent ---\n{scope.agent_persona}",
                source="agent",
                required=True,
                scope="session",
                owner="conversation",
            )

        personal_ctx = _REPO_ROOT / ".claude" / "context.md"
        if scope.include_operator_local_prompts and personal_ctx.exists():
            try:
                content = personal_ctx.read_text(encoding="utf-8")[:2000]
                composer.add(
                    "domain_context",
                    name="personal_context",
                    content=f"--- Personal context ---\n{content}",
                    source="user",
                    required=False,
                    scope="session",
                    owner="person",
                )
            except OSError:
                pass

        # Layer 5 — session_memory: the person's screen in the web app, for THIS request only.
        # From the scope, never the session, so it is never stored with the conversation.
        if scope.view_context:
            from .view_drive import render_prompt

            composer.add(
                "session_memory",
                name="view_context",
                content=render_prompt(scope.view_context),
                source="request",
                required=False,
                scope="per_request",
            )

        # Layer 5 — session_memory (per-session ephemeral context)
        ctx_content = scope.session.context.get("file_content", "")
        if ctx_content:
            composer.add(
                "session_memory",
                name="context_file",
                content=f"--- Additional context ---\n{ctx_content[:4000]}",
                source="session",
                required=False,
                scope="per_request",
            )

        ctx_md = scope.session.context.get("context_markdown", "")
        if ctx_md:
            composer.add(
                "session_memory",
                name="terminal_context",
                content=(
                    "--- Context from terminal command ---\n"
                    "The user just viewed the following output and wants to discuss it. "
                    "Reference this content when answering.\n\n" + ctx_md[:6000]
                ),
                source="session",
                required=False,
                scope="per_request",
            )

        # Layer 5 — session_memory, long-term history
        # Pull prior-session episodic fragments for this principal so the
        # agent has continuity across sessions. Composition is optional —
        # an unwired ChatAgent runs stateless, which is fine for CLI dev.
        composition = getattr(self, "_composition", None)
        principal_id = getattr(scope.session, "principal_id", "") or ""
        if composition is not None and principal_id:
            try:
                from axiom.memory.session_summary import inject_session_memory

                inject_session_memory(
                    composer,
                    composition,
                    principal_id=principal_id,
                    max_fragments=10,
                )
            except Exception:
                # Long-term memory is a best-effort enhancement — never
                # block the chat path on a memory-layer failure.
                pass

        # Layer 6 — retrieved (RAG context block from T0-1)
        last_user = ""
        for msg in reversed(scope.session.messages):
            if msg.role == "user":
                last_user = msg.content
                break
        rag_ctx = self._rag_context(last_user, scope=scope)
        if rag_ctx:
            composer.add(
                "retrieved",
                name="rag_context_block",
                content=rag_ctx,
                source="t0-1",
                required=False,
                scope="per_request",
            )

        # The operator's prompt library (~/.axi/prompts/*.md and
        # <project>/.axi/prompts/*.md). Each file's frontmatter declares
        # which layer it targets (default: domain_context). Third of the
        # operator-local sources, guarded on its own.
        if scope.include_operator_local_prompts:
            try:
                from .user_prompts import add_user_prompts_to

                add_user_prompts_to(composer)
            except Exception:
                # Best-effort enhancement — never block the chat path.
                pass

        # Layer 7 — live: the current date and time. After the cache boundary,
        # so the cached prefix stays byte-stable across turns.
        composer.add(
            "live",
            name="current_time",
            content=current_time_line(),
            source="clock",
            required=True,
            scope="per_request",
        )

        # Last in the cascade, because a local override is the most specific
        # thing in it: platform default, shipped example, extension
        # contribution, site config, then this. It wins over everything —
        # including an extension that believes it speaks for the whole system,
        # which is how a stale capability list went unchallenged for months.
        try:
            from axiom.infra.prompt_overrides import apply_overrides, load_overrides

            apply_overrides(composer, load_overrides())
        except Exception:  # noqa: BLE001 - an experiment must not break the chat
            _log.debug("prompt overrides not applied", exc_info=True)

        scope.last_composer = composer
        return composer.render_text()

    @_timed("prompt")
    def _build_messages(self, *, scope: ChatScope | None = None) -> list[dict[str, Any]]:
        """Build messages list in API format from ``scope``'s session history."""
        messages = []
        for msg in _active_scope(self, scope).session.messages:
            if msg.role == "tool":
                # Reconstruct tool result message
                tc_info = msg.tool_calls[0] if msg.tool_calls else {}
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_info.get("tool_call_id", ""),
                        "name": tc_info.get("name", ""),
                        "content": msg.content,
                    }
                )
            elif msg.role == "assistant" and msg.tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.content,
                        "tool_calls": [
                            {
                                "id": tc.get("id", ""),
                                "type": "function",
                                "function": {
                                    "name": tc.get("name", ""),
                                    "arguments": json.dumps(tc.get("input", {})),
                                },
                            }
                            for tc in msg.tool_calls
                        ],
                    }
                )
            else:
                messages.append(
                    {
                        "role": msg.role,
                        "content": msg.content,
                    }
                )

        return self._trim_messages(messages)

    def _trim_messages(
        self,
        messages: list[dict[str, Any]],
        system: str = "",
    ) -> list[dict[str, Any]]:
        """Trim messages to fit context window budget (T0-2).

        Delegates to ``build_window`` which uses real tokenization
        (tiktoken when available), preserves tool-use pairing, and
        injects a summary of dropped history so nothing silently
        vanishes from the model's view.
        """
        from axiom.infra.conversation_window import build_window
        from axiom.infra.token_counter import count_tokens

        system_tokens = count_tokens(system) if system else 0
        return build_window(
            messages,
            max_tokens=CONTEXT_TOKEN_BUDGET,
            system_tokens=system_tokens,
        )
