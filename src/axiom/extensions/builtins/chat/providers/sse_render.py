# Copyright (c) 2026 The University of Texas at Austin
# Copyright (c) 2026 B-Tree Labs
# SPDX-License-Identifier: Apache-2.0

"""SSE render provider — the chat agent driving a browser over Server-Sent Events.

Implements the same :class:`RenderProvider` contract as the terminal front ends,
but instead of painting it emits typed frames through an ``emit`` callback the
SSE endpoint drains onto the wire. Those frames ARE the appkit ChatFrame protocol
— ``chunk`` / ``tool_call`` / ``tool_result`` / ``action_result`` /
``clarification`` — so this is the single place that maps what ``ChatAgent``
produces onto what the web UI consumes, mirroring appkit's ``framesFromSSEData``
on the client. (``conversation_id`` and ``error`` are framed by the endpoint, not
here — they are transport facts, not agent events.)

Approvals: a browser turn cannot block mid-stream for an operator, so approvals
are answered by the provider's :class:`ApprovalPolicy` — as the null provider
does, refusing anything a site has not allowlisted — and the pending action is
surfaced as a ``clarification`` frame so the UI can tell the user it was held.
The agent records the refused action on the durable ApprovalGate; approving it is
a separate, out-of-band step (the HITL record), never a synchronous stream wait.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator, Sequence
from typing import TYPE_CHECKING, Any

from ..approval_policy import ApprovalPolicy, NonInteractiveApprovalPolicy
from .base import RenderProvider, citation_entries

if TYPE_CHECKING:
    from axiom.infra.gateway import StreamChunk
    from axiom.infra.orchestrator.actions import Action

Frame = dict[str, Any]

#: The largest result carried to a browser, serialised. A table page is
#: twenty-five rows and nowhere near this; something far larger is a verb
#: handing back its whole result set, and a page silently cut down to fit
#: would arrive looking complete.
MAX_RESULT_BYTES = 256 * 1024


def _carryable(action: Action) -> tuple[Any, str]:
    """An action's result as data a browser can have, or why it cannot.

    The frame used to carry only a name and a status, which was right about
    the raw object — an ``Action`` is not JSON — and wrong about the
    RESULT. A capability that answers with a table produces that table
    here, and dropping it meant the browser received the news that a table
    had been computed and never the table. Every tabular answer arrived as
    prose about one.

    So the result rides, under three conditions. It must have completed:
    a failed action's result is not a document. It must survive a strict
    round trip, so anything that is not really JSON is left behind rather
    than coerced into something that looks like data. And it must fit,
    because the alternative to a bound is a stream that stalls on one
    unlucky query.

    Returns ``(payload, "")`` or ``(None, reason)``. The reason is carried
    too: a reader being told the result was too large to show is in a
    different position from one shown nothing.
    """
    result = getattr(action, "result", None)
    if result is None:
        return None, ""
    status = getattr(getattr(action, "status", None), "value", None)
    if status not in (None, "completed"):
        return None, ""
    try:
        encoded = json.dumps(result, allow_nan=False)
    except (TypeError, ValueError) as exc:
        return None, f"the result is not JSON ({exc.__class__.__name__})"
    if len(encoded.encode("utf-8")) > MAX_RESULT_BYTES:
        return None, f"the result is larger than {MAX_RESULT_BYTES // 1024} KiB"
    return json.loads(encoded), ""


def _action_frame(action: Action) -> dict:
    """A JSON-safe summary of an Action for a ui frame — never the raw object."""
    status = getattr(action, "status", None)
    frame: dict[str, Any] = {
        "action_id": getattr(action, "action_id", ""),
        "name": getattr(action, "name", ""),
        "status": getattr(status, "value", str(status)) if status is not None else None,
        "error": getattr(action, "error", None),
    }
    payload, omitted = _carryable(action)
    if payload is not None:
        frame["result"] = payload
    elif omitted:
        frame["result_omitted"] = omitted
    return frame


class SseRenderProvider(RenderProvider):
    """Emits appkit ChatFrames via ``emit`` instead of painting a terminal."""

    def __init__(
        self, emit: Callable[[Frame], None], approval_policy: ApprovalPolicy | None = None
    ) -> None:
        self._emit = emit
        self._approval_policy = approval_policy or NonInteractiveApprovalPolicy()

    @property
    def approval_policy(self) -> ApprovalPolicy:
        return self._approval_policy

    def stream_text(self, chunks: Iterator[StreamChunk]) -> str:
        """Emit each text delta as a ``chunk`` frame; return accumulated text.

        Drains the whole iterator (the agent rebuilds the turn — tool calls
        included — from the chunks the renderer pulled, so stopping early would
        silently drop tool calls, exactly as the null provider warns)."""
        acc = ""
        for chunk in chunks:
            if getattr(chunk, "type", None) == "text" and getattr(chunk, "text", ""):
                acc += chunk.text
                self._emit({"chunk": chunk.text})
        return acc

    def render_tool_start(self, name: str, params: dict[str, Any]) -> None:
        self._emit({"tool_call": name})

    def render_tool_result(self, name: str, result: dict[str, Any], elapsed: float) -> None:
        """Report the OUTCOME of a tool call, not what it returned.

        The browser previously got ``{"tool_result": name}`` and could not tell
        a success from a failure. This carries what the terminal shows — the
        name, ok or failed, the elapsed time, and the error text when there is
        one.

        The result dict itself stays on the node. The terminal does not print
        it either, and a served surface answers people who are not the
        operator, so shipping a raw tool result to a browser would be a
        disclosure that parity does not require.

        **This deliberately does NOT carry the rendered view.** The table work
        in this branch sends one rendering to every surface so that no surface
        re-derives its own, and the browser was one of those surfaces. A
        rendered table is the same disclosure as the result dict in a different
        shape, so the rule above governs and the browser keeps deriving its own
        layout from a payload it is entitled to. Reaching table parity on a
        served surface needs an authorization decision, not a renderer change.
        """
        error = result.get("error") if isinstance(result, dict) else None
        outcome: dict[str, Any] = {
            "name": name,
            "ok": error is None,
            "elapsed": elapsed,
        }
        if error is not None:
            outcome["error"] = str(error)
        # ``tool_result`` keeps its original shape — the bare NAME — so a client
        # pinned to an older build keeps working when a node is upgraded ahead
        # of it, which is the ordinary case where a site pins its own web
        # version. The outcome rides alongside in its own key, so this frame is
        # purely additive like every other change in this series.
        self._emit({"tool_result": name, "tool_outcome": outcome})
        # A ui_* tool's result is a command for the page, which is the point of calling it: it is
        # the one result that travels, and only the validated command (view_drive.execute).
        command = result.get("ui_command") if isinstance(result, dict) and error is None else None
        if isinstance(command, dict):
            self.render_ui_command(command)
        # A capability's own offers to the page (a flag draft's card, dual drive).
        if isinstance(result, dict) and error is None and result.get("ok") is not False:
            from ..view_drive import offered_commands

            for offered in offered_commands(result.get("value")):
                self.render_ui_command(offered)

    def render_ui_command(self, command: dict[str, Any]) -> None:
        """Send the page a validated command to apply to itself (dual drive). Web only."""
        self._emit({"ui_command": command})

    def render_subject(self, subject: dict[str, Any] | None) -> None:
        """The conversation's current subject, for the web app's chip (spec-chat-prompt-pipeline §2b):
        ``{id, kind, label, source, window, channels, site}``, or ``null`` when there is none."""
        self._emit({"subject": subject})

    def render_clarify(self, clarify: dict[str, Any]) -> None:
        """A question the turn asks instead of guessing: ``{question, choices: [subject], ask}``.
        The page renders the choices as buttons; a pick sets the subject and resends ``ask``."""
        self._emit({"clarify": clarify})

    def render_chart_suggestions(self, block: dict[str, Any]) -> None:
        """Send the answer's chart block (ADR-216): the kinds its data suits, ranked, the first
        drawn. The data is what the chart draws, bounded (charts.block), for the person who
        asked; not the tool result."""
        self._emit({"chart_suggestions": block})

    def render_suggested_actions(self, actions: list[dict[str, Any]]) -> None:
        """Send the choices an answer offers, each ``{id, label, description, prompt}`` (appkit's
        ``SuggestedAction``): the page draws them as buttons, and choosing one sends its ``prompt``
        as the person's next message. Web only: nothing when empty."""
        if actions:
            self._emit({"suggested_actions": list(actions)})

    def render_progress(self, progress: dict[str, Any]) -> None:
        """Say what the turn is doing while it builds a chart for the question: one of a small
        fixed set of stages (``charts.prebuilt_match.STAGES``) with a short sentence and the
        milliseconds since the turn began. Ended by the chart block or the end of the answer."""
        self._emit({"progress": progress})

    def render_served_values(self, values: list[dict[str, Any]]) -> None:
        """Send the values this answer served, each with unit, source, as-of, quality and
        mark (MVP-02-A1; contract in ``chat.served_values``). Web only: nothing when empty."""
        if values:
            self._emit({"served_values": list(values)})

    def render_approval_prompt(self, action: Action) -> str:
        # Cannot block a browser turn for an operator: answer by policy and
        # surface the pending action so the UI can say it was held. The durable
        # ApprovalGate is where a human approves it, out of band.
        self._emit({"clarification": {"kind": "approval", "action": _action_frame(action)}})
        return self._approval_policy.decide(action)

    def render_action_result(self, action: Action) -> None:
        self._emit({"action_result": _action_frame(action)})

    def render_message(self, role: str, content: str) -> None:
        # Non-stream fallback: some paths render the whole assistant message
        # rather than streaming it. Put it on the wire as one chunk.
        if role == "assistant" and content:
            self._emit({"chunk": content})

    # Terminal-only chrome — nothing belongs on the wire.
    def render_welcome(self, gateway: Any = None, show_banner: bool = False, workspace_context: str = "") -> None: ...
    def render_status(
        self,
        model: str,
        tokens_in: int,
        tokens_out: int,
        cost: float,
        tier: str | None = None,
        where: dict | None = None,
    ) -> None:
        """Put the turn's model, tier, tokens, cost and placement on the wire."""
        if not model and not tokens_in and not tokens_out:
            return
        self._emit({
            "status": {
                "model": model,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "cost": cost,
                "tier": tier,
                "where": where,
            }
        })
    def render_thinking(self, text: str, collapsed: bool = True) -> None:
        """Put the turn's reasoning on the wire, with the collapse preference.

        The FULL text travels, not the three-line preview the terminal prints.
        A console truncates because it cannot do better; a browser can build a
        real disclosure control, and it can only do that if it has the whole
        thing. ``collapsed`` carries the intent so the surface knows to start
        closed.

        Reasoning that is empty or only whitespace emits nothing — an empty
        disclosure widget is worse than no widget.
        """
        if not text or not text.strip():
            return
        self._emit({"thinking": {"text": text, "collapsed": collapsed}})
    def render_session_list(self, sessions: list[dict[str, Any]]) -> None: ...

    def render_citations(self, chunks: Sequence[Any]) -> None:
        """Put the answer's sources on the wire, deduped to one per document."""
        entries = citation_entries(chunks)
        if not entries:
            return
        self._emit({"citations": entries})


__all__ = ["SseRenderProvider"]
