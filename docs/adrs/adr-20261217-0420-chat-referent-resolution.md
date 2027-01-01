# ADR-20261217-0420: Chat resolves "this", "that" and "the previous one" deterministically, before the model, from the screen and a stored subject log

**Status:** Accepted
**Related:** [spec-chat-prompt-pipeline.md](../specs/spec-chat-prompt-pipeline.md) §2b, [spec-routing-strategies.md](../specs/spec-routing-strategies.md) C3 and C10 (`request-intent`), ADR-052 (schema per extension), ADR-182 (expand, then contract), ADR-113 (deterministic answering)

## Context

People point in conversation: "this window", "the previous one", "same period", "an hour
earlier", "broaden it", "zoom in on the valves during that time", "with that definition". The chat
left every pointer to the model. On a production node the model lost the pointer between turns, and
the deterministic pre-reads, which read today when a question carries no window, filled the gap: on
2026-12-09 a principal investigator asked about one day and was answered about today several times
until he restated the whole window in each message. On 2026-12-16 the chat could not see the zoom
on his chart, so he typed it, and later he referred to a definition he had typed earlier.

Two things were missing: a record of what earlier answers showed that outlives one request, and a
single place, before the model, that decides what a pointer means and hands the result to the reads
and the model as facts.

## Decision

We add a deterministic **referent resolver** as a pre-model stage of the chat turn and a
**per-conversation subject log** stored with the conversation.

- A *subject* is a structured referent (kind, channels, site, window and zone, value range,
  parameters, source, a short label). It never holds a reading.
- The log is stored in the chat schema (`chat_subjects`, through `session_for("chat")`), bounded
  to 24 subjects, replaced per conversation in one transaction, and deleted when the conversation is
  deleted. Its migration only adds a table.
- The resolver reads the message against a closed table of reference forms kept in data
  (`chat/referent_phrases.toml`, extensible without code), the request's `view_context` and the log,
  with a fixed priority: explicit selection, the chart last touched at its zoom, the focused chart,
  the most recent subject an answer showed, earlier ones by ordinal. Words naming a day, a clock
  range or a channel win over the subject's. Two candidates within a declared margin produce a
  clarifying question with structured choices, and the turn reads nothing and calls no model.
- The resolution is injected as a facts block, fills missing window and site arguments of data
  reads, drives the turn's own reads (so the read-today default never runs for a resolved turn), and
  becomes the answer's first line. The current subject is sent to the web app as a `subject` frame
  and can be read, set and cleared over HTTP.

## Options considered

- **Leave it to the model with a better prompt.** Lost: the failures above happened with the
  conversation in the prompt; a model that ignores client tools (a site node's) cannot be relied on
  to carry a window, and nothing would stop the read-today default.
- **Keep the log in the session payload (`chat_sessions.payload.context`).** Lost: the payload is
  rewritten on every save and is not queryable or separately deletable; a table keeps the log
  bounded, inspectable and removable with the conversation, per ADR-052.
- **A model-based coreference step.** Lost: not deterministic, adds a model call to every turn, and
  cannot be tested row by row; the phrase table can grow in data when a new form is seen.

## Consequences

- A new pre-model stage (spec-chat-prompt-pipeline §2b) and a new stored record that a later release
  must keep readable (expand-only; any contraction follows ADR-182).
- The web app gains a contract to build against: the `subject` and `clarify` frames and the
  `/conversations/{id}/subject` endpoints. The appkit chip and choice buttons are separate work.
- The phrase table is now the place a missed reference form is fixed; each new form needs a test row.
- A terminal session keeps its log in memory for the life of the session; only the web store persists it.
