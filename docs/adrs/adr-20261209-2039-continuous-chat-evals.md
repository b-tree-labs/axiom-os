# ADR-20261209-2039: CURIO scores every served chat turn and every bad answer is an alarm

**Status:** Accepted
**Related:** the chat trace contract (every turn's trace carries surface, route, timing, tokens and grounding), ADR-094 (permission-aware retrieval), ADR-293 (local-only hold), `docs/specs/spec-chat-command-catalog-and-predicted-cards.md`, `docs/working/curio-research-loop.md`

## Context

A domain expert asked a deployed node a plain question about its own measurements and got
nothing useful: the request was held by a classifier that had timed out, the command offered
to release it could not work, the fallback model returned empty answers on every tool call,
and the deterministic verb that answers the question exactly was never offered to the chat.
Every one of those failures was visible in data the node already keeps (the routing audit, the
chat history, the trace server), and nobody looked until the person complained.

Three facts made that possible:

- Evaluation is a suite someone runs. Nothing scores what the node actually serves, turn by
  turn, so a regression in production is found by the people it fails.
- Traces are written but not read. They lack the person and session, and turns answered
  without a model (a hold, a refusal) leave no trace at all.
- A failed answer produces no work item. The question that failed does not become a test, so
  the same failure can return after the next change.

## Decision

**CURIO, the eval agent, owns a continuous evaluation loop on every node that serves chat, and
any served answer that fails a check raises an alarm through HERALD within minutes.**

The loop is node-side and scheduled (PULSE), not an agent left watching. Agents are invoked
only when there is something to judge or fix.

1. **Every turn is observable.** Each served turn, including one answered without a model,
   writes one trace that carries the principal, session, surface, route (model, local, held,
   refused), tools called with their outcome, retrieved sources and their tiers, and the
   answer's length. A turn with no trace is itself a failure.
2. **Every turn is scored as it is served, deterministically first.** The checks that need no
   model run on every turn: empty or no-content answer; an answer that says nothing could be
   found while a tool returned data; a hold or refusal; a tool error; a fallback route; a
   generic tool used where a promoted verb names the question; a figure with no source; a
   person's negative feedback. A judged check (CURIO's model-based scorer) runs on a sample
   and on every turn a deterministic check flagged.
3. **A failed turn is an alarm, not a metric.** HERALD notifies the node's owner with the
   trace link, the check that failed and CURIO's first diagnosis. A failure is open until a
   change fixes it and the turn's regression probe passes.
4. **Every failure grows the eval set.** CURIO writes the failed question, and permutations of
   it (rephrasings, other dates and ranges, other channels or roles with the same intent), as
   regression probes with the expected source of truth: the verb or gold object that answers
   it. A probe's expectation comes from gold, never from the model's previous answer.
5. **The whole set runs nightly against the node**, scored for data accuracy (against gold),
   readability and the rendered answer (tables and charts drawn, not raw tool output). Any
   drop from the previous night is an alarm.
6. **A daily digest** to the owner: what failed, what was fixed, what probes were added,
   open alarms by age.

Each check, probe and scorer is tenant-scoped: a node's probes read only that tenant's data, and
a site's probes live with that site.

## Options considered

- **A periodic eval suite run by a person (today).** Lost: it finds regressions only when
  someone remembers to run it, and it tests the questions we thought of, not the ones people ask.
- **An agent that watches traces continuously.** Lost: it costs model tokens for every idle
  minute and adds a component that must itself be watched. Deterministic checks on the node
  catch most failures for free; the model judges only what they flag.
- **Scoring with the trace server's own evaluators only.** Lost: it ties the platform to one
  trace provider (the trace sink is a provider seam), and it cannot see turns that never
  reached a model.

## Consequences

- A served failure becomes visible in minutes, to the owner, with its cause attached.
- The eval set grows from real use; a fixed failure cannot silently return.
- Follow-up work: traces for model-less turns and the principal and session on every trace;
  the deterministic check set as a skill with one test per check; the probe writer in CURIO;
  the nightly runner on PULSE; HERALD routes for chat alarms; the digest.
- Cost: a sampled model judgement per turn and one nightly run per node. Both are bounded by
  settings, with the bound stated in the digest.
