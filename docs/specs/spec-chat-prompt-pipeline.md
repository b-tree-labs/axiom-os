# Spec: Chat Prompt Pipeline — the trustworthy-answer turn contract

**Status:** Draft (2026-09-18) · **Decision:** ADR-113 (deterministic answering), ADR-115 (capability-scoped data answering) · **Related:** [prd-deterministic-quantitative-answering.md](../prds/prd-deterministic-quantitative-answering.md), [spec-output-provenance-gate.md](spec-output-provenance-gate.md), [spec-analytics-tool.md](spec-analytics-tool.md), [spec-medallion-answering.md](spec-medallion-answering.md), [spec-prompt-registry.md](spec-prompt-registry.md) (templates), ADR-054 (model tiers), ADR-072/073 (capability projection), ADR-114 (authority gates).

## 1. Purpose & scope

Defines the **turn pipeline** every Axiom chat surface runs — the ordered stages between a user
message and a delivered answer, with each stage's contract and failure posture. This is the
productized form of what today exists as a consumer-layer serving implementation; the ONE-chat
extraction implements this spec, and any surface (CLI, HTTP, MCP-fronted client) MUST traverse
the same pipeline so one identity, one policy, and one answer quality hold everywhere.

Out of scope: transport details (spec-serve), template file format (spec-prompt-registry),
retrieval internals (spec-rag-architecture).

## 2. The stages (ordered; each names its failure posture)

| # | Stage | Contract | On failure |
|---|---|---|---|
| 1 | **Command expansion** | A bare `/command` (or unfilled palette template) expands to real intent BEFORE retrieval and the cache key; the rewritten turn is what the model sees | pass through unexpanded |
| 2 | **Persona resolution** | Client system message wins; else persona model-suffix; else the caller's role default. Resolved BEFORE the cache key so personas never share cached answers | default persona |
| 3 | **Identity + access context** | Resolve principal (`@name:context`); derive access tiers from the person's clearance (`retriever.access_context_for_principal`); authz decision logged (enforcement per deployment flag; ADR-114 gates tool effects regardless). A served conversation with no principal is anonymous, never the operator | unidentified → public tier only |
| 3a | **Deployment conventions** | The prompt registry's templates tagged `conventions` join the policies layer of every turn, on every surface and scope (spec-prompt-registry §3a) | an unreadable declared convention fails the turn; never served without it |
| 4 | **Cache key** | `hash(data-epoch + persona + principal + non-system history)`; degraded/suppressed answers are NEVER cached | cache miss |
| 5 | **Query rewrite** | Standalone search query via the fast tier (ADR-054 SMALL_MODEL); bounded tokens | raw message; retrieval never breaks |
| 6 | **Retrieval** | Hybrid (dense + BM25 → RRF → rerank) with the stage-3 access tiers enforced fail-closed. Runs only for a turn that asks about documents (§2a); a candidate only the vector ranking found, below `retriever.MIN_VECTOR_ONLY_SIMILARITY` (0.15), is never returned, on every surface | empty hit set |
| 6a | **Referents** | What "this", "that" and "the previous one" point to, from the message, the screen and the subject log, deterministically (§2b); the facts, the reads' window and site and the answer's first line follow from it | resolves nothing; a close call is asked, never guessed |
| 7 | **Tool loop** | Tools = the **discovered** capability set (ADR-072/073 projection: generic medallion verbs, declared quantities, bespoke pack verbs, the analytics tool). Multi-round; every dispatch rides `invoke_capability` (ADR-114 identity + effect gates). **Hardcoded dispatch tables are non-conformant.** Every tool offered is dispatchable (manifest-declared tools included); a call to a name outside the table this turn offered is answered to the model with the nearest offered names and is neither run, put to approval, nor rendered to the user | tool error → typed error result to the model; never fabricated data |
| 8 | **Determinism directive** | The system prompt routes aggregate/fit/rate computation to deterministic tools (analytics / medallion verbs); the model narrates, tools compute | — |
| 9 | **Output-provenance gate** | Fail-closed: a specific value not grounded in this turn's evidence (retrieved docs, tool results, prior turns, published constants — unit-scale-aware) is suppressed and replaced by the configured abstention; suppression is traced with the pre-gate answer | suppression IS the failure handling |
| 10 | **Stamp + persist + trace** | Data-epoch stamp on the answer; memory append; cache write (only clean turns); append-only turn trace incl. gate decisions | best-effort; never blocks the answer |

## 2a. Whether a turn retrieves, and the time each step took

`chat.retrieval_scope.question_kind` decides from the turn's own words, with no model call, and
the kind is recorded on `turn_data.retrieval`:

| Kind | When | Retrieval |
|---|---|---|
| `conversation` | The whole message is a greeting, thanks, acknowledgement or farewell ("good morning", "thanks!", "ok", "bye"), any case or punctuation, optionally followed by a name ("thanks axi", "good morning, Sam"). Whole-message only: "good morning, what is the limit?" is not conversation | None: no embedding, no store search, `last_retrieved = []`, no sources |
| `data` | Asks to be shown, tabulated or aggregated, or a prebuilt chart matched, and names no document | None |
| `both` | Data words and document words together | Runs; a hit below `MIN_SIMILARITY_BESIDE_DATA` (0.5) is dropped before the prompt |
| `documents` | Anything else | Runs, under the retriever's floor below |

**The documents floor** lives in the shared retriever (`axiom.rag.retriever.retrieve`,
`min_vector_similarity`, default `MIN_VECTOR_ONLY_SIMILARITY` = 0.15, mirrored as
`retrieval_scope.MIN_SIMILARITY_FOR_DOCUMENTS`), so chat, `search_docs`, MCP and the CLI return the
same list (ONE-3). A candidate that only the vector ranking found and whose similarity is below the
floor is skipped before the limit is filled. A candidate any keyword, identifier or name ranking
found is kept whatever its vector score: the words matched, and a weak or mismatched embedder
must not cost a keyword answer. Keyword-only retrieval (no embedding provider, or a corpus in
`keyword_only_corpora`, where every similarity is 0.0) is unchanged. The value is deliberately low:
embedders differ in range, and some score related text at only 0.3 to 0.4.

**Per-step timings.** Every turn records wall time per step (`chat.turn_timings`), exclusive of
the steps inside it, on `turn_data.timings` (milliseconds): `gateway` and `setup` (the web route
building the process gateway and the headless agent), `route` (classification), `self_answer`,
`chart`, `retrieval` (embedding included), `prompt` (system prompt and messages), `tool_select`,
`model` (every model call, with `model_calls`), `tools`, `persist` (the web route's save), `other`
and `total`. The surface that opens the turn first owns it: the web route (`api._stream_turn`),
so setup and persistence are inside it, and the agent's own turn joins. One INFO line per turn,
logger `axiom.extensions.builtins.chat.turn_timings`:

    chat turn timings: setup=40ms route=3ms retrieval=612ms prompt=21ms model=2140ms persist=6ms other=12ms model_calls=1 effort=low total=2834ms session=<id>

`effort` is the reasoning effort decided for the turn (spec-routing-strategies C10), present when one was decided.

In the stable layout (`chat.prompt.stable_layout`) the system part is ordered platform, site, person, conversation: each stable contribution declares an `owner`, an undeclared one is the conversation's, and `PromptParts.prefix_hashes` gives a hash per layer. A model steered by a system line gets its effort line after the words of the newest person's message, not in the system part (spec-routing-strategies C22 rule 5).

Before each model call the steps so far are handed to the gateway (`Gateway.note_steps`), and that
call's trace carries them as the optional key `step_ms`. Timing never raises into a turn.

## 2b. What "this", "that" and "the previous one" point to (referents)

Decision: ADR-20261217-0420. Code: `chat/referents.py` (resolver), `chat/referent_phrases.toml`
(the reference forms, in data), `chat/subject_log.py` (the log and its store). Tests:
`chat/tests/test_chat_knows_what_this_means.py` (RF-1 to RF-10 and the 2026-12-16 sequence).

A stage between persona/identity and the tool loop: after the person's message is added and before
the screen planner, the reads and the model, one deterministic resolver turns the message, the
request's `view_context` and the conversation's subject log into a **resolution**. No model call.

**Subjects.** A subject is a structured referent, never a reading:

| Field | Meaning |
|---|---|
| `id` | Generated, 12 hex characters |
| `kind` | `chart`, `table`, `stats_result`, `window`, `definition`, `answer` |
| `channels`, `site` | `feed:channel` refs and the site they are read from |
| `window` | `{from, to, zone}`: UTC instants and the clock they are read on |
| `whole` | The whole stretch a chart was drawn over, when `window` is a zoom into it |
| `value_range` | The value axis's zoom by unit, `{"W": [lo, hi]}`, when the chart has one |
| `params` | Only `fn` (a statistic), `rule` (a typed definition, 240 characters at most), `verb`, `bucket` |
| `source` | `selection`, `chosen`, `last_touched`, `focus`, `on_screen`, `answer:<turn>`, `typed:<turn>` |
| `label` | Short and human: `Valve a pos, Valve b pos · 3 Dec 09:45:44–09:50:02 CST` |

**The subject log.** Per conversation, an ordered log of the subjects answers showed (a chart's
series and window, a statistics read's parameters, a definition the person typed, detected by the
table's `[[definition]]` patterns) and which one is current. Bounded to 24 (`MAX_SUBJECTS`; the oldest
goes first, the current one stays). Stored in the chat schema, table `chat_subjects` (migration 0005,
expand only), one row per subject, replaced per conversation in one transaction. The web route
loads it before the turn and saves it with the conversation; deleting (archiving) a conversation
deletes its subjects; a terminal keeps it on its scope. Written only through `Subject.to_dict`, whose
keys are `referents.SUBJECT_FIELDS`.

**The resolver.** The message is matched against the phrase table; each match names a family and
an operation, and the strongest match sets the operation (a deictic only points: "zoom in on this"
is a zoom). Families as shipped:

| Family | Examples | Operation |
|---|---|---|
| deictic | this, that, these, those, in it, there | `refer` |
| anaphoric | same window, above, again, the last chart | `refer` |
| ordinal | the first one, the second chart, the previous one, the one before | `refer` (by position in the log) |
| time_shift | an hour earlier, two hours later, the day before, next morning, same time yesterday | `shift` |
| window_edit | broaden, widen, zoom out, narrow, zoom in, extend to 11:30, zoom in on X during that time | `widen`, `narrow`, `zoom_in`, `extend` |
| channel_edit | also show X, add the valves, without X, just power | `add_channels`, `remove_channels`, `only_channels` |
| carry_forward | and the standard deviation?, those statistics | `stats` |
| definition | with that definition, using that rule | `apply_definition` |
| return | back to the valves, go back to the first chart | `return` |
| compare | compare this with December 8, this vs the flow | `compare` |
| correction | no, I meant December 3, not 8 | `correct` |

A message that only points (`refer`) and says nothing about something shown ("what does this
mean?") resolves nothing. A form is added in data (`referents.load_table(extra=[...])`, or a row in
the TOML file), never in code.

Candidates, in priority order: an explicit `selection` (1.0); the subject the person chose (a chip or
a clarifying choice, 0.95); the chart last touched (`focus_reason: touched`, 0.9) at its current zoom
(`window`, not `whole`); the focused chart (0.8; `latest` 0.75); with no focus, the one chart on
screen (0.8) or every chart in view (0.6 each); the most recent subject an answer showed (0.7). An
ordinal or a return picks from the log by position, or by channel words ("back to the valves").

Explicit content wins: a clock range and a day replace the window; a clock range alone takes the
subject's day ("broaden this time window to 9:43 to 9:52"); a day alone moves the subject's clock
times to that day ("show that for December 3"; a correction drops its "not 8"); a channel the message
names replaces the subject's channels unless the form adds or removes. Window edits double
(`widen`) or halve (`narrow`, `zoom_in` on a chart that is not already zoomed) about the centre; a
zoom in on a zoomed chart is its zoom.

**Ambiguity is asked.** When the top two candidates are within `MARGIN` (0.05) and differ, the turn
answers with a short question and nothing else: no read, no tool, no model. The choices go into the
log as pending, and a typed ordinal ("the second one") or a chip pick answers the original question.

**What the turn does with it.** The resolution is recorded on `turn_data.referents` (families,
operation, confidence, source; none of the message's words) and:

1. joins the prompt as a compact facts block (the subject, channels, site, window in UTC and its
   zone, the operation, a definition to apply, and the instruction not to read today or a default
   window);
2. supplies the turn's own reads (`referents.subject_calls`): a series read for an operation that
   draws (zoom, shift, channel edits, return, compare, correction), else `data.show` for the peak (and
   low when asked); a statistic `data.show` does not compute is left to the model;
3. fills a data read's missing `site` and window (`start`/`end`, or `window`) when the model calls
   one (`referents.apply_tool_defaults`); what the call said is never replaced;
4. turns off the focused-chart and named-channel pre-reads for the turn, so the read-today default
   never runs when a subject resolved;
5. leads the answer: its first line says what was used, `Valve a pos, Valve b pos, 3 Dec
   09:45:44–09:50:02 CST, as on your chart.` Streamed, it is sent before the model's words.

After the answer, what the turn showed is recorded in the log (its own reads' parameters, else the
model's newest windowed read, else the resolved subject) and becomes current.

**The contract for the web app's subject chip.** Streamed frames on the message route:

    data: {"subject": {"id": "4c1f0a9e2b7d", "kind": "chart", "source": "last_touched",
           "label": "Valve a pos, Valve b pos · 3 Dec 09:45:44–09:50:02 CST",
           "window": {"from": "2026-12-03T15:45:44Z", "to": "2026-12-03T15:50:02Z", "zone": "America/Chicago"},
           "channels": ["example.panel:valve_a_pos", "example.panel:valve_b_pos"], "site": "example-site"}}

    data: {"clarify": {"question": "Which do you mean: Power · 3 Dec 09:00–11:00 CST, or Flow · 8 Dec 09:00–11:00 CST?",
           "choices": [{"id": "…", "kind": "chart", "label": "Power · 3 Dec 09:00–11:00 CST", "source": "on_screen", …},
                       {"id": "…", "kind": "chart", "label": "Flow · 8 Dec 09:00–11:00 CST", "source": "on_screen", …}],
           "ask": "what was the peak in that chart?"}}

A choice has the subject shape. The page renders choices as buttons; a pick sends the message
again with the choice: `POST /conversations/{id}/messages {"content": <ask>, "subject_id": <choice id>}`.
The same message body takes `"clear_subject": true`. Endpoints: `GET /conversations/{id}/subject`
returns `{"subject": <current or null>, "subjects": [<log, oldest first>]}`; `PUT` with `{"id"}` makes
one current (404 for an id not in the log); `DELETE` clears the current subject (204) and keeps the
log. `GET /conversations/{id}` carries `"subject"` too. Visibility follows the conversation's (404 when
it is out of scope).

**An older web app.** Every new field is optional. A view without `whole`, `value_range`, `layers`,
`in_view` or `focus_reason`, with no chat charts, or only a summary, resolves from what it has and
then from the log; no view at all resolves from the log.

## 3. Capability-scoped behavior (the three install modes)

The pipeline is identical in all modes; only stage 7's discovered set differs
(prd-deterministic-quantitative-answering §7): chat-core → no data verbs → quantitative
questions about operator data abstain cleanly at stage 9; +data platform → generic
`gold.*` verbs answer them; +domain packs → curated declared verbs sharpen them. Coverage
reconcile runs against the discovered set.

## 3a. Identity and session start (surface contract)

- The identity layer opens with a sentence built from the active branding: the assistant is the
  product's mascot in the product, and internal agent names and roles (the platform's design
  vocabulary) are not an introduction.
- A session states at start which model it uses, where that model runs (this machine, or the
  serving host), and how to switch it; a product adds its own start lines through
  `BrandingConfig.chat_context_fn` (for example, what the session is connected to).
- Run under the platform's own command where a product that declares its command is installed,
  the CLI names that command once on stderr.
- Log records are operator diagnostics: they go to the user-state chat log, and to stderr only
  with `--verbose`; they never interleave with the conversation.
- Streamed model output is decoded as UTF-8 (SSE is UTF-8 by definition, whatever the
  `Content-Type` omits). A terminal renderer strips control characters and degrades characters
  its console encoding cannot represent, so its line accounting matches the terminal.

## 3b. A model too small for the turn, and the per-answer footer

- When the answering model's context window cannot hold the turn (the tool definitions are
  usually most of it), the turn says so plainly: it names the model, its context window, the
  approximate size of the request and of the tool definitions, and the command that configures a
  larger provider (`<cli> connect list`, then `<cli> connect <preset>`). It never retries the
  request without its tools to make it fit: a tool-less answer to a question about the person's
  data is invented, and reads as tool-cited. (The tool-less retry remains only for a server that
  rejects the `tools` parameter itself.) Streaming and non-streaming turns behave the same; the
  gateway marks such a response `error = CONTEXT_WINDOW_EXCEEDED`.
- Every turn that reached a model ends with its footer (`render_status`: model, tokens, cost or
  "unpriced", tier, where it ran), whether it ended in an answer, a refusal like the one above,
  an unrunnable tool attempt, exhausted tool rounds, or the turn deadline.

## 3c. The web app's screen, and changing it from chat (dual drive)

The streamed reply (`?stream=true`, `text/event-stream`) carries `Cache-Control: no-cache` and
`X-Accel-Buffering: no`, so a reverse proxy that buffers by default passes each frame and the
`: keepalive` comment (every 8 s) on as sent; without them a buffered stream went silent past the
client's 30 s limit and the turn ended on screen (#1710).

The web surface sends `view_context` with each message (`POST /api/v1/chat/conversations/{id}/messages`).
Its shape is appkit's `chat/viewContext.ts`, schema `axiom.view_context/1`, mirrored by
`chat/view_drive.py`: route, screen, site, binding, the open groups and graphs (`key` is
`<group>/<graph>`), the focused graph key, the selection, the actions the page accepts
(`create_chart`, `update_chart`, `remove_chart`, `focus`, `set_window`, `open_view`, `set_control`), the views it can
open, flags, and a prose summary. A graph also says its chart `kind` and its `controls` (id, type,
label, current value, options), so the model can name a kind on create or update (checked against the
ChartSpec 2.0 registry, ADR-214), create a chart from a whole `spec`, and move a slider, dropdown,
toggle, segmented picker, range or playback with `set_control` (refused with a reason when the chart has
no such control or the control cannot take the value). On a flame or icicle chart, `focus` may carry a frame `path`
(`'a;b;c'`), which zooms the chart's `path` control to that frame; search, invert and direction are
ordinary `set_control` targets. On a 3D chart (`mesh3d`, `surface`, `scatter3d`, `volume`), `set_camera` takes a view
(`iso`, `top`, `side`, `front`) or `{azimuth, elevation, zoom}`, and `focus` may carry an `element` id
to pick. A chart in a chat answer also says where its reader has it: `message`, `whole` (the stretch drawn;
`window` is the part looked at), `value_range`, `data`, `clock`, `layers`, `hidden`, `view`, `in_view`
and `expanded`, and the context says why a chart has focus (`focus_reason`: `touched`, `in_view`,
`latest`). These are kept, bounded, for the referent resolver (§2b) and never hold a reading. A
terminal sends none, and nothing below happens there.

- **Hidden from the transcript.** The context is parsed, bounded (16 KiB; 8 groups, 24 graphs, 32
  series a graph; the focused graph is kept through every cut and `truncated` says something was
  dropped) and carried on the request's scope (`ChatScope.view_context`). It is rendered into the
  `session_memory` layer as a description of the person's screen, not an instruction. It is never
  added to the session's messages and never stored with the conversation. The older
  `{surface, summary}` shape and a bare string are read as summary-only context with no actions.
- **Actions.** A command is validated against the view (the graph exists, a window has both ends
  and ends after it starts, the screen accepts the action, a view exists) and travels as a
  `ui_command` SSE frame carrying `id`, `auto` and `source`. The page applies it through its own
  handlers, with an undo. Nothing on the node changes.
- **Two paths, never both.** A model that calls client tools gets `ui_<action>` tools for the
  actions the view accepts (READ: they only propose). A model that ignores client tools (a site
  node's chat runs its own verbs) cannot, so a deterministic planner reads clear requests first
  ("plot X for <day>", "add Y to that chart", "remove ...", "zoom to <day>", "open <view>",
  "focus <name>"), resolving series names against the bound site's channel list (`data.channels`)
  by name tokens, by coverage of the requested window, and with modelled or estimated feeds ranked
  below measured ones. When it plans, the tools are withheld that turn; a name nothing matches is
  said, not guessed.
- **The focused chart, answered from its series.** A question about the focused chart reads each
  of its series (up to four) with `data.show` over the chart's window before the model answers
  (the maximum always, the minimum when it is asked about), through the ordinary tool loop, so the
  turn is a measurement. The numbers go into the prompt and the answer ends with a line saying in
  plain words where they came from ("From the instrument panel's measured readings, hourly peaks;
  times are CST."). The verb, site, refs, window and bucket are kept as the turn's provenance
  (`turn_data.answer_provenance`), never in the answer's words.
- **A site node is asked whole.** For a provider placed on a remote node the round is not
  streamed: the node gates its whole answer before sending any of it, and only the non-streaming
  response carries `x_verbs_called`, without which an answer the node read with its own verbs was
  labelled "not a measurement".
- **A bound data question that names a channel is read here.** When the question names a channel
  the bound site lists (`data.channels`) and nothing else has read it this turn, the turn reads it
  before the model answers: `data.latest` for latest/current/now, otherwise `data.show` (maximum,
  and minimum when asked) over the named day or the latest day. A node whose model has no tools
  for the site still gets a reading this way, and the answer carries the source line. A read the
  node refused with a rate limit is tried once more after a pause, inside the turn's deadline.
- **An answer reads as plain words.** (`chat/plain_words.py`) A data answer names each quantity by
  the label the site declared (a role group's channel `label`, or the channel list's), else by its
  name spelled out (`wall_temp_1` reads "Wall temp 1"); it never shows a tool or verb name
  (`data.show`, `data__show`), a `feed:channel` ref, a role id or a feed id, and uses no inline code
  (bold marks the key values only). Times are on the site's clock (`$AXIOM_SITE_TZ` or
  `site.timezone`, else a role group's zone), the zone named once. The prompt asks for this
  (`PLAIN_RULE`, in the data rules and the grounding policy) and the turn holds it when the model
  forgets: ids become labels, tool names become words, a `Source:` sentence naming internals is
  dropped (the reads stay as the answer's citations), an ISO time is read on the site's clock.
- **A flagged reading is said calmly.** Readings the data checks flagged are named by label and
  local time, repeats merged ("power at 07:30, wall temperatures 1 and 2 at 07:30"), and the note
  says whether the numbers quoted used them. The turn's own summaries leave a flagged reading out of
  a peak, low or mean when any other reading remains ("A few readings look unreliable, so I left
  them out of the numbers above: ..."); otherwise the note says they are included and to treat them
  with caution. The marks vocabulary ("suspect", "held") and a checker's id never reach the words.
- **"Not a measurement" only when no data read ran.** A turn is a measurement when any served data
  read ran (`charts.answer.is_data_read`), whatever source offered it: a node holding its own data
  may offer `data__show` as an ordinary skill tool when the data namespace is on, and a read through
  it counts.
- **Never an empty answer.** A bound turn whose model returned no text answers with what its own
  reads found, or says plainly that the node returned no answer. An answer that ignores this
  turn's own reading (quotes none of its numbers) is led by that reading.
- **A failed lookup is said, never guessed past.** When this turn's channel or role lookup
  (`data.channels`, `data.roles`, `data.catalog`) failed and no lookup succeeded, nobody knows
  which channel answers the question: the answer says which lookup failed and why, reads out no
  channel's values, and serves no value cards, whatever the model read or recalled after it.
- **A web turn reads as the verified principal.** Its tool calls act for the handle the authz
  seam verified (`request.state.principal`), which is the handle the Library files a table under
  and gold keys a filed table's site by; a guest's turn acts for nobody, never for the node's
  operator. The conversation stays stored under its session key.

## 4. Conformance

- One pipeline implementation; surfaces differ only in transport adapters.
- Stage order is normative: expansion before cache key; persona before cache key; gate before
  stamp/persist/cache; suppressed or errored turns never cached.
- Every stage's failure posture is the one listed — a stage that fails open where this table
  says fail-closed (or vice versa) is a conformance bug.
- The turn trace must be sufficient to answer "why did the gate block this" without reproducing
  the turn (query, verbs+args, gate decision, unsupported claims, pre-gate answer).
