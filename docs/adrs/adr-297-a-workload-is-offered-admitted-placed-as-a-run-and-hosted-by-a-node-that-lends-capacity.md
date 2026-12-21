# ADR-297: A workload is offered, admitted, placed as a run, and hosted by a node that lends capacity

**Status:** Draft (2026-12-01). Awaits the owner's review.
**Related:** [ADR-276](adr-276-agents-federate-over-a2a-1-0-with-one-signing-rule-one-address-and-a-gate-on-everything-received.md) (the workload object, the inbound gate, agent providers); [ADR-250](adr-250-a-run-is-the-unit-of-isolation-a-chain-composes-runs-one-grant-and-the-node-writes-the-record.md) (run, executor, workspace, grant, the record); [ADR-294](adr-294-one-registry-and-one-lookup-for-everything-axiom-runs.md) (the registry, the execution target, the per-kind adapters, run identity); ADR-295 (draft: an approved recipe may be executed by the node as a chain); ADR-296 (proposed: a simulation output is versioned per run); [ADR-235](adr-235-model-lifecycle-and-twin-runtime-are-platform-capabilities.md) (the model lifecycle and the twin runtime); [ADR-040](adr-040-compute-decomposition.md) (compute offers and claims between peers); [ADR-231](adr-231-a-chain-of-hand-offs-has-executor-semantics.md) (chains); [ADR-185](adr-185-tools-declare-what-they-need-and-make-and-vetted-chains-are-published-as-recipes.md) (recipes); [ADR-164](adr-164-a-node-declares-its-functions.md) (node functions); [ADR-270](adr-270-a-site-declares-its-machines-their-zones-and-the-direction-data-may-flow.md) (machines and zones); [ADR-182](adr-182-axiom-never-goes-down-from-its-own-causes.md) and [ADR-197](adr-197-a-switch-is-one-runner-with-a-gate-a-lock-budget-a-soak-and-an-explicit-retire.md) (deploys and switches); [ADR-198](adr-198-pulse-is-the-only-clock.md) (schedules); [ADR-249](adr-249-a-system-alert-reaches-a-person-once-after-agents-tried.md) and [ADR-252](adr-252-one-notification-path-a-cause-makes-an-incident.md) (incidents); [ADR-236](adr-236-one-permission-model-deny-ask-notify-allow.md) (permissions); [ADR-175](adr-175-export-control-is-enforced-at-the-code-not-read-from-result-text.md) (controlled code); [ADR-078](adr-078-public-private-mirror.md) (the public mirror); [ADR-230](adr-230-keel-is-the-one-node-agent.md) (KEEL); [ADR-285](adr-285-rivet-decides-on-content-and-earns-autonomy-from-a-record.md) (RIVET and its host contract); [ADR-136](adr-136-uncertainty-is-a-platform-primitive.md) (measured values). Product design: `docs/prds/prd-workloads.md`.

## Context

Many designs in this repository describe the same machinery under different names: something takes a unit of work, decides whether a machine may run it, runs it in isolation and records it. Almost none of it is built.

| Design | What it calls the machinery | Built |
|---|---|---|
| ADR-276 rule 5 | A **workload**: delegated work with an owner, a steward, task states, an admission receipt and a signed receipt chain | The gate and the offer shape; no store, nothing behind an accepted offer |
| ADR-250 | A **run** with an `executor`, a **workspace** with limits, egress and a classification ceiling, a run grant | The run handle and manager; no production caller |
| ADR-294 | An **execution target** record (a host, a queue on a shared cluster, a twin host) and a **job submission** adapter | Designed only |
| The model improvement loop | An **Executor** (local, container, batch queue) and run states from requested to landed | Designed only; an earlier engine was closed unmerged |
| The controlled-execution design | A **job broker**, an executor and a scheduler interface (submit, poll, cancel, collect) | Designed only |
| ADR-040 | A compute **offer** and **claim** between peers, with a classification ceiling | Schemas shipped; the wiring and the sandbox are not |
| `axiom.compute` | `dispatch()` through a `CodeAdapter`, with a signed result | Built; synchronous and in one process |
| RIVET | A **host contract** (#2378), a **batch job runner** (#2406), **runner capacity on machines we own** (#2396) | Not built |
| A separate repository | A control service that starts one cloud machine per forge job | Built and in use; outside the platform |

Three pressures make this the moment to decide. A capable machine that already serves people could host continuous-integration jobs for its organization, and its one existing forge runner executes as a privileged personal account with no isolation. Agents on different nodes can now exchange messages and work offers through a swappable provider, and nothing behind an accepted offer runs it. And a model development recipe needs to hand its heavy steps to a batch scheduler on a remote cluster, for which no submit, poll or collect path exists anywhere in the platform.

Built one at a time, these give several brokers, several allow-lists, several records and several answers to "may this run here".

## Decision

**One path carries every unit of delegated work: a workload is offered, admitted, matched to an execution target, placed as a run, hosted in isolation under a cap, and recorded by the node. A node takes part by declaring a function that lends capacity. The source of the offer never changes the path.**

No new noun is added. *Workload* is ADR-276's object. *Run*, *workspace*, *grant* and *chain* are ADR-250's. *Execution target*, *recipe* and the *job submission adapter* are ADR-294's. This decision joins them and names what sits between them. Where an older document uses another word for the same thing (the model loop's Executor, the controlled-execution design's broker), that document is amended to point here.

### D0. Five forms, told apart by four questions; a workload exists when another party must accept it

The platform has many words for one party wanting something of another: event, message, ask, call, query, task, job, run, workload. Only five are different things, because only four questions change what the system must do: **is it addressed to someone, is a result owed, must another party agree to take it on, and does it outlive the exchange.** The first is what separates an event from a message; the other three give the same answer for both.

| Form | The test | Owed | Record |
|---|---|---|---|
| **Event** | "This happened." No addressee; whoever listens decides for itself | Nothing | The bus |
| **Message** | "Here is something for you", a question included. An answer is expected and not owed | Nothing | The conversation |
| **Call** | "Do this now, under my authority", answered inside the exchange | The result, now | The audit trail |
| **Run** | Work under the caller's own authority that outlives the exchange or needs isolation | A handle to poll | The run record |
| **Workload** | "Take responsibility for this and give me a result." **A party other than the requester must accept it** | A typed result, by a deadline, from a named steward | The workload's receipt chain |

The other words are not separate forms. A **query** is a call whose risk is `read`. An **ask** is a message. A **task** is how a workload is spelled on the wire between nodes (the A2A task), and is not a noun here (ADR-250). A **job** is a forge's or a scheduler's own word for something outside the platform; inside it is a workload when offered and a run when executed. A **follow-up** (ADR-196) is a commitment to a person that CLERK keeps the clock on, and executes nothing.

**Formally, a workload exists from the moment an offer is recorded at the receiver with an owner and an idempotency key** (state `submitted`), and it binds from admission, when a steward is named and a run is created. An admitted workload whose run has started is `working`; one that is admitted and waiting for capacity stays `submitted` with reason `queued` (D6a), with its run already created. Admission is the binding moment; `working` is not. Before it is recorded it is only a message that carries an offer. Nothing is a workload merely because it is large, slow or important.

Three promotions are allowed and each is explicit, never inferred from wording:

- **A message becomes a workload** only when the receiver answers "this is work" and names the kind to offer, using the chain envelope's `unmet` and `next`. An agent never treats a question it received as an instruction to do work.
- **A call becomes a run** when it cannot finish inside the exchange: the dispatcher returns a handle. Authority does not change, so no admission is needed.
- **A run becomes a workload** when it needs what the caller does not hold: another steward's responsibility, another node's capacity, or a ceiling the caller's own executor is under. Then it is offered, and D3 decides.

The reverse matters as much: something the caller may do under its own authority, on its own node, is never made a workload for the sake of the record. The audit trail and the run record already record it.

### D1. A workload becomes a run at admission; the two records point at each other

A workload is the offer and its accountable history. A run is its execution, and the run record is the one ADR-250 and ADR-294 D3 already define. Admission creates the run and writes each record's id on the other. Today's run handle has no field for the workload, so the first slice records only the workload's pointer to the run; the run's pointer back is added with the admission slice, as an optional field on the run record. A workload that is split has child workloads; a run that spawns has child runs in one chain. A refused workload never has a run.

Two different guards stop repeated work and both are kept. The workload's idempotency key stops the same offer being admitted twice. The run's identity (for a run of a code: one input model revision, one code revision, one execution target and its parameters, ADR-294 D3) lets a completed identical run be reused.

### D2. Every source makes the same offer

An offer is carried by `WorkOffer` (ADR-276), which today holds only the addressee, a title, a body, the tier (`read`, `write`, `act`), a scope and a context. The rest of what ADR-276 rule 5 gives a workload (kind, inputs, deadline, priority, idempotency key) and the needs in D4 are not on that type. They travel beside it in one offer envelope, which the workloads extension defines and which the admission slice adds to the wire form with the provider seam's agreement; `WorkOffer` itself is extended only by an amendment to ADR-276. Five intake adapters produce it and nothing else may start hosted work:

1. **A forge event**: a queued job in an allow-listed repository. The adapter is the control logic that exists today in the separate repository, moved in.
2. **A peer agent**, over the agent provider seam, on `workloads.offer.<tier>`. ADR-040's compute offer and claim between peers are carried as workload offers of a compute kind; they are not a second offer.
3. **A local agent or a chain step**, through the dispatch chokepoint. A recipe the node executes as a chain (ADR-295) offers each hosted step this way.
4. **A schedule** (PULSE).
5. **A person**.

### D3. Admission is one decision with three questions

Each must pass, each refusal names the reason and the fix, and the receipt (ADR-126) is the workload's `admission`.

1. **May this principal offer this kind, at this tier, here?** GUARD's `decide()`. The allow-list of repositories, peers and people is a set of permission rules, never a list the capacity node holds.
2. **Can the node afford it now?** KEEL answers from vitals, the declared cap, open maintenance windows and the precedence in D6.
3. **Does a target fit?** Matching, D4.

An `act` offer from another node is held for a person, as ADR-276 says. A forge job from an allow-listed repository is `write` and is admitted without a person.

### D4. Matching is a registry lookup; an execution target is not declared twice

Anything work can be placed on is an **execution target** in the registry (ADR-294 D1): a node's capacity, a queue on a shared cluster, a short-lived cloud machine class. The record already carries what matching needs, and this decision adds only the resource fields:

- its *placement* (local, site, hosted, peer) and whether it *requires controlled execution*;
- its *reach class* (node, enclosure, site, outside), which is verified and not declared (ADR-294 D6);
- its classification ceiling (ADR-250 P3, adopted here for nodes and queues as well as workspaces);
- added here: its resource classes (cpu, memory, disk, wall clock, gpu, and for a queue its allocation), its isolation forms, and the kinds it accepts.

Classification uses the platform's existing levels (`governance/classification.py`), all of them, in their existing order; this decision adds none.

A workload states its needs in the same terms. Matching is the registry's lookup (ADR-294 D4) under the strict policy: it returns one target or refuses, drops any target whose verified reach is wider than the workload allows, and writes a receipt. Among several targets that fit, it prefers the narrowest reach, then a local placement over site, hosted and peer in that order, then the target with the most free capacity under its cap. A tie that these do not break is refused and names the tied targets, so the choice is never arbitrary. A workload above a ceiling is refused before anything is built.

A code that the controlled-code registry marks as controlled is matched only to a target that requires controlled execution and whose run list names the accountable person. The first slice checks only the first half, because nothing yet resolves a run list (`authorized_persons_ref`); until something does, a controlled code is refused outright, with that reason. Control attaches to codes and to targets. Nothing else is "controlled" in this sense.

### D5. Isolation backends are adapters with four calls, and the scheduler backend is the registry's job-submission adapter

`submit(run) -> handle`, `poll(handle) -> state`, `cancel(handle)`, `collect(handle) -> outputs`. These are the names the controlled-execution design uses, and this is the interface RIVET's batch runner and the model loop's Executor ask for. One interface, built in this order:

- **container**: one wiped container per run on the node, in one resource group for all hosted work;
- **cloud machine**: one short-lived machine per run (the existing implementation, moved behind the interface);
- **virtual machine**: one microVM per run, required before a controlled code or a model-written command is hosted;
- **scheduler**: ADR-294 D5's job-submission adapter. It submits to a batch scheduler and collects.

The interface is not called stable until two scheduler providers pass one conformance suite, as the controlled-execution design requires. A backend never holds a credential.

**Running a code** goes through the existing `axiom.compute` `CodeAdapter` and produces the existing signed dispatch receipt, whichever backend hosts it. `dispatch()` stays as the in-process form; a hosted run is the same adapter behind `submit`.

**A remote cluster installs nothing and is not a node.** A node that can reach the cluster's scheduler declares the queue as an execution target and submits on its behalf. Four things follow from the cluster being remote and slow:

- **A queue is not a failure.** `submit` returns the scheduler's job id. Queue wait and run time are recorded apart. `poll` re-attaches after any restart from the recorded id, so a job that outlives the process that submitted it is neither lost nor submitted twice.
- **An array is one run.** A sweep or an ensemble is one run with members; status and cancellation cover all of them.
- **Outputs land as ADR-296 says.** `collect` takes only the outputs the code's adapter declares, never the run directory. They enter bronze by pointer and hash, linked to the run. Large arrays stay where they are and are indexed in place; only parsed, small series travel. A job holds no node credential and reads no node database. Training reads a `training_set@version` from gold, by slice.
- **Leftovers are cancelled.** A superseded or failed run cancels what it submitted, and says what it left.

Whose identity the scheduler sees is not decided here. The controlled-execution design requires a controlled submission to be attributable to one authorized person and leaves the mechanism to its own ADR; this decision only requires that the backend can carry either answer.

### D6. A node lends capacity by declaring a function, and hosted work always yields

The closed function list of ADR-164 gains two entries, each generic and off unless declared:

- **`capacity`**: the node accepts hosted work. Declaring it registers the node's execution target with its cap, isolation forms, ceiling and accepted kinds.
- **`intake`**: the node runs intake adapters and admission for a pool (an organization's repositories, a federation's peers).

One node may hold both, or either beside its other functions. Serving a model (the twin runtime of ADR-235, the chart's `twin` role) is a role a node runs, not a workload, and keeps its `realtime` priority. Hosted work runs at the existing `background` priority, in one resource group with a hard cap, stops being admitted when a maintenance window opens or vitals cross their limits, and is never a reason a deploy waits. Interactive runs sit between the two. A node with `capacity` and no serving functions is a dedicated capacity node. A node that acquires or controls equipment may not declare `capacity`.

Work reaches a capacity node by the node asking for it over an outbound connection. Nothing listens there for work, so a private or facility-side node can lend capacity.

### D6a. Time and concurrency: one rule per form, and parallel work is declared

**Waiting.** A call is synchronous and has a deadline; past it the caller gets a refusal, never a hang. A run and a workload are asynchronous: the caller gets a handle at once and never holds a connection open for the work. Waiting on a workload is a convenience over polling with a deadline, and a provider that can stream state does so (ADR-276 rule 13); otherwise the caller polls. Completion is also published as an event, so a chain's fan-in wakes on it and still decides on the evidence (ADR-250 D2).

**Delivery.** An offer may be delivered more than once and is admitted once: the idempotency key makes delivery at-least-once and effect once. There is no ordering between workloads; work that must be ordered is a chain.

**Parallel work has three declared forms and no fourth.**

- **Fan-out in a chain.** Children are separate workloads or runs, matched independently, so they may land on different targets. Depth and fan-out are permission rules, and one chain budget covers depth, fan-out and retries (ADR-250 D2). A fan-out declares how it joins: all, any, or a count, with what happens to the rest. A cancelled, failed or orphaned parent cancels its children at their next step (ADR-276 rule 5).
- **An array.** Many members of one run on one target, with one status and one cancel (D5).
- **Concurrency on a target.** A capacity node runs as many workloads as fit its cap; a queue runs what its scheduler allows.

**The cap** bounds the sum of cpu, memory, disk and gpu across all hosted work on a node. Wall clock is a limit on one workload, not on the node.

**When capacity is full.** An admitted workload that cannot start is `submitted` with reason `queued`, never silently delayed. The order is priority, then deadline, then arrival, with a per-offerer limit so one repository or peer cannot take a whole pool. A workload whose deadline cannot be met is refused at admission with the reason, so the offerer can fall back at once. This is the back-pressure: the offerer always learns "admitted and running", "admitted and queued until about when", or "refused, and why".

### D7. The node writes the record; each agent owns one part

The dispatching node writes every step (ADR-250 D5). Durations and resource use are measured values and go through `axiom.uncertainty`. No agent is added:

- **RIVET** owns the forge intake adapter, the routing of build and test work, and their numbers in its decision ledger.
- **KEEL** owns the `capacity` function on a node: the cap, the resource group, reclamation, drift, and the second admission question.
- **KEEP** owns every credential a run touches: single-use registrations, per-run forge tokens, run grants and their expiry.
- **GUARD** owns who may offer what to whom, and the receipts.
- **WARDEN** owns whether a peer node's offers are heard at all.
- **PLINTH** owns how outputs enter the data platform and what gold a run may read.
- **HERALD** tells a person once; **PULSE** is the only clock; **CLERK** keeps follow-ups; **PRESS** owns what is published.

### D8. Agents hand each other work only as workloads

One agent asks another to do something by offering a workload of a declared kind and receiving a typed result. A free-text question (`agents.ask`) stays for questions. The kinds an extension stewards are declared with `accepts_workloads` (ADR-276 rule 8), each with an input schema and an output schema. The typed envelopes designed for RIVET and the node steward (issue #2297) become kinds or events on this path. On one node the offer goes through the dispatch chokepoint; across nodes it goes through the provider seam and is admitted there by D3 and D4.

RIVET's own exchanges are the first conformance scenarios, because they exist, are frequent, are measured, and between them use every form in D0. A landing is an **event** that KEEL hears and acts on by its own authority (reclaim). Asking GUARD whether a repository may use a node, and asking KEEP for a per-run credential, are **calls**. Hosting a build on a capacity node, publishing through PRESS and handing a build to RIVET on another node are **workloads**. A test that uses a workload where a call or an event would do fails the conformance suite.

### D9. A model development recipe places its heavy steps through this path, and stops at a candidate

A model development pipeline is an approved recipe the node executes as a chain (ADR-294 D1, ADR-295). Its registry actions (run an input model, assemble a dataset, train, validate, register a candidate) are the workload kinds `compute.run`, `data.assemble`, `compute.train` and `compute.validate`; registering is a registry action, not hosted work. Each hosted step is matched to a target by D4: a local capacity node when one fits, a cluster queue when it does not. The recipe does not change with where it lands.

What this path does not decide stays where it is decided: a chain registers a candidate and never promotes (ADR-295 D6); promotion is a person's act (ADR-294 D9); lifecycle states are ADR-235's; a compute budget a person granted is the baton's to carry, and whether compute hours on an allocation become a budget unit beside cost is an open decision for the owner.

### D10. Publishing private work to a public place is a workload kind with its own egress rule

Mirroring a private repository to its public twin (ADR-078) becomes the kind `publish.mirror`, stewarded by PRESS. It is the only kind whose egress may carry repository content out, and it runs the existing gates first (the forbidden-term scan, the secret scan, the public-surface test, the exclude list). It pushes as the publishing identity of the organization's forge application, through KEEP, and never with a personal token. The mirror logic moves from one script per repository into the extension, so any private and public pair is a declaration. What a mirror moves afterwards (the tag that consumers of the shared landing action follow) is a declared output, so a failed mirror is a failed workload that an incident reports once.

### D11. Delivery follows the node's function, and the extension ships like any other

The extension is named `workloads`, built in, off unless a node declares `capacity` or `intake`. The standard node chart gains one role per function. A `capacity` role is not blue/green: it drains (stops admitting, lets work finish inside a budget, then switches) through the switch runner, and work in flight is never killed by a deploy. An `intake` role serves and is blue/green with a zero-gap test. Migrations only add. The extension rides the same wheel, tag and release notes as the platform.

A conformance check must pass before a node admits its first workload: a probe run tries to read the vault, the database and the serving directories, to reach an undeclared address and to exceed its cap, and the function refuses to enable unless every attempt fails. This is also the sandbox ADR-040 D6 left unbuilt.

## Options considered

- **A runner extension for continuous integration only.** Lost: the job broker, the batch runner, the model loop's Executor, agent delegation and cross-node work would each be built again beside it.
- **Keep the control service as a separate repository and add a backend there.** Lost: it stays outside the vault, the permission model, the registry and the record, and a cloud service cannot reach a private node.
- **Let a node declare its capacity in its own file, apart from the registry.** Lost: ADR-294 already makes a host and a cluster queue execution targets with placement, reach and validation. A second declaration would drift from it.
- **A new kind of site for build machines.** Lost: a site is an organization's deployment with people, brand and data. Lending capacity is a property of a node, and one pool serves many sites.
- **A new noun for the unit, or a "pipeline" noun for a model chain.** Lost: the workload, the run and the recipe exist, and ADR-294 says a pipeline is not a noun of its own.
- **A kind per control status** (a separate kind for a controlled code). Lost: control attaches to the code and the target, so one kind, `compute.run`, is matched differently.
- **Let the capacity node listen for work.** Lost: it rules out private and facility-side nodes and adds an inbound surface to a machine that runs other people's code.
- **Typed agent messages as their own contract.** Lost: two ways for one agent to ask another for work.
- **Make the capacity role blue/green.** Lost: a second slot doubles a cap that exists to protect serving, and work is not traffic.

## Consequences

- Easier: one answer to "may this run here"; one record of delegated work whatever its source; the registry is the single place a target is described; a recipe lands on a local node or a cluster without changing; agent cooperation is testable by fixture; the mirror is shared and free of personal tokens.
- Harder: the function list of ADR-164 changes; the workload store, matching, the cap and the credential path are new code; the existing control service must move without a gap; several documents must be amended to use one vocabulary.
- Committed to: hosted work yields to serving and real-time work everywhere; no credential in a workspace; a node that acquires or controls equipment never lends capacity; nothing is placed above a ceiling or beyond its reach; the node asks for work and nothing asks the node; a chain stops at a candidate.
- Honest limits: a container shares the node's kernel, so the first backend is for an organization's own private code. The cap protects processor and memory; shared disks and a shared container store still need the hygiene work KEEL owns. The registry this decision leans on (ADR-294) is itself designed and not built, so the first slices carry a small in-extension target table that becomes a registry kind when the registry lands.
- Words this decision avoids because they are taken: *host* (the twin runtime's host, and an ADR-250 executor value), *gateway* (the language-model gateway), *placement* as a step (it is a field on a target), *executor* for a backend (it is ADR-250's field), *pipeline*.
- Amends, each in its own change: ADR-164 (two functions); ADR-250 (the ceiling of P3 applies to nodes and queues; `node` and `remote` executors are reached through this path); ADR-276 (admission creates a run; kinds carry schemas); ADR-294 (resource fields on an execution target; the job-submission adapter's four calls); ADR-040 (offers and claims are workload offers; D6's sandbox is the conformance probe and the container backend); ADR-078 (the mirror is a workload kind and pushes as an application identity); `prd-model-loop.md` and `prd-controlled-execution.md` (Executor and broker point here).
- Follow-up: the build plan in `docs/prds/prd-workloads.md`, and its open decisions.
