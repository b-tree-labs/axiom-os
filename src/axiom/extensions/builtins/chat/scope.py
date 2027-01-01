# Copyright (c) 2026 B-Tree Ventures, LLC
# SPDX-License-Identifier: Apache-2.0

"""What belongs to one conversation, held apart from the process that runs it.

A chat agent at a terminal serves one person, so keeping the conversation on
the agent instance costs nothing. A serving worker holds one agent and answers
many people's requests with it, and there the same arrangement is a leak with
consequences: person A answers "always allow" for a write tool, the answer
lands on the agent, and person B's next request runs that tool with no
approval at all. Conversation history is shared the same way, and so is a
persisted deny, the interaction mode, and any image queued for the next turn.

A ``ChatScope`` is where those values live instead. One criterion decides what
belongs here:

    **would one person's value be wrong to use for another person's request?**

If yes it is request state and it goes in the scope. If no it stays on the
agent: the gateway, the event bus, the tool registry, the render provider and
the approval policy a surface installed for all of its requests. Note what
that criterion does with a store handle. A retrieval store or a memory store
is shared by every request and stays on the agent, because who is allowed to
see what is decided from the principal on the scoped session, not from
holding the handle.

The agent keeps one default scope, built exactly as it always built its own
attributes, and every public attribute still reads and writes through it. A
terminal passes no scope and behaves as it always has. A serving worker builds
one scope per request and passes it to ``turn``, and nothing that request does
can reach the default or any other request's scope.

A scope built with no arguments is cheap and touches no disk: its permission
map starts empty and in memory, so a request begins with no approval anybody
else granted. The agent's default scope is the one that loads the operator's
persisted allow and deny choices, because that is the conversation an operator
is sitting in front of.

The same reasoning puts a turn's budgets here. How many tool rounds a turn may
run, and how long it may take, are not properties of the process: a serving
worker answering an HTTP request wants a tighter bound than an operator who is
watching the output and can interrupt it. Both default to what the terminal has
always done, so a caller that sets neither sees no change.

And it puts the stream consumer here for the same reason. Who is watching this
stream arrive is a property of the request, not of the process: one request is
a browser waiting for server-sent events, the next is a voice, the next is a
terminal that wants none of it.

The same criterion decides the operator-local prompt sources. Part of the
system prompt is read off the machine the process runs on rather than off the
request: the repository's project file, the personal context file beside it,
and the operator's prompt library. At a terminal the operator and the person
asking are one person and those notes belong in the prompt. On a serving
worker they are two people, and one person's private notes going into another
person's prompt is exactly what the criterion above rejects. So the surface
declares it, and it declares it here rather than on the agent: a surface
stamps one answer on every scope it mints, and because the value rides the
request, one agent can still answer two requests differently. Nothing infers
it from the environment, from ``isatty``, or from whether a file happens to
exist.

The retrieval corpus is the same question asked twice. A turn indexes its own
transcript into the node's internal corpus when it ends, and retrieves from
that corpus into the system prompt when the next one begins. At a terminal
that round trip is the feature: the operator gets last week's conversation
back because the operator on both ends is the same person. On a surface
answering other people it is a disclosure, in both directions at once, so both
directions are declared here: ``retrieval_corpora`` says what this
conversation may read, and ``index_transcript`` says whether it is written
down where the next conversation can read it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from axiom.infra.orchestrator.approval import ApprovalGate
from axiom.infra.orchestrator.session import Session

from .permissions import ToolPermissions

if TYPE_CHECKING:  # pragma: no cover - typing only
    from axiom.infra.gateway import StreamChunk

#: Tool rounds one turn may run when nobody asks for a different number. The
#: name predates the scope and is kept as the default's single source, so an
#: existing caller that imports it still reads the value the loop uses.
MAX_TOOL_ROUNDS = 10

#: The corpus a node indexes its own material into: this machine's chat
#: transcripts, its processed signals, its local documents. It is the operator's
#: corpus in the same sense the project file and the prompt library are the
#: operator's: whatever is in it got there from this machine.
#:
#: Named here rather than imported from ``axiom.rag.store`` because importing
#: that module pulls a database driver into every chat import. The equality is
#: asserted in the tests instead of trusted.
OPERATOR_LOCAL_CORPUS = "rag-internal"

#: What a conversation that is not the operator's own may draw from: every
#: corpus except that one. Shared and community material is published to be
#: read by whoever asks; the internal corpus is not.
SHARED_CORPORA: tuple[str, ...] = ("rag-community", "rag-org")


def shared_corpora_for(tenant_id: str | None) -> tuple[str, ...]:
    """What a served surface may retrieve on behalf of ``tenant_id``.

    Decided by :func:`axiom.rag.readable.readable_corpora`, the one function
    every surface asks: the node's own operating organisation (a home site)
    reads the community and operator corpora; a guest tenant reads the
    community corpus plus its own, never ``rag-org``; ``None`` is a
    single-tenant install and reads as the operating organisation. It is never
    ``rag-internal``, for the reason :data:`OPERATOR_LOCAL_CORPUS` gives, and a
    node's served-corpora declaration bounds all of it.

    An empty or malformed tenant id raises instead of becoming "no tenant",
    because a broken id that quietly widened the read would do so at exactly
    the moment something went wrong with identifying who is asking.
    """
    from axiom.rag.readable import readable_corpora

    return tuple(readable_corpora(tenant_id) or ())


@dataclass
class ChatScope:
    """One conversation's state: everything a request owns and nothing more."""

    #: Message history for this conversation.
    session: Session = field(default_factory=Session)

    #: Per-tool allow/ask/deny choices. In memory by default so an answer
    #: given in one request is never read back in another, and never written
    #: to the operator's file. The agent's default scope overrides this with
    #: the persisted map.
    permissions: ToolPermissions = field(default_factory=ToolPermissions)

    #: Actions submitted this turn and their approval status. The gate holds
    #: pending actions mid-turn, which makes it request state.
    gate: ApprovalGate = field(default_factory=ApprovalGate)

    #: Tools this conversation approved for the rest of its life.
    allowlist: set[str] = field(default_factory=set)

    #: Routing tier hint (``auto`` unless a surface asked for another; ``local_only`` after
    #: ``/local-only on``).
    session_mode: str = "auto"

    #: A question a confident export-control verdict held is NOT kept here: a web chat builds a
    #: scope per request, so it lives with the conversation (``held_question``, in
    #: ``session.context``) where the next request finds it.

    #: The held question the person chose to send as public, once (``/send-to-cloud``).
    send_anyway: str = ""

    #: The held question the person chose to answer on the on-site model, once (``/answer-on-site``).
    answer_on_site: str = ""

    #: ``ask`` | ``plan`` | ``agent``: how much of the loop this
    #: conversation runs. See ``ChatAgent.set_interaction_mode``.
    interaction_mode: str = "agent"

    #: A mode for the NEXT turn only (``/review`` reads in plan semantics without changing the
    #: standing mode). Consumed by ``ChatAgent._begin_turn_mode``.
    next_turn_mode: str = ""

    #: The mode the turn in flight resolved to. Tool dispatch reads this, so a call the model emits
    #: against a mode that withheld the tools is refused where it would run.
    turn_mode: str = ""

    #: Images queued for the next turn's API call.
    pending_images: list[Any] = field(default_factory=list)

    #: Reasoning effort this conversation's model calls ask for ("" = the provider's own default). Set per request
    #: by a serving surface (an OpenAI ``reasoning_effort``); the gateway sends it only to models that take one.
    reasoning_effort: str = ""

    #: The effort decided for the user turn in flight (``axiom.llm.effort_seat.EffortDecision``), or None. Decided
    #: once where the turn opens; every model call of the turn is shaped to it, so a tool-result round keeps it.
    effort_decision: Any = None

    #: The workspace brief injected into this conversation's system prompt.
    workspace_context: str = ""
    #: ADR-074 C2 — when this turn is answered BY a subject-matter-expert
    #: agent rather than by the default assistant, the SME's persona and its
    #: skill namespace ride here. Set by `axiom.agents.delegation`, never by a
    #: caller choosing its own authority: a delegate answers as itself, with
    #: its own bounded toolset, or the delegation means nothing.
    agent_persona: str = ""
    agent_namespace: str = ""
    #: Who asked, so delegated work has an owner across channels.
    agent_requester: str = ""
    #: Who this turn's request comes from, for the export-control router: ``person`` (every
    #: surface, the default) or ``system`` (Axiom's own agent answering an internal question,
    #: set only by `axiom.agents.delegation` for the agents ``ask`` path). A ``system`` turn skips
    #: the model classifier; declarations and the keyword stage still apply (ADR-293).
    request_origin: str = "person"

    #: Whether this conversation's system prompt may include the sources read
    #: from the operator's own machine: the repository's project file, the
    #: personal context file under that root's dotted config directory, and
    #: the operator's prompt library. ``True`` is what a terminal has always
    #: had, where the operator is the person asking. A surface answering other
    #: people declares ``False``; ``HeadlessChat`` does so for every scope it
    #: mints, so a serving surface is safe without its author knowing these
    #: sources exist.
    include_operator_local_prompts: bool = True

    #: The corpora this conversation's retrieval may draw candidates from.
    #: ``None`` means every corpus, which is what a terminal has always had and
    #: what an administrative caller wants. A surface answering other people
    #: names the ones it may read, and ``HeadlessChat`` names
    #: :data:`SHARED_CORPORA` on every scope it mints, so the operator's own
    #: corpus is out of reach without the surface's author knowing it exists.
    #:
    #: This is a corpus filter, and it is in addition to the access filter, not
    #: instead of it: retrieval also drops every chunk whose own tier or
    #: classification is above what the asking person may read
    #: (``axiom.rag.retriever.access_context_for_principal``). The corpus filter
    #: runs in the store's own query, so it also keeps one conversation's
    #: material out of the candidate window rather than dropping it after fusion.
    retrieval_corpora: list[str] | None = None

    #: Whether this conversation's transcript is indexed into the node's
    #: internal corpus when a turn ends. ``True`` is what a terminal has always
    #: had, where the transcript being retrievable next week is the point. A
    #: surface answering other people declares ``False``: one person's
    #: conversation in a corpus everybody reads is the write half of the same
    #: disclosure ``retrieval_corpora`` closes on the read side.
    index_transcript: bool = True

    #: What the person's screen in the web app showed when they asked: the parsed, bounded view
    #: context (``view_drive.parse_view_context``) for THIS request. Ephemeral by design: it goes
    #: into the system prompt and never into the session's messages, so the transcript stays the
    #: person's words. ``None`` everywhere but the web surface, so a terminal turn is unchanged.
    view_context: dict[str, Any] | None = None

    #: The conversation's subject log (``subject_log.SubjectLog``): what earlier answers showed and
    #: which is current. The web route loads it from the chat store per request and saves it after
    #: the turn; a terminal keeps it here for the life of the scope. Created on first use.
    subject_log: Any = None
    #: What this turn's words point at (``referents.Resolution``), decided before the model.
    resolution: Any = None
    #: The answer's first line, saying what the turn used ("Rods, 3 Dec 09:45–09:50 CST, as on your chart.").
    answer_lead: str = ""
    #: The first line already went out, streamed before the model's words.
    lead_streamed: bool = False

    #: The ui_commands this turn sent to the page, from a ``ui_*`` tool or the planner.
    ui_commands: list[dict[str, Any]] = field(default_factory=list)
    #: What this turn's planner said of a chart's setting (what changed and what it was, or why
    #: nothing did): the turn's whole answer, in those words.
    drive_said: list[str] = field(default_factory=list)

    #: This turn's data reads ``(tool, args, result)``, from which the answer's one chart
    #: block is built when the turn ends (charts.answer, ADR-216). Never stored.
    chart_reads: list[Any] = field(default_factory=list)

    #: The prebuilt chart this turn's question matched before any model was asked
    #: (charts.prebuilt_match): its outcome and the channels it draws. Never stored.
    prebuilt_chart: dict[str, Any] | None = None

    #: The last stage this turn said of a chart it is building for the question (an index into
    #: ``prebuilt_match.STAGES``; -1 when none yet), or None when the turn says none.
    chart_progress: int | None = None

    #: This turn's gold data reads ``(tool, args, result)``, from which the answer's served
    #: values (unit, source, as-of, quality, mark) are lifted when the turn ends. Never stored.
    served_reads: list[Any] = field(default_factory=list)

    #: A line appended to this turn's answer (where a focused-chart number came from).
    answer_footer: str = ""

    #: What this turn's own reads found, said plainly: the answer when the model returned none.
    answer_facts: str = ""

    #: This turn's own reads answer the question whole (a chart's series): the model only
    #: describes them, with no tools offered.
    answered_by_reads: bool = False

    #: What became of the readings the data checks flagged in this turn's own reads: ``left_out``
    #: of the numbers quoted, ``used`` in them, or ``""`` (none flagged). The answer's note says it.
    answer_flagged: str = ""

    #: Names of the tools the most recent turn ran, in order.
    last_turn_tools: list[str] = field(default_factory=list)

    #: The ones among them that answered: a read the node refused (a rate limit, a
    #: scope) ran but measured nothing, and must not make an answer a measurement.
    answered_turn_tools: list[str] = field(default_factory=list)

    #: The ones that failed, each ``(tool, what it said)``: an answer with no text says these.
    failed_turn_tools: list[tuple[str, str]] = field(default_factory=list)

    #: Chunks retrieved for the in-flight turn, checked against the model's
    #: citations by the retrieval audit.
    last_retrieved: list[Any] = field(default_factory=list)

    #: What the most recent answer's own citations turned out to be worth.
    #: Set on every completed turn, including turns where nothing was
    #: retrieved — an answer that cites a source when the retriever returned
    #: nothing has invented its evidence, and that is the case worth seeing.
    #: A ``ProvenanceFinding``; ``None`` before the first answer.
    last_provenance: Any | None = None

    #: The model's reasoning in the most recent turn, every round's in order,
    #: kept apart from the answer so a surface can show it folded away, or not
    #: at all. Empty when the model reported none.
    last_reasoning: str = ""

    #: The most recent turn ended in reasoning with no answer, so the text it
    #: returned is that reasoning (or empty) rather than an answer.
    last_reasoning_only: bool = False

    #: The PromptComposer from the most recent system prompt, read by the
    #: prompt-composition observability record.
    last_composer: Any | None = None

    #: The query and start time of the in-flight turn, for that same audit
    #: and for the turn deadline below.
    turn_query: str = ""
    turn_start: float = 0.0

    #: How many tool rounds one turn of this conversation may run.
    max_tool_rounds: int = MAX_TOOL_ROUNDS

    #: Wall-clock seconds one turn of this conversation may take, measured
    #: from ``turn_start``. ``None`` means no time bound, which is what a
    #: terminal has always had. A serving worker sets one.
    turn_deadline: float | None = None

    #: Cancellation for the in-flight turn. Cancelling one conversation must
    #: not stop another, so the event is per scope. A turn that runs out of
    #: time never touches this: an interruption and a timeout are different
    #: events and a reader has to be able to tell which happened.
    cancel_event: threading.Event = field(default_factory=threading.Event)

    #: Called with every streaming chunk the moment it arrives, or ``None``
    #: for the terminal's behaviour, which is what a terminal has always had.
    #:
    #: The render provider is a *pull* contract: it is handed an iterator, it
    #: owns the loop, and it returns a string when the stream is finished.
    #: That fits a terminal and fits nothing else, because a caller wanting to
    #: write one server-sent-event frame per delta never gets control back
    #: between chunks. This is the push half. A serving worker sets one per
    #: request; both contracts run together and neither displaces the other.
    #:
    #: Contract:
    #:
    #: * called once per chunk, in order, in whichever branch the streaming
    #:   helper takes, and before that helper's cancellation and deadline
    #:   checks, so a chunk that was produced is delivered rather than lost
    #:   to a race with the clock;
    #: * raising does not end the turn. The agent absorbs the failure, logs
    #:   it once per stream rather than once per chunk, and carries on, since
    #:   a consumer that went away is not a reason to abandon generation;
    #: * if the callable also has a ``close`` method, the agent calls it
    #:   exactly once when the stream ends, however it ends, including on a
    #:   cancellation and on a turn that ran out of time. A consumer holding
    #:   buffered state flushes there. A plain function needs none.
    #:
    #: See ``utterances.utterance_aggregator`` for a consumer built on this
    #: that reports whole clauses rather than tokens.
    on_chunk: Callable[[StreamChunk], None] | None = None

    def __post_init__(self) -> None:
        self.validate_budgets()

    def validate_budgets(self) -> None:
        """Reject a budget no turn could run under.

        Zero rounds means a turn that never calls the model; zero or negative
        seconds means one that is over before it starts. Both are caller
        mistakes worth a message rather than a silent empty answer. Checked
        at construction and again when a turn starts, because a worker that
        recycles a scope can set a field after building it.
        """
        if self.max_tool_rounds < 1:
            raise ValueError(f"max_tool_rounds must be at least 1, got {self.max_tool_rounds!r}")
        if self.turn_deadline is not None and self.turn_deadline <= 0:
            raise ValueError(
                "turn_deadline must be a positive number of seconds, or None for "
                f"no time bound, got {self.turn_deadline!r}"
            )

    def time_remaining(self, now: float) -> float | None:
        """Seconds left before this turn's deadline, or ``None`` when unbounded.

        ``now`` is passed in rather than read, so the caller owns the clock and
        this stays a pure function of the scope.
        """
        if self.turn_deadline is None:
            return None
        return self.turn_deadline - (now - self.turn_start)



def serving_scope(session=None, **overrides) -> ChatScope:
    """A scope for a surface answering SOMEBODY OTHER THAN THE OPERATOR.

    Three declarations, all of them the difference between a private
    conversation and a disclosure:

    - ``index_transcript=False`` — this request's conversation is never
      written where a later request could retrieve it;
    - ``retrieval_corpora=shared_corpora_for(None)`` — and so never
      :data:`OPERATOR_LOCAL_CORPUS`, which holds this machine's own chat
      transcripts and would otherwise reach the prompt of whoever asks;
    - ``include_operator_local_prompts=False`` — the operator's project file,
      personal context file and prompt library stay out of a stranger's
      prompt.

    They live here, in one factory, because they had lived in one surface's
    constructor. Any second serving surface had to remember all three, and the
    HTTP surface did not: it ran on the DEFAULT scope, where
    ``index_transcript`` is True. That was harmless only for as long as the
    surface never saved a session file, since the indexer reads the file — a
    protection made of an omission, which held until the day the surface
    started persisting conversations.
    """
    scope = ChatScope(
        session=session if session is not None else Session(),
        include_operator_local_prompts=False,
        retrieval_corpora=list(shared_corpora_for(None)),
        index_transcript=False,
    )
    for name, value in overrides.items():
        setattr(scope, name, value)
    return scope


__all__ = [
    "MAX_TOOL_ROUNDS",
    "OPERATOR_LOCAL_CORPUS",
    "serving_scope",
    "SHARED_CORPORA",
    "shared_corpora_for",
    "ChatScope",
]
