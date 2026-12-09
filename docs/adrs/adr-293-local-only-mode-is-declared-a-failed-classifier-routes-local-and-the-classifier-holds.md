# ADR-293: Local-only mode is declared, a failed classifier routes local, and the classifier holds rather than reroutes

**Status:** Accepted (2026-11-30, deciders: platform owner)
**Related:** [ADR-175](adr-175-export-control-is-enforced-at-the-code-not-read-from-result-text.md) (export control is enforced where the controlled code is held and run; this ADR extends it and changes none of it), [ADR-152](adr-152-the-semantic-classifier-advises-and-labels-lists-and-agreements-decide.md) (the classifier advises; labels decide), [ADR-158](adr-158-export-control-health-privacy-and-personal-data-are-regimes-of-one-mechanism.md), [ADR-207](adr-207-one-serving-mode-for-every-surface-a-bound-node-forwards-shared-reads.md), [ADR-270](adr-270-a-site-declares-its-machines-their-zones-and-the-direction-data-may-flow.md); issues [#2525](https://github.com/b-tree-labs/axiom-os-private/issues/2525) and [#2528](https://github.com/b-tree-labs/axiom-os-private/issues/2528)

## Context

A deployment wants to use public, hosted models for the large body of ordinary work, and to be
certain that some work never reaches them. Before this decision the per-question router decided
both: a keyword list and a small local model labelled each question, and their verdict picked the
route. That fails both ways. A small model is wrong in both directions, and a keyword list grows
until everything looks controlled. Worse, a classifier that errored or timed out routed the
question as public unless the caller remembered to ask for the strict posture (#2525).

ADR-175 holds that export control attaches to controlled code and its execution, and is enforced
where that code is held and run, never guessed from text. The model route needs the same footing:
the place a question may go is declared, not guessed per question.

## Decision

1. **Local-only mode is declared.** A session (`/local-only on` in chat, `--local-only` at start)
   or a workspace (setting `routing.local_only`, at project scope) can be declared local-only. In
   local-only mode every model call goes to a local placement, deterministically: a provider cleared
   for controlled content whose placement is not a hosted service. No hosted provider and no hosted
   router receives it, even one declared cleared; the gateway refuses that before anything is sent.
   The classifier is not asked. Entering is immediate. Leaving takes an explicit `/local-only off`,
   and a session cannot leave a workspace declaration. Every change is a signed audit record. A
   damaged settings file reads as local-only.
2. **A failed classifier routes local.** When the classifier errors, times out, gives an unreadable
   answer or cannot be reached, the turn routes local and the audit record says the content was not
   examined. Public is only ever an explicit verdict. The one opt-out is the posture named for it
   (`routing.sensitivity = permissive`), which never asks the classifier.
3. **The classifier is a quiet background check: it holds, it never reroutes.** Outside local-only
   mode, a confident verdict (a keyword match, or the model's plain "yes") holds the turn and offers
   one line: switch to local-only (`/local-only on`, which answers the held question locally) or send
   it anyway (`/send-anyway`, once, recorded). An uncertain or negative verdict says nothing. The
   threshold is high by design: a held turn should be rare. A surface that cannot ask the person
   keeps the safe route and sends a confident verdict local.

**Name and mapping.** The general mechanism is called local-only mode. Export control is one use of
it: work under an export-control obligation runs in a local-only session or workspace, which puts
it on models held where ADR-175 already places enforcement. The router's older session mode name
`export_controlled` is kept as a synonym of `local_only`. Other regimes (ADR-158) may use the same
mode; this ADR does not decide which.

## Consequences

- It becomes safe to switch on a public, hosted model route: what must stay local is declared, an
  outage of the classifier cannot send anything out, and a false positive costs one line, not a
  silent reroute.
- An install that asks the classifier but has none running now routes every undeclared turn local.
  With no local provider configured, those turns are refused with the reason. Such an install either
  runs the classifier, configures a local provider, or opts out by name (`permissive`).
- A turn routed local only because the classifier failed does not mark the session's content as
  controlled; nothing examined it.
- Nothing in ADR-175 changes: the sink gate, labels at ingest, and execution gating stay as decided.

## Deferred

Recorded as out of scope here, each for its own decision:

- **Data taint:** a session that retrieves or reads labelled controlled data becomes local-only.
- **Enclave sensing:** a machine in a declared `control` zone (ADR-270), network posture or
  reachability forcing or proposing local-only.
- **Bound-install rules:** on a bound install (ADR-207), the mode following where the work runs and
  whose data it touches, and whose keys may serve it.
- **A bigger classifier:** a stronger model or a confidence score behind the hold.
