# ADR-295: An approved recipe may be executed by the node as a chain

**Status:** Accepted (2026-11-30, deciders: platform owner)
**Related:** [ADR-185](adr-185-tools-declare-what-they-need-and-make-and-vetted-chains-are-published-as-recipes.md) (Accepted; recipes; this ADR supersedes only the sentence "there is no runner" in part 4, and only for approved recipe revisions), [ADR-231](adr-231-a-chain-of-hand-offs-has-executor-semantics.md) (Accepted; chains, deadline, priority), [ADR-250](adr-250-a-run-is-the-unit-of-isolation-a-chain-composes-runs-one-grant-and-the-node-writes-the-record.md) (Accepted 2026-11-30; runs, chains, the baton's budget and the node-written record), ADR-294 (Accepted, #2544; Corral, where recipes are a record type), [ADR-157](adr-157-the-serving-tier-bounds-what-any-one-call-can-cost.md) (budgets), [ADR-197](adr-197-a-switch-is-one-runner-with-a-gate-a-lock-budget-a-soak-and-an-explicit-retire.md) (switches)

## Context

ADR-185 made a recipe data: an intent, ordered steps naming skills, refs that feed one step's output into a later step's input, and an approval point on every destructive step. It chose to have no runner. An agent follows the recipe and calls each skill through the ordinary chokepoint, so every step keeps its own authorization, audit and refusal. It named a runner as a later option, "one more caller of the chokepoint".

That choice fits recipes a person or an agent works through in a conversation. It does not fit the work that ADR-294 puts in the registry: run an input model over a parameter design, assemble the outputs into a training set, train, validate and register a candidate. That work is long, repeats on every upstream change, and must run on a node with nobody at the keyboard, including a node with no network. An agent re-reading the recipe each time costs model calls for steps that need no judgment, and it records lineage only as well as it remembers to.

ADR-231 and ADR-250 already provide what a runner needs. A chain has a deadline, a priority, admission control, cancellation and a lease. A run has a budget and a placement. The node writes the record before and after each step. A completed run with the same inputs is reused. What is missing is the decision that the node may walk an approved recipe itself.

## Decision

**An approved recipe revision may be executed by the node as a chain. Each step is a run in that chain, dispatched through the ordinary chokepoint. Agent-followed recipes stay as ADR-185 defines them.** In Axiom, a pipeline is exactly this: a recipe that the node executes as a chain.

### D1. What makes a recipe executable

A recipe revision is executable when all of these hold, checked by `recipe.check` and recorded on the revision:

| Check | Passes when |
|---|---|
| Steps | Every step is a deterministic skill or a registry action (run an input model, assemble a dataset, train, validate, register a candidate). No step needs a model's judgment to decide what to do next |
| Refs | Every step's required inputs are met by an earlier step's typed `produces` refs or by the recipe's declared parameters (ADR-185) |
| Approvals | Every destructive step carries an approval point |
| Promotion | The recipe revision itself has been promoted by a person, like any registry record (ADR-294) |

A recipe that fails any check can still be followed by an agent. It cannot be executed by the node.

### D2. Triggers

A chain starts from one of four triggers, and the trigger is recorded on the chain:

| Trigger | Example |
|---|---|
| A person | Starts it from the command line, chat or a web page |
| A schedule | A recurring job (the scheduler) |
| A watcher event | A new input model or code revision marks its dependents stale (ADR-294) |
| A supervising agent | Under its policy, where "execute an approved recipe revision" is a listed action class (ADR-294 D10) |

Every trigger starts the same recipe revision the same way. No trigger widens what the chain may do.

### D3. Approval steps still stop

The node executing a recipe is not exempt from the plan-then-apply rule of ADR-185 part 3. A destructive step opens its plan on the approval queue and the chain waits for a person's approval of those exact parameters; a refused or expired approval ends the chain at that step, with what it produced so far kept. An approval point the recipe declares stops the chain the same way. A step that needs a qualified person's consent under the site's flags (ADR-294 D10) stops for that person.

### D4. Deadline, priority and budget

The chain carries ADR-231's deadline and priority. The defaults are by trigger: a person waiting is `high`, and schedules and watcher events are `background`. Admission control, cancellation and the lease apply unchanged. The budget is the baton's, passed down to each step and never widened (ADR-250 D2, ADR-157). A step whose expected cost exceeds what remains is not started, and the chain ends with the reason.

### D5. Reuse

A completed run with the same input model revision, code revision, target class and parameters is reused by default, and the reuse is recorded on the step. This is ADR-250 D2's reuse rule, with the identity ADR-294 gives a run. A recipe revision may turn reuse off, for example to measure run-to-run variation.

### D6. Automation stops at candidate

A chain may register what it builds as a `candidate`, with its evidence. It never promotes. Promotion of anything a chain built is a person's act, on the approval gate, as ADR-235 and ADR-294 require. A rebuild triggered by an upstream change therefore leaves the served revision untouched until a person promotes its replacement.

### D7. Air-gapped operation

On an air-gapped node, the node executes only recipe revisions imported in signed bundles (ADR-294 D8), verified and recorded at import. An imported recipe revision still needs its promotion before it is executable. Every step resolves within the reach the mode allows. A step that would resolve wider is refused at start.

### D8. The record

The node writes the record of every step before and after it runs (ADR-250 D5). That record is the run record ADR-294 names. The chain journal and the steps' typed refs write the lineage edges. A chain's lineage is never entered by hand.

### D9. Existing flows become recipes when next touched

The existing build, verify and promote flows (re-embedding the retrieval index, data kit promotion, the release flow, and the first consumer's reduced-order model rebuild) become executable recipes as each is next changed for its own reasons. There is no migration now, and nothing changes for a flow until its owner converts it.

## Options considered

| Option | Why not |
|---|---|
| Keep "no runner"; an agent follows every recipe | Pays for a model call on every step that needs no judgment, cannot run unattended on a node without a usable model, and records lineage only as well as the agent remembers |
| A general workflow engine beside the chain | ADR-185's objection stands: it would reimplement authorization, audit and refusal per step or bypass them. The chain already has deadline, priority, budget, cancellation and the record |
| Let the runner skip approvals, as ADR-185 exempts the runner from plans | An unattended chain is exactly where an approval must not be skipped. The exemption fit a runner that was the apply half of an approval a person had already given |
| Let a chain promote when validation passes | Contradicts ADR-235 (automation never reaches `staged`) and removes the person from the decision that matters |
| Convert the existing flows now | A migration with no behaviour change for its users and real risk; converting each flow when it is next touched costs less |

## Consequences

- ADR-185 part 4's "there is no runner" no longer holds for approved recipe revisions. The rest of ADR-185, including agent-followed recipes, is unchanged.
- This ADR rests on ADR-250's run, chain and record decisions, accepted the same day.
- `recipe.check` gains the executable checks of D1, and a recipe revision records whether it passed them.
- Unattended rebuilds become possible, so the approval queue and the supervising agents (ADR-294 D10) will see more stopped steps. Each stop is one item, not one per step.
- Lineage for anything a chain builds comes from the journal, so it is complete by construction for those builds.
- Flows not yet converted keep their own scripts and their own records until they are next touched.

## Open questions for the owner

1. **Partial results.** When a chain ends at a refused approval, are the steps it completed kept as reusable runs (the proposal), or discarded?
2. **Watcher fan-out.** When one upstream change marks many dependents stale, does each dependent start its own chain, or does one chain rebuild them all under one budget?
