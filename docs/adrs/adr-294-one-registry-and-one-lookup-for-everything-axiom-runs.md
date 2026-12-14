# ADR-294: One registry and one lookup for everything Axiom runs

**Status:** Accepted (2026-11-30, deciders: platform owner)
**Related:** [ADR-235](adr-235-model-lifecycle-and-twin-runtime-are-platform-capabilities.md) (Accepted; the lifecycle and the twin runtime are platform capabilities; this ADR builds on it and changes none of it), [ADR-234](adr-234-model-selection-is-the-second-axis-of-dispatch-guard-removes-models-seats-rank-them-external-routers-are-providers-behind-a-seat.md) (parts 1 to 4 and 8 accepted, the status change landing in a follow-up PR; its registry becomes the LLM kind here, its guard and seats become the ranked policy), [ADR-272](adr-272-the-prompt-cache-is-a-routing-input-one-layout-one-key-one-cache-profile-per-model.md) (Accepted; the cache profile lives on the LLM kind), [ADR-293](adr-293-local-only-mode-is-declared-a-failed-classifier-routes-local-and-the-classifier-holds.md) (Accepted; local-only mode), [ADR-175](adr-175-export-control-is-enforced-at-the-code-not-read-from-result-text.md) (controls attach to code and its execution), [ADR-126](adr-126-typed-decision-receipts.md) (receipts), [ADR-197](adr-197-a-switch-is-one-runner-with-a-gate-a-lock-budget-a-soak-and-an-explicit-retire.md) (switches), [ADR-185](adr-185-tools-declare-what-they-need-and-make-and-vetted-chains-are-published-as-recipes.md) (recipes), [ADR-231](adr-231-a-chain-of-hand-offs-has-executor-semantics.md) (chains), [ADR-250](adr-250-a-run-is-the-unit-of-isolation-a-chain-composes-runs-one-grant-and-the-node-writes-the-record.md) (Proposed; runs, chains and the node-written record), ADR-295 (draft; an approved recipe may be executed by the node as a chain)
**PRD:** [Model Corral and Twin Runtime](../prds/prd-model-corral-and-twin-runtime.md) (to be revised: a package stops being required for every record)

## Context

Axiom has two registries in the making, and they describe the same thing. ADR-234 specifies a table of language models for chat and agents. ADR-235 moved the model lifecycle into Axiom. The first consumer's registry, which is being extracted, was built to register and manage **input models**: the descriptions of a system (geometry, materials, conditions) that a simulation code runs. It now holds trained surrogates of physical systems beside them. The codes themselves, and the targets that run them, have no record at all. Each caller asks its own question its own way.

The owner's direction (2026-11-30): everything Axiom can run is reconciled into one extensible registry, called **Corral**, with one lookup. A controller at the edge, a chat on a local node and a chat on a website all do the same thing: look up, match, and route to one or more engines that execute. Execution is usually inference, but not always. A simulation job or a fit is also an execution.

Five facts shape the design:

1. **Artifacts are large, or not ours.** A trained surrogate's matrices can run to gigabytes. A hosted model has no artifact we hold. The registry can carry identity and integrity, not bytes. The PRD's rule that every record needs a package does not fit a hosted endpoint.
2. **A code is not a model, and there are two kinds of model.** A simulation code is a library: it runs an input model and produces simulated output. An input model describes a system for a code. A trained model is fitted or learned from data and produces predicted output. Conflating them breaks lineage and output classes, and a consumer has already ratified the distinction.
3. **Some lookups must never guess.** A trained model that predicts a physical system is valid only for the configuration it was trained on. Serving a neighbouring configuration's trained model is the worst failure, and a lookup for that caller must select, wait or refuse. A chat lookup is the opposite: rank what survives the guard and fall back freely within a group.
4. **Some nodes have no network.** An isolated or air-gapped node must look up, execute and refuse with nothing reachable.
5. **One person may supervise many systems.** A refusal is normal and frequent. A supervisor cannot answer each one, so agents must resolve routine refusals and pass up only real decisions.

## Decision

**Corral is one registry of five record types with namespaced kinds. Artifacts are held by pointer. One lookup contract serves every caller, with two policies: strict, which selects, transitions or refuses, and ranked, which ranks the guard's survivors. Every lookup writes a receipt. Execution goes through a per-kind adapter. A signed read-only copy lets the lookup work with no network.**

![Diagram titled "One registry, one lookup, two policies". Any caller, an edge controller, a local chat or a web chat, calls the same lookup, which writes a receipt. The lookup reads records from Corral, held on the node as a signed read-only copy, with the local-only filter applied; a signed bundle carried across the gap is verified and recorded before it updates the copy. The lookup applies one of two policies. Ranked takes a need, labels, a deadline and a budget, and returns survivors, a ranking and fallbacks. Strict takes a configuration snapshot, quantities and a rung, and returns select, transition or refuse. Both results go to per-kind adapters: the gateway, the worker protocol, or job submission, which runs an input model on a code. A refusal goes to the refusal rule (hold, hand off, tell), then to a supervising agent that runs on local models only and acts by exception, then as one summary to a person at the local console, with an export queued for when a link exists.](../assets/diagrams/corral-one-lookup.png)

*Figure: one lookup, two policies, and the refusal path, all of which work with no network. Generated by `scripts/diagrams/corral_lookup_diagrams.py`.*

### D1. Five record types

| Record | What it is | Examples | Output class |
|---|---|---|---|
| **trained model** | Fitted or learned from data | A reduced-order model of a physical system, a surrogate, an estimator, a language model | predicted (estimated for an estimator that fuses measurement and model) |
| **input model** | A description of a system written for a code: geometry, materials, conditions and their supporting inputs | An input deck with its geometry, material and mesh files | simulated, when a code runs it |
| **code** | A library or engine that executes something. Never called a model | A simulation code, a solver, an inference engine | none of its own |
| **execution target** | Where something runs | A host, a hosted endpoint, a queue on a shared cluster, a twin host | none |
| **recipe** | A declared, versioned plan (ADR-185) whose steps call skills or registry actions | Run an input model over a parameter design, assemble a training set, train, validate, register a candidate | none of its own; its steps' outputs keep their classes |

A recipe's revisions are immutable and promoted by a person like any record. **"Pipeline" is not a noun of its own: a pipeline is a recipe that the node executes as a chain** (ADR-231, ADR-250, ADR-295 draft).

An execution target declares its **placement** (local, site, hosted, peer) and whether it **requires controlled execution**. Its eligibility for local-only and air-gapped mode is not declared; it is **verified** from where each of its dependencies actually resolves (artifacts, endpoints, licence servers, name lookups), in one of four **reach classes**:

| Reach class | Resolves to |
|---|---|
| `node` | The node itself |
| `enclosure` | A machine inside the same physical enclosure as the node, reached over a link that belongs to the enclosure and is not shared with the site network. An isolated segment routed through the site network counts as `site` |
| `site` | The site network |
| `outside` | Anything beyond the site |

The widest class any dependency resolves to is the target's reach. It also carries validation records per placement: a trained model validated on one target is not assumed valid on another, and a placement is refused if validation on that hardware missed the declared latency.

**Kinds** extend each record type through namespaced, schema-checked extensions (ADR-235 D5). A kind adds fields; it never removes a core field and never changes the lookup. A domain layer owns its kinds' schemas and its credibility profile.

### D2. Artifacts by pointer

A revision lists its artifacts; it never stores them.

| Field | Meaning |
|---|---|
| `role` | What the artifact is for: weights, environment, validation report, checkpoint, endpoint |
| `uri` | Where it lives: object storage, a file path, a registry address, an endpoint URL |
| `sha256`, `bytes` | Its identity and size, checked before use |
| `signature` | Who vouches for it, checked before anything loads |

A hosted endpoint is a pointer with role `endpoint` and no hash. A package, where a kind needs one, is a set of pointers. The registry holds identity and integrity, never content.

### D3. Revisions and lineage

A revision is immutable. Lineage is a graph. A trained model names the data it was trained on (sources and window), the input models and runs that produced that data, and its parent revisions. An input model names the input models it was derived from, the geometry or specification sources it was written from, and the benchmark data it is validated against.

**Input models are first-class.** They get everything trained models get: immutable revisions, the lifecycle with promotion by a person, lineage, and a credibility profile (benchmark and verification and validation evidence, owned by the domain). An input model declares a **compatible code-version range**, not one fixed code revision. A **run** is one input model revision, one code revision inside that range, one execution target and its run parameters; its receipt records all four.

**Run records.** The run record is the ADR-250 run record the node writes; it is not a second concept. Every execution of an input model, alone or as a recipe step, writes one: its status, its receipt, and pointers to its outputs. A run record is immutable.

**Run reuse.** A completed run with an identical input model revision, code revision, target class and parameters is reused by default (ADR-250 D2). A recipe revision may turn reuse off.

**Simulation outputs are data, not registry content.** They live in the data platform as versioned datasets with output class `simulated`. The run record points at its datasets, and each dataset points back at its run, so provenance goes both ways. Outputs are never stored in the registry; a large output, such as a field on a mesh, is a pointer like any artifact (D2).

**Lineage is derived from execution.** The chain journal and the steps' typed produced and required refs (ADR-185) write the lineage edges. Nothing is hand-entered.

**Rebuild on change.** A new input model or code revision marks its dependents stale. The recipe that built them may rebuild them, up to `candidate`; a person promotes.

**Training lineage.** A trained model's lineage names the datasets it was trained on and, through them, the runs and input model revisions that produced them. "Which trained models depend on this input model revision?" is a graph query, as is any "what depends on this change?" (PRD C5). Fields that can be derived from an artifact or from lineage are derived, not typed (PRD C6).

### D4. One lookup contract, two policies

The contract is the same for every caller. The caller does not change it; the policy is chosen by the record kind and the request.

**Strict policy.** For callers that must never guess.

| | |
|---|---|
| Input | A published configuration snapshot (never raw observations), the quantities wanted, and the rung |
| Output | `select` one revision, `transition` (publish nothing; warm the likely next revision), or `refuse` with a reason: stale configuration, no qualified revision for the key, or configuration uncertain |
| Order | Fixed: first **freshness** (any key or range variable absent or past its age limit refuses as stale), then the **changing-state** check (a changing configuration is a transition), then the **score**. A later step never runs when an earlier one decided |
| Match | The discrete part of the configuration (the key) matches exactly. A revision is selected only when the probability *p_r* that the system is inside its **validity envelope** meets the rung's threshold; a lower hold threshold and a dwell time stop flapping |
| Rung | At the model rung there is no automatic selection: a person chooses, and the lookup warns when the chosen revision's *p_r* is low. The shadow and twin rungs select automatically under their thresholds |
| Envelope | Derived from lineage (the key, the ranges the training actually spanned, the qualified quantities with their uncertainty, what it is not qualified for, the service tier). A declared-only envelope, not derived from lineage, is marked as such and is **inadmissible on a control path**. A site may also require corroboration of key variables before selection |
| Service class | A service tier plus a deadline in milliseconds. A revision that declares no deadline takes its tier's latency as the deadline. A step that misses its deadline is discarded and the feed goes stale. A control-path session is refused unless the revision is in the strictest tier |
| Fallback | Last-known-good for the **same key** only, and only within the revision's freshness limit. Never a neighbouring configuration |
| Published rows | Every row a selected revision publishes carries the key, the `model_ref` and *p_r* |

The thresholds per rung, the tier names and latencies, the key projection and the corroboration rules come from the domain's credibility profile, not from Axiom.

**Ranked policy.** For callers that want the best survivor. This is ADR-234 parts 1 to 4 and 8, unchanged in substance.

| | |
|---|---|
| Input | A need (class and capabilities), the labels or local-only mode, a deadline, a budget |
| Output | The survivors, each removed record with its reason code, a ranking, and fallbacks |
| Match | The guard removes; seats rank; a fallback that leaves its homogeneous group goes back through the guard |
| Cache | The LLM kind carries ADR-272's cache profile as a ranking input |

**Both policies:** every lookup writes an ADR-126 receipt with its inputs, candidates, removals or envelope scores, and the decision. A refusal is a decision and is recorded like one.

### D5. Execution through per-kind adapters

The lookup returns a revision and a target. An adapter executes it: the LLM gateway for a language model, the twin runtime's worker protocol for a served trained model, job submission to run an input model on a code, on a queue or host. The host never imports a model library (ADR-235 D3). A new kind brings its adapter as a registered provider outside Axiom.

### D6. Local-only mode and controlled execution

- **Local-only mode** (ADR-293): the lookup drops every target whose verified reach (D1) is wider than the mode allows, under both policies, before ranking or scoring. A local survivor alone is a normal result.
- **Reach is checked, not trusted.** A run whose dependencies resolve wider than its mode allows is refused at start. A periodic reach check runs on every target in use, and its result is recorded in the receipt log; a target that fails it is dropped from the lookup until it passes.
- **Controlled execution** (ADR-175): a code or target that requires it accepts no direct run request. The request routes to an authorized person, who runs it on the requester's behalf, and the receipt names both.

### D7. A signed read-only copy

A node that may be isolated keeps a local copy of the records it needs, signed by the registry and read-only on the node. The lookup reads the copy. It works with the network down, and a copy whose signature fails is not read.

### D8. Air-gapped supervised automation

Air-gapped supervised automation is supported, and air-gapped implies local-only mode. It is supervised automation, not autonomy: in Axiom, "autonomous" is reserved for safety that rests on inherent features with no active control.

1. The lookup, the signed copy and execution all work with no network at all. Only the `node` and `enclosure` reach classes (D1) are allowed; anything that resolves wider is refused at start (D6).
2. Registry updates and new revisions arrive only as **signed bundles** carried across the gap. Each bundle is verified before import, and the import is recorded. **Nothing in a bundle activates on import:** an imported revision is a record on the copy, and it still needs its D9 approval before it serves.
3. The supervising agents that resolve refusals (D10) run on local models and local targets only. Nothing in the refusal or escalation path depends on a hosted model or a remote service.
4. Escalation to a person works locally, at the node's own operator console, and is queued for export when a link exists.
5. The authority allowed under air-gap is the same bounded authority as connected operation, never more.

### D9. Lifecycle, promotion and the control path

The lifecycle, states and promotion are as ADR-235 and its PRD define them. Automation never reaches `staged`.

On a **control path**, a revision enters only at the twin rung, after its calibration study, with a person's recorded approval (a signed attestation on the approval gate).

**Refusal rule for control-path consumers.** The triggers are a refusal, a transition, a missed deadline, a stale feed and an uncertain configuration. All are handled the same way:

1. **Hold.** The model's output is not used, and nothing held or repeated is published as a prediction. The controller commands no action that moves the system away from its safe state. Actions toward the safe state, and the operator's own commands, stay available.
2. **Hand off** to a qualified model-free controller, with bumpless transfer, if one exists; otherwise to the operator. Never to a neighbouring configuration's trained model. The consumer owns the model-free behaviour; Axiom requires the hand-off target to exist.
3. **Tell** the operator the recorded reason and who now has control.
4. **Re-enter deliberately:** the same key, with *p_r* above the hold threshold for the dwell time, plus an acknowledgement. Automatic re-entry is allowed only at the shadow rung. The acknowledgement may come from a supervising agent where the D10 policy allows it.
5. **Log** every refusal, hand-off and re-entry; each entry carries the lookup's inputs.

Any independent protection system is out of scope and untouched by this rule. The consumer's own review of this behaviour is required before it runs on a real system.

### D10. Fleet supervision: agents resolve by exception

One person may supervise many systems and cannot respond to each event. Supervising agents resolve refusals by exception, within bounded authority, and escalate one summarized decision. The **mechanism** is decided here; the **content** of the authority is expected to change.

- Agent authority is a **versioned policy document**: data, not code, scoped per site, node and loop.
- It changes only through a recorded, approved revision, using the same promotion and approval records as trained-model and input-model revisions.
- Every agent action cites the policy version it acted under.
- Any reviewer may narrow a policy at once. Widening one needs the owner's approval **and** any external change process the site declares, for example a regulatory or licence process.
- **Pre-analysed action classes only.** An agent may run only the action classes the policy lists, each analysed in advance. Any other change goes through the site's change analysis first.
- **Qualified-person consent flag.** A site may mark action classes as requiring a qualified person's consent. No agent policy version can grant a flagged class. Any acknowledgement that changes what controls a physical process may be flagged by the site.
- With no policy loaded, an agent may only report.
- The most specific scope applies, and a narrower scope may only narrow a wider one, never widen it.
- Air-gapped operation never runs a wider policy than connected operation: a node loads the narrower of its connected and air-gapped policies.
- The policy itself defines what counts as a transient refusal.

**Initial policy, version 1** (approved by the owner 2026-11-30; expected to change as evidence accrues):

| An agent may | An agent may not; each escalates as one summarized decision |
|---|---|
| Diagnose a refusal and report its cause | Promote a revision |
| Run the pre-analysed action classes this version lists for feeds and hosts; any other change goes through the site's change analysis | Change the key or the revision being served |
| Execute an approved recipe revision (a pre-analysed action class; its destructive and approval steps still stop for a person) | Command a withdrawal |
| Acknowledge re-entry of an already-approved revision for the same key after a transient refusal, unless the site flags it for a qualified person's consent | Change a threshold |

### D11. Thin core first

This ADR covers the core: the five record types, kinds, pointers, lifecycle states, both lookup policies, receipts, the signed copy and bundle import. The first two kinds are the **LLM endpoint** and the **reduced-order model**. Input models are part of the core record shape from the start, so the first consumer's existing entries have a home on day one.

Not in this ADR: the runtime and the worker protocol (ADR-235), packages, the control boundary (PRD K1 to K4), and the input-model and code kinds beyond their record shape.

Migration is by extraction (ADR-235): the first consumer's existing registry records keep working, read through the new record types without rewriting.

## Options considered

| Option | Why not |
|---|---|
| Two registries: an LLM table (ADR-234) and a separate registry for input and trained models | Two lifecycles, two lookups, two receipt shapes; every caller learns both, and a node that runs both kinds carries both |
| One registry, one lookup policy | Ranking with fallback is unsafe for a control path; select-or-refuse is useless for chat. One contract with two policies keeps one surface without one behaviour |
| Store artifacts in the registry | Gigabyte artifacts and hosted endpoints do not fit; the registry would become a storage system |
| Call codes models, as the owner first phrased it | Breaks the code/model distinction a consumer ratified, and mixes simulated with predicted output. Input models and trained models keep both kinds of model without making a code one. "Corral holds everything Axiom runs" keeps the owner's scope with the ratified words |
| Lookup always calls the central registry | Fails on an isolated or air-gapped node, which is where the strict policy matters most |
| Fix the agents' authority in this ADR | The owner expects agent authority to be reviewed and edited continually; a rule in an immutable ADR would need a superseding ADR for each change |

## Consequences

- ADR-234's registry becomes Corral's LLM kind; its guard and seats become the ranked policy. ADR-234 is revised in place, separately; this ADR does not edit it.
- ADR-272's cache profile is a field group of the LLM kind.
- Build, verify and promote flows become recipes the node executes as chains (ADR-295, draft). Lineage then comes from the chain journal rather than from hand entry, and a changed input model or code revision triggers a rebuild that stops at `candidate`.
- The Corral PRD is revised: a package is required only by kinds that need one, and pointer-only records are first-class. The control-path approval and refusal rule move into it.
- The first consumer's registry migrates by extraction. Its records, coordinates and lineage keep working, its existing deck entries become input models; its envelope and selector rules become the strict policy and its credibility profile.
- Every lookup, from any caller, now writes a receipt, including chat lookups that today record only the model chosen. A run's receipt names its input model, code and target revisions, and its run record points at its output datasets.
- Simulation outputs become the data platform's to store and version as `simulated` datasets, with a back-pointer to their run; the registry holds only the pointers. Their classes and schemas need the separate design in open question 5 before training pipelines rely on them.
- Input models gain a promotion and credibility path, so a run can be traced to a promoted input model, a code version it declares compatible, and its benchmark evidence.
- Nodes that may be isolated or air-gapped need a signed-copy build and a bundle import path, verified and recorded, before the strict policy can serve there. Import activates nothing, so each imported revision still needs its approval on the node.
- Eligibility becomes measured: Axiom needs a reach resolver that classifies every dependency of a target as node, enclosure, site or outside, a refusal at start, and a recorded periodic reach check. A declared "local" flag no longer admits a target.
- A control path admits only lineage-derived envelopes and strictest-tier revisions, so a legacy trained model with a hand-declared envelope can serve at the shadow rung but never on a control path.
- Air-gapped operation needs a local model able to run the supervising agent on each such node, and a local console for escalation. A node without one cannot run supervised automation; it holds and waits for a person.
- Agent authority becomes a governed artifact with its own revisions and approvals, reviewable like a trained model.
- The build order changes: the Corral core comes before ADR-234's build (see the routing build plan, section 5a).

## Open questions for the owner

1. **Copy freshness and age.** How fresh must a signed copy be, and how old may it get before the strict policy refuses on it? Does the limit differ for air-gapped nodes, where bundles arrive rarely?
2. **Shadow-rung switch approval.** Policy with a person notified (the PRD's recommendation), or a person?
3. **Kinds after the first two.** Is the input-model kind (with the code kind it runs on) third, or the estimator kind?
4. **Names and consumer vocabulary (proposed resolution, for the owner to confirm).** The proposed record-type names are **trained model** and **input model**; prose never uses a bare "model" for a record type. A consumer whose vocabulary is narrower, for example one whose "model" excludes language models, states a mapping, not a rename. The first consumer's existing deck entries map to input models.
5. **Simulation output classes.** Simulation output classes (scalars, time series, fields on a mesh, state-point tables, derived quantities, sensitivities and uncertainties) and their schemas are defined in a separate design shared with the data platform.
