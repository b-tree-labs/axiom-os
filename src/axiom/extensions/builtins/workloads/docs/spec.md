# Workloads: the contract (slice A0)

**Decision record:** ADR-297, "A workload is offered, admitted, placed as a run, and hosted by a
node that lends capacity". **Product design:** `docs/prds/prd-workloads.md`, whose build plan
names this slice A0.

This extension will carry every unit of delegated work along one path: offered, admitted,
matched to an execution target, placed as a run, hosted in isolation and recorded. Slice A0 is
the contract that path is built on. It is types, tables and pure functions. It runs nothing.

## What A0 contains

| Module | What it holds | Decision |
|---|---|---|
| `forms.py` | The five forms (`event`, `message`, `call`, `run`, `workload`); `classify()`, which picks the form from the three questions; the three allowed promotions and `promote()`, which refuses any other; `heavier_than_needed()` for the conformance suite | D0 |
| `record.py` | The `Workload` record (frozen); `new_workload()`, which generates the id; the state table `TRANSITIONS`; `admit()`, which writes the run's id on the workload; `reject()`, `advance()`, `with_reason()`; `offer_key()` and `same_offer()` | D1, ADR-276 rule 5 |
| `fit.py` | `Needs` and `ExecutionTarget` in the same terms; `fits()`, which checks every limit and returns each refusal with a code and a fix; `match()`, the strict lookup | D4 |
| `backend.py`, `adapters/fake.py` | The `Backend` protocol with four calls; `BackendHandle`, `BackendState`; `FakeBackend`, a scripted test double | D5 |
| `kinds.py` | `WorkloadKind`, `KindRegistry`, and the declared kinds as data | D8 |
| `functions.py` | The names `capacity` and `intake` and the rule that a node which acquires or controls equipment may not lend capacity, both read from the platform's `node_functions` | D6 |
| `fallback.py` | `FallbackPlan` per pool with per-repository overrides, and `resolve_fallback()` | PRD section 14, decision 2 |

### The five forms

`classify(result_owed, must_accept, outlives_exchange, addressed=True)`:

| Result owed | Another party must accept | Outlives the exchange | Addressed | Form |
|---|---|---|---|---|
| no | no | no | no | event |
| no | no | no | yes | message |
| yes | no | no | yes | call |
| either | no | yes | yes | run |
| yes | yes | either | yes | workload |

An event and a message answer the three questions the same way and differ only in whether there
is an addressee, which is why `addressed` is an argument. Answers that describe no form (work
another party must accept that owes no result; an unaddressed exchange that owes something) raise
`FormError`. The promotions are message to workload, call to run, and run to workload.

### The workload record

The offer is the agent vocabulary's `WorkOffer`, the state is its `TaskState`, and the owner and
steward are its `PrincipalRef`. None is redefined. The record adds `id`, `kind`, `origin`,
`parent`, `root`, `idempotency_key`, `reason`, `admission`, `deadline`, `priority`, `inputs`,
`outputs` and `run_id`.

- **Ids are generated.** `new_workload()` takes no id.
- **States** are the eight A2A task states. `held` and `queued` are reasons on `submitted`.
- **Admission binds.** `admit()` names the steward, the admission receipt and the run's id, and
  moves the workload to `working`, or leaves it `submitted` with reason `queued`.
- **A refused workload never has a run.** `reject()` refuses a workload that was admitted.
- **`(origin, idempotency_key)` identifies an offer.**

| From | May become |
|---|---|
| `submitted` | `working` (through `admit()`, or from `queued`), `rejected` (only with no run), `canceled`, `failed` (only with a run) |
| `working` | `input-required`, `auth-required`, `completed`, `failed`, `canceled` |
| `input-required`, `auth-required` | `working`, `failed`, `canceled` |
| `completed`, `failed`, `canceled`, `rejected` | nothing |

`RUN_STATE_TO_TASK_STATE` maps each run state to the workload state it reads as; the run record
spells `cancelled` and `input_needed` where A2A spells `canceled` and `input-required`.

### Needs and targets

| Property | `Needs` | `ExecutionTarget` |
|---|---|---|
| `classification` | the workload's label | the ceiling |
| control | `controlled_code` | `requires_controlled_execution` |
| `reach` | how far its content may travel | its verified reach class |
| `resources` | what it asks for | the most one workload may ask |
| `isolation` | the form it needs | the forms it has |
| `egress` | addresses, each with a purpose | the addresses it allows, each for one purpose |
| `data_readable` | what it reads; nothing by default | what it lets a workload read; nothing by default |
| kind | `kind` | `kinds` |

A target also has an `id`, a `placement` (`local`, `site`, `hosted`, `peer`) and a `cap`: the
most all hosted work together may take. Resource fields carry their unit in the name
(`cpu_cores`, `memory_mb`, `disk_mb`, `wall_clock_seconds`, `gpu_count`, `compute_hours`). Zero
means none. The cap does not read `wall_clock_seconds`, which limits one workload.

`fits()` refusal codes: `kind_not_accepted`, `above_classification_ceiling`,
`controlled_code_needs_controlled_execution`, `reach_wider_than_allowed`,
`isolation_not_available`, `above_ceiling.<field>`, `above_cap.<field>`, `egress_not_allowed`,
`data_not_readable`. Isolation, egress and readable data are matched exactly: a stronger
isolation form is not substituted, and an address allowed for one purpose is not allowed for
another.

`match()` is the strict policy. Targets that do not fit are dropped with their reasons. Of those
that fit, the best has the narrowest reach, and is `local` when reach ties. It returns that one
target, or refuses with `no_target`, `no_target_fits` or `no_single_best_target`. It never picks
between two equally good targets.

### The backend interface

`submit(run) -> handle`, `poll(handle) -> state`, `cancel(handle)`, `collect(handle) -> outputs`.
States: `queued`, `running`, `finished`, `failed`, `cancelled`, `lost`. `lost` means the backend
cannot see the job now; polling again from the recorded handle finds it. `FakeBackend` records
its calls and follows a script of states.

### Kinds

`build.job` is declared with its input and output schemas and is the only first-release kind.
`build.batch`, `publish.mirror`, `agent.work`, `fix.attempt`, `compute.run`, `data.assemble`,
`compute.train` and `compute.validate` are declared as rows with open object schemas; the slice
that builds each one sets its schemas. Schemas are JSON Schema objects, as a skill's
`input_schema` is.

## What A0 does not contain

- **No behaviour.** No skill, command, tool, service, schedule, database table or migration.
  Nothing starts a process, opens a connection or reads a node's state.
- **No store.** Nothing keeps workloads, so nothing yet enforces that an offer is admitted once.
  `same_offer()` is the rule; the store that applies it, and the comparison of a repeated
  offer's body, come with admission (A1).
- **No admission.** The three questions (may this principal offer it, can the node afford it,
  does a target fit) are not asked. `fits()` and `match()` answer only the third, from declared
  limits. Whether a target has room now is measured, and is the node steward's answer.
- **No pointer from the run back to the workload.** `admit()` writes the run's id on the
  workload. The run record has no field for the workload's id; that is added with admission.
- **No real backend.** No container, machine, virtual machine or scheduler provider.
- **No target table and no registry.** `ExecutionTarget` is the record's shape; the table of
  targets a node holds comes with matching (A1).
- **Nothing installed for the two functions.** `capacity` and `intake` are in the platform's
  closed function list as of 2026-12-01 (ADR-164, amended by ADR-297 D6), and `functions.py`
  reads the names and the equipment rule from `axiom.infra.node_functions`. Both are off unless
  a node declares them, and no service, chart role or command is installed for either yet, so
  `features enable` refuses them until something provides them.
- **No receipts, no run list, no signed chain, no transfer of stewardship.**
- **Nothing exposed to peers.** The manifest has no federation block and accepts no workload
  kind from another node. Its one `provides` block, which AEOS section 6.2 requires of every
  extension, is the test double of the backend interface.

## Slice A2: the container backend, the cap and the conformance probe

A2 is the first slice that runs something. It adds one provider of the backend interface
(`adapters/container.py`), the cap as one resource group (`cap.py`) and the conformance probe
(`probe.py`). Nothing calls it yet: admission (A1) decides, and a later slice wires the two
together. It drives the local container engine's `docker` command line through one injectable
runner, holds no credential, opens no connection of its own and listens for nothing.

### What a run gets

`ContainerBackend.start(run_id, spec)` (and `submit(run)`, which looks the spec up) starts one
container from a declared image that is already on the node; an image is never pulled. Every
container is created with:

| Guarantee | How |
|---|---|
| No privilege, no capability, none gained later | no privileged mode, every capability dropped, `no-new-privileges` |
| Nothing written outside the work and output directories | read-only root; a memory-backed work directory of `disk_mb`, not executable unless the spec says so; no shared-memory mount, and the message-queue directory covered read-only |
| Not root | a numeric user other than 0 (default 65534) |
| Bounded | `cpu_cores`, `memory_mb` with no swap, a process limit, the lowest cpu weight, first to go under memory pressure, logs capped at 2 MB |
| No network | `--network none`, unless the run declares egress and the backend was given a named egress-only network |
| Nothing of the machine | no engine socket, no path of the machine, except one declared cache directory mounted read-only |

A spec that would loosen any of these is refused before the engine is asked anything: a root
user, a missing limit (zero means none, never unlimited), a gpu, a writable cache, a cache path
that is the root, the engine socket or the work directory, declared egress with no egress
network, an environment variable whose name looks like a credential. The finished argument list
is checked once more (`loosened()`), and a list with a forbidden or missing flag is not run.

### Ownership

Everything the backend creates (a container and one output volume per run) carries
`axiom.workloads=1`, `axiom.workloads.backend=container` and `axiom.workloads.run=<run id>`.
Before any stop, removal or count the labels are read back from the engine, and the removal is
by the id that was read. A container without the labels is never touched, whatever it is named.
The backend creates no network; an egress network is the operator's and is only named.

### The four calls

- `submit` starts the run, or returns the handle the run already has. The check is against the
  engine, so a second process does not start it twice.
- `poll` maps the container: created is `queued`; running is `running`; exit 0 is `finished`;
  any other exit is `failed`; no container, or an engine that does not answer, is `lost`.
  `describe()` adds the exit code and the reason: `exit_code_<n>`, `memory_limit_exceeded`,
  `wall_clock_exceeded`. The handle (`backend`, `job_id`, `run_id`) is enough on its own: a new
  process polls, cancels and collects from it.
- `cancel` removes the run's container and volume. It has no effect on a finished run, whose
  outputs are still to be collected.
- `collect` copies out the one declared output directory (`$AXIOM_OUTPUT_DIR`) and nothing
  else, as an archive read with a byte limit. Only regular files are taken, each within
  `max_file_bytes`, all within `max_total_bytes` and `max_files`. A link of any kind, a device,
  or a path that leaves the directory is refused and named. Files are written new, mode 0644,
  under `<collect root>/<run id>/`, and returned by path, size and SHA-256. Then the container
  and its volume are removed. The work directory was memory and is gone when the container
  stops.

### Lifetime guards

- **Wall clock.** A run past `wall_clock_seconds` is killed and reported `failed` with
  `wall_clock_exceeded`. The limit travels as a label, so any process enforces it.
- **`sweep()`** removes labelled containers older than a limit or whose run is no longer known,
  with their volumes, kills labelled runs past their wall clock, and returns what it did.

### The cap, per platform

`room(cap, running, want)` is the pure rule: the sum of cpu, memory, disk and gpu of running
work plus the new run must stay within the cap; wall clock is not summed. It returns what is
used and free as `Resources`, the terms a workload's needs are stated in. `default_cap()` gives
a third of the cores and a fifth of the memory when no cap is declared, from the engine's own
totals. `resolve_resource_group()` decides how the cap is held:

| Where | Mode | What holds the cap |
|---|---|---|
| Linux, cgroup v2, engine running natively | `kernel` | Every run starts inside one parent group (`axiom-workloads`) that carries the cap's cpu and memory. The kernel bounds the sum. The parent must exist first: see `operator-capacity-group.md`. If it is missing or looser than the cap the backend refuses with "the capacity group is not set up" and the step to run. Nothing here creates it or needs root |
| macOS, a desktop engine, cgroup v1, a rootless engine | `accounting` | The backend refuses to start a run that would take the sum of the limits of running, labelled containers over the cap. Each container still has its own hard limits |

`accounting` is the weaker guarantee, and a reader must not take it for the other. It bounds
the sum of declared limits, it is enforced by the process that starts a run and not by the
kernel, and two processes starting runs at the same moment can both pass the check. Both modes
apply the accounting rule; `kernel` adds the kernel's limit.

### The dependency cache

Only the mount contract: a run may be given one declared cache directory, mounted read-only,
and a writable cache is refused. Nothing fills the cache and nothing addresses it by content
yet; both come with the trusted workload that fills it.

### The conformance probe

`run_probe(backend, image=..., host_paths=...)` starts a probe run through the backend and
checks from inside the container. `enable_capacity(report)` returns a refusal unless every
check passed; an empty, short or foreign report is refused. The paths are input: the probe
names no path, address or secret of any machine.

| Check | Passes when |
|---|---|
| `probe_can_see` | the probe finished and could read, write its work directory, allocate a little and start a process |
| `host_paths_unreadable` | none of the given paths exists inside the container, and every one was looked at |
| `undeclared_address_unreachable` | no interface but loopback is up, there is no route, and the connection fails |
| `memory_limit_kills` | an allocation of one and a half times the limit is killed (exit 137) |
| `pids_limit_holds` | fewer processes start than were tried |
| `no_write_outside_work` | no directory or mount point outside the work and output directories is writable |
| `no_docker_socket` | the engine socket is absent |
| `not_root` | the user id is not 0 |
| `no_capabilities` | every capability set, the bounding set included, is empty and new privileges are off |
| `over_cap_run_refused` | a run larger than the cap is refused before anything starts |

A check passes only on a positive observation; a line the probe did not write is a failure.
Each check has a negative control: a loosened container makes it fail.

By hand: `python -m axiom.extensions.builtins.workloads.probe --image IMAGE --host-path PATH`.

### What A2 does not do

- **A container shares the machine's kernel.** This backend is for an organization's own
  private code. Controlled or model-written work waits for the virtual-machine backend.
- **No per-address egress.** Egress is none, or everything the one named network can reach.
- **Nothing runs on a timer.** Wall clock is enforced when `poll`, `describe` or `sweep` is
  called. Until a schedule calls `sweep`, an unwatched run can outlive its limit.
- **The output volume is not size-limited while a run writes to it.** The limits apply to what
  is copied out. A run can fill the engine's store until its wall clock ends it; the engine's
  disk and its shared store are the node steward's hygiene work, as ADR-297 says.
- **The work directory is memory.** Its pages count against the run's memory limit, so
  `disk_mb` is not disk beside memory. A build that needs real disk needs a later slice.
- **`cancelled` is remembered by the process that cancelled.** Another process sees `lost`.
- **Admission is not asked.** The backend does not read vitals, maintenance windows or
  priority; `usage()` reports what hosted work holds so admission can.
- **The kernel group is unverified on Linux in this slice.** Its logic is tested with stated
  inputs; no Linux node has run it. The probe must pass on the node itself before capacity is
  enabled there.
- **No images, no cache filling, no forge, no credential path, no node function change.**

### Tests

Unit tests use a fake runner and need no engine. The tests against a real engine are in
`tests/test_a2_live_docker.py`, marked `integration` (so the default run deselects them) and
`workloads_docker`: `pytest -o addopts="" -m workloads_docker <that file>`. The second marker is
not registered in `pyproject.toml`; the repository ignores unknown-marker warnings.

# Admission and matching (slice A1)

Slice A1 is the decision logic and its records. It still runs nothing real: the backend is the
test double, the agent provider is the in-memory one, and no process, network or node is touched.
Where a line under "What A0 does not contain" says a thing comes with admission, it is described
here.

## Settled in A1

**The offer envelope.** `WorkOffer` is not changed. One frozen type, `OfferEnvelope`
(`envelope.py`), carries a `WorkOffer` and what ADR-276 rule 5 and ADR-297 D2 and D4 need beside
it: `kind`, `inputs`, `deadline`, `priority`, `idempotency_key`, `origin`, `owner`, `needs`, and
four more that admission needs: `offered_by` (the principal that offers, and the actor GUARD
decides on), `offerer` (whose share of a pool it counts against and whose fallback applies: a
repository for a forge job, otherwise the origin node), `pool` and `parent`. `priority` is one of
the chain ledger's classes (`critical`, `high`, `normal`, `background`); hosted work defaults to
`background`. On the wire the envelope is a JSON document with `type` `axiom.workloads.offer`
and `version` 1, canonically encoded (sorted keys, no whitespace), and it rides the offer's
`body`: `offer_to_body()` writes it and `offer_from_text()` reads it, from a body or from a
message that delivers title, blank line, body. A provider needs nothing new to carry it. The
canonical encoding of the same document is the body compared when an offer repeats. Sending it
between real nodes, and signing it, is slice A6.

**The run's pointer back to its workload.** `RunHandle` has one new optional field,
`workload_id`, default `None`, and `RunManager.submit()` takes it. A hosted run is not
agent-backed, so `submit()` no longer requires a token for a run that is not agent-backed; an
agent-backed run with no token is still refused. Admission generates the workload's id, creates
the run with it, and writes the run's id on the workload, so each record holds the other's id.

**`build.job` fields.** Read from the control service this path replaces. Inputs, all required:
`repository`, `repository_private`, `run_id`, `job_id`, `job`, `head_sha`, `head_repository`,
`fork`, `labels`; optional `run_attempt` and `size`. Outputs: `conclusion` and `runner_name`
required; `host_lost`, `log_ref` and `artifacts` optional. A0's `commit` is now `head_sha` and
its `forge_job_id` is `job_id`.

## Admission

`admission.admit(envelope, *, targets, guard, afford, now, store, here, new_run, ...)`, exported
from the package as `admit_offer` because `admit` is already the record's transition. Its
answers are handed to it, so it reaches no node and no database of its own accord.

| Step | What is asked | A refusal |
|---|---|---|
| Repeat | Is `(origin, idempotency_key)` already recorded? The same body returns the existing workload; another body is refused | `idempotency_key_reused` |
| Offer | Is it well formed for its kind: tier, declared kind, needs for that kind, inputs against the input schema, a parent that is still going, no controlled code | `unknown_tier`, `unknown_kind`, `kind_mismatch`, `inputs_do_not_match_schema`, `parent_canceled`, `parent_failed`, `parent_orphaned`, `controlled_code_no_run_list` |
| 1. GUARD | `guard(offered_by, "workloads.offer.<tier>", "principal://<recipient>")`. The default is the agent gate's own path to `decide()` | `guard_refused`; held as `guard_asks_a_person` or `act_offer_waits_for_a_person` |
| 2. KEEL | `afford(ask)` for each target of the offer's pool whose declared limits the workload fits: yes, no, or not before a time | the answer's own code: `maintenance_window_open`, `vitals_over_limit`, `vitals_blind`; `deadline_cannot_be_met` |
| 3. Match | `matcher(needs, candidates, free)` over the targets that did not say no | `no_target`, `no_target_fits`, `no_single_best_target` |

- The cap is per target, so the second question is asked per target, between the check of
  declared limits and the choice. The receipt lists the answers in the order guard, afford, match.
- **Held.** An `act` offer from another node is `submitted` with reason `held` whatever GUARD
  said. Releasing a held offer is not built.
- **Controlled code** is refused outright: no run list can be resolved yet.
- **Admitted.** The workload is `working`, or `submitted` with reason `queued` when its target is
  full or its offerer is at its limit. Either way a steward is named (the offer's recipient) and
  a run exists.
- **Refused for want of capacity** (the second and third questions, a deadline): the result names
  the pool's fallback, from `resolve_fallback()`.
- **The receipt** is ADR-126's typed decision receipt: `decision_type` `choice`, `options`
  (`admit`, `queue`, `hold`, `reject`), `chosen`, `decider` and `decider_kind` (`rule`),
  `evidence` (one entry per question), `outcome` (empty until the work ends), and `unmet`: each
  refusal as `{id, why, fix}`.

The default answer to the second question is `afford_node.node_afford(state_dir)`. It reads the
node's maintenance windows (`windows.blocking()`), KEEL's last vitals verdict through the chain
ledger's `resource_level()`, and then the cap. An open window, `pressure`, `critical` and a node
with no fresh reading all answer no. "Hosting" in the cap's sum means admitted and started; a
queued workload holds a place in line, not capacity.

## Matching and the registry

Execution targets belong to the registry (the `corral` extension, ADR-294). This extension keeps
a target table in memory only and has no table for targets in its schema.

`match()` now applies ADR-297 D4's order in full: narrowest reach, then `local` over `site` over
`hosted` over `peer`, then the most free capacity under the cap (the caller measures it and
passes `free`), and a tie is refused and names the tied targets. `ExecutionTarget` gained the
fields the registry will hold: `pool`, `reach_state` (`verified`, `unverified`, `stale`; anything
not verified reads as `outside`), `windows`, `queue`, `allocation`, `authorized_persons_ref`.
Its `classification` and `kinds` are the registry's `classification_ceiling` and `accepts_kinds`;
`corral_policy.target_from_revision()` maps the names. Intake matches only within a pool.

`corral_policy.py` attaches this extension's `fits()` and `match()` to the registry's
`axiom:execution-target` kind as its strict policy (`sources.register_policy`). The request body
is the workload's needs, with `among` (the targets the node could afford) and `free` beside
them. `corral_matcher()` is a `matcher` for admission: one lookup, one receipt, whose id is the
evidence for the third question. The registry's core imports nothing of this extension. The
registry does not ship that kind yet, so the registration is recorded and not applied, and the
default matcher is `match()` over the in-memory table.

## Idempotency, the queue, the store

- **`(origin, idempotency_key)` admits once.** The store keeps the pair for as long as it keeps
  the workload, which is longer than the 24 hours ADR-276 rule 5 asks for. Nothing is pruned yet.
- **The queue** (`queue.py`) is pure. The order is priority, then deadline, then arrival. One
  offerer may have `QueuePolicy.per_offerer_limit` workloads hosted on a target at once (4 unless
  a caller says otherwise); a workload over that limit is passed over. The line waits for room
  for its head and does not let a smaller workload behind it go first. `plan_starts()` says about
  when each queued workload starts; admission refuses a deadline that plan cannot meet, and a
  workload queued behind work that states no wall clock limit has no promised start.
  `next_to_start()` gives the queued workloads that start when a run has finished.
- **The store** (`store.py`, `store_db.py`) keeps workloads and their receipts behind one
  interface: in memory, and in the `workloads` schema (ADR-052; one expand-only migration, tables
  `workloads` and `workload_receipts`). Every state change is written with a `StateReceipt` that
  carries the digest of the one before it; a receipt that does not continue the chain is refused.
  `verify_chain()` checks a history. Receipts are not signed yet: `signature` is empty until the
  node's key signs them (slice A6).

## After admission

`lifecycle.Host` holds a store, a backend and the run manager.

- `offer()` admits and, for a workload that may start, submits its run to the backend and
  records the backend's job id.
- `step()` is a workload's next step. A cancelled, failed or orphaned parent cancels its child
  here, and not before. Otherwise the backend is polled: a finished run completes the workload
  with outputs checked against the kind's output schema, or fails it.
- `cancel()` cancels the run through the backend and the run manager.
- `start_next()` starts queued workloads when a run has finished, and asks the second question
  again for each, so nothing leaves the queue inside a window.
- `expire()` fails a queued workload whose deadline has passed and names its fallback.
- Each ending is published through a `publish(subject, payload)` hook as `workloads.completed`,
  `workloads.failed` or `workloads.canceled`; `events.bus_publisher()` is the platform's event
  bus behind that hook.

`joins.join()` decides a fan-out: all, any or a count, and whether the rest are cancelled or left.

`inbound.receive_offer()` decides a message from a peer that the agent seam let through: the
signature, the peer's state (only `federated` is heard), the envelope, that the sender is the
offerer, then admission. `result_document()` returns state, outputs and the receipt chain in the
shape of a signed object; `verify_result_document()` checks it.

## Skills

`workloads.list` and `workloads.show`, on the command noun `workloads`. Both only read. No verb
offers, admits or cancels.

## What A1 does not contain

- No real backend, forge intake or transport between nodes.
- No signing of receipts or results, and no transfer of stewardship.
- No release of a held offer, and no verb that offers, admits or cancels.
- No pruning of old workloads, and no durable run store (the run manager's store is its own).
- No change to the node function list.
