# ADR-20261207-1637: One sandbox: a policy, a runtime that passed the probe, and one brokered channel

**Status:** Proposed (2026-12-07). Not accepted; nothing is built. The owner asked for it
(2026-12-07): kits must be able to ship code for conform and derive, sandboxed work overlaps the
workload concept, and the design must follow a study of industry practice, remove duplication,
and give primitives that serve as many scenarios as possible.
**Related:** [ADR-297](adr-297-a-workload-is-offered-admitted-placed-as-a-run-and-hosted-by-a-node-that-lends-capacity.md) (workloads; this is what its backends are built from); ADR-250 (run, workspace); ADR-203 (data kits; decision 6 and phase 3 are superseded here); ADR-20261207-1924 (the derive stage; D8 is amended here); ADR-213 D6 (library extractors); ADR-039 (verified computation); ADR-036 D10 (agent heartbeats); ADR-285 (the fixer); ADR-040 D6 (the sandbox it left unbuilt).

## Context

### What the platform has today (inventory of `origin/main`, 2026-12-07)

Seventeen places run code on someone's behalf. Five of them each built their own "child with
limits", with five different limit types, and none confines network and files on a path that
is in use:

| Where | Whose code | What confines it | Channel | In use |
|---|---|---|---|---|
| `workloads/adapters/container.py` | an organization's image | Docker: no capabilities, read-only root, no network, cpu, memory and process limits | command in, files out | No caller |
| `scidisplay/compute.py` + `compute_worker.py` | model- or person-written maths | `python -I`, clean environment, `setrlimit`, an AST allow-list, wall clock | one JSON request on stdin, one JSON line back | Yes |
| `library/extract/runner.py` | extension and kit extractors | a spawned process with a memory limit and a timeout; no network or file limits | a pickled pipe | Yes |
| `agents/sandbox_spawn.py` | platform agent heartbeats | a transient systemd unit (Linux only; elsewhere unconfined) | stdio | Yes |
| `vega/federation/wasm_sandbox.py` | a peer's `.wasm` | wasmtime, memory cap, timeout | JSON on stdio | No caller |
| `data_platform/kit/runner.py` | **a contributor's `conform/*.py`** | **nothing: imported into the platform process** | function call | Yes, including the MCP skill `data.kit_try` |
| `release/llm_fixer.py` | **model-written edits, then the repository's tests** | a throwaway worktree, secrets stripped from the environment, a timeout | subprocess | Yes, when enabled |
| `scidisplay/compute.py` (peer path) | a peer's reply | none: the reply is unpickled | ssh, base64 pickle | Reachable |

Also: two classes named `SandboxSpec` in one package, a `SandboxConfig` in the extension
contracts and another in the wasm module, `Resources` in workloads, and the systemd directives.
Two job lifecycles (`TaskRunner` and `RunManager` with `Backend`). No channel anywhere carries
more than one request and one reply between a host and a confined child.

### What industry does (survey, 2026-12-07; sources in `docs/working/sandbox-industry-survey-2026-12-07.md`)

- **Default deny.** No network, one writable scratch directory, outbound access only through
  an allow-list. No secret inside the sandbox.
- **Two tiers.** Operating-system confinement for code from a known author on your own
  machine: Seatbelt on macOS and bubblewrap with a system-call filter on Linux (OpenAI Codex,
  Claude Code, Meta's coding agent). A separate kernel for hostile or model-written code:
  Firecracker microVMs or gVisor (E2B, Modal, Vercel, Cloudflare).
- **Data platforms pass batches to a pure function.** Snowflake and Databricks hand user
  Python a batch of rows and take a batch back; the platform does every read and write, and
  the network is denied unless granted by name.
- **Fail closed.** If the sandbox cannot be confirmed, the code does not run.
- **The channel is a child process speaking framed JSON-RPC** (MCP and the language-server
  protocol over stdio; the same messages over a VM socket for microVMs).
- **Agent "computers" are the same thing kept alive.** xAI's Grok Bot, Meta's Muse, Google's
  Gemini agent, Manus and others give an agent a long-lived machine with a browser, files and
  a shell, tied to an account or a conversation. Common to them: state persists (some sleep
  and restore from a checkpoint); a person can watch, take over for a sign-in and hand back;
  the model never sees a secret. They differ on what matters most. Meta and Google keep real
  credentials outside the agent's machine and attach them at a host-side gate that is the only
  way out to the network, with the agent holding stand-in tokens; Grok Bot keeps the signed-in
  session on a computer shared by all of an account's bots, defaults to an open network, and
  its own documentation says the bots are not separated from each other.

### What the first production node allows (read only, 2026-12-07)

The conform service runs as an ordinary user. It cannot reach Docker, and the `docker` group is
root-equivalent. bubblewrap 0.9 is installed; Ubuntu 24.04's AppArmor restriction stops it
isolating the network until a profile for it is installed (one root action, Ubuntu's documented
fix). `systemd-run --user --scope` works with cpu, memory and process limits and no root.

## Decision

**The platform has one way to run code it does not trust: `axiom.infra.sandbox`. A sandbox is
a policy, a runtime that has passed the probe on this machine, and one channel. Everything that
runs contributor, third-party or model-written code uses it, and nothing else may.**

**A sandbox is a place, and it is kept apart from the work done in it.** Work is temporal: a
call, a run or a workload, as ADR-297 D0 defines them. A place is where work executes: what it
may touch, how long it lives and who may attach. A kit transform is short work in a place that
is thrown away. An agent's computer is a place that lives for months and hosts many runs. Both
are this one primitive with its dials set differently.

### D1. Three parts, each with one definition

- **Policy** (`SandboxPolicy`): what the code may touch. Limits (cpu, memory, processes, wall
  clock, scratch size, bytes it may send back), files (read-only mounts by name, one private
  scratch directory), and seven dials, each closed unless opened by name:

  | Dial | Closed | Open |
  |---|---|---|
  | Tier | process | kernel |
  | Lifetime | one call or one pass | named and persistent; may sleep and resume (D10) |
  | State | none, wiped | files, a browser profile, history (D10) |
  | Egress | none | named destinations, or the open web, through the gate (D11) |
  | Credentials | none | stand-in tokens, real ones attached at the gate (D11) |
  | Attached person | nobody | watch; take over and hand back (D12) |
  | Devices | none | a named device, such as a GPU |

  Some settings force others, and the policy is refused unless they hold: model-driven work
  with any egress needs the kernel tier; persistent state needs an owner and an expiry; an
  attached person needs a recorded consent. This is the only limits type;
  `workloads.fit.Resources` and `Egress` move here and the others are removed (D8).
- **Runtime**: how the policy is enforced. One interface, `start(policy, command) -> child`.
- **Channel**: how the node and the child talk (D4).

A sandbox never holds a platform credential, a database login or the platform's environment.
This is ADR-297's rule for backends and ADR-250's for workspaces, applied to every use.

### D2. Two tiers, chosen by who wrote the code

| Tier | Boundary | Runtimes | For |
|---|---|---|---|
| **process** | The machine's kernel, shared | `seatbelt` (macOS), `bubblewrap` (Linux, with a system-call filter, limits from a systemd scope), `appcontainer` (Windows, in a job object; added 2026-12-08), `container` (Docker or Podman, the arguments `workloads` already builds) | Code a known person wrote and an operator approved: kit normalizers, transforms and extractors, an organization's own build |
| **kernel** | Its own kernel | `microvm` (ADR-297's virtual-machine backend), later a remote sandbox service behind the same interface | Model-written code and commands, code from an unknown party, controlled codes |

The tier follows who vouched for the code, not only who wrote it: code a person reviewed and
approved may run on the process tier; code that promoted by policy with no person's review
runs on the kernel tier. A policy states the least tier it accepts and the runtime must meet it. Until a kernel-tier
runtime exists, work that needs one is refused with that reason, as ADR-297 D5 already says.
The fixer is the one current caller that needs it; until the tier exists it runs only where
its host is itself a throwaway machine (a hosted CI runner). The verified-maths worker stays on
the process tier as a stated exception: what it runs is an expression that has passed an AST
allow-list, not a program.

`wasm` is not a tier of its own. It is retired with its unused module (D8) and can return as a
runtime if a use appears.

### D3. A runtime is used only after it passes the probe, and nothing falls back

`workloads/probe.py` becomes the sandbox probe and runs against any runtime. From inside, it
must fail to: open a network connection, read a planted file outside its mounts, write to a
read-only mount, exceed its memory and process limits, and see the platform's environment; and
it must succeed at what it is allowed, so a pass means it looked and was stopped. It keeps
every check `workloads/probe.py` requires today (not root, no capabilities, no engine socket)
and adds: no view of other processes, no tracing them, no session bus. It runs per runtime and
per class of dials (sealed, egress, persistent, attached), because a pass for a sealed place
says nothing about one with a network. The result is keyed to the kernel, the runtime's
version and the confinement profile's hash, so any change to those voids it; and every
session's first exchange is a cheap canary of the same checks. On macOS, Seatbelt confines
files and network but not memory or process count, so a macOS pass is a development grade:
good for `kit-try`, never for a node that serves others. With no
runtime that passes for the tier asked, the call is refused and names the failed check and its
fix. No caller may run the code another way.

### D4. One channel: framed JSON-RPC over the child's standard input and output

Messages are JSON-RPC 2.0 with length-prefixed framing, as MCP and the language-server protocol
use. Three properties make it one channel for every use:

1. **Either side can call.** The node calls the child ("normalize these records", "derive this
   chunk"). The child calls the node only for functions the session offered by name
   ("readings for these channels in this span"). An unoffered call is an error. This is how
   data gets in: the node reads on the child's behalf, bound to what that caller may see.
2. **A frame can carry bytes.** A message may be followed by a binary payload with a declared
   type. The first build sends rows as JSON; a columnar payload (Arrow) is added when a
   measurement shows the need, with no change to the protocol.
3. **One request is the same thing as a session of one.** A single calculation and a
   long-lived worker use the same framing, so there is no second protocol for "one shot".

4. **It is not the child's standard output.** The channel is a dedicated pair of file
   descriptors, so a `print()` in guest code cannot corrupt it. Standard error is captured,
   bounded, and returned with a failure. The first exchange is a version handshake.
5. **The site is fixed when the session opens**, from the bundle registry. No offered function
   takes a site, a feed outside the kit's own, or a credential as an argument. Each session
   has budgets on what the node will do for it: rows, time span, number of calls, a statement
   timeout, and a frame size checked before parsing.
6. **Records travel in batches and readings in columns from the first version.** `axiom_guest`
   batches records, with an error slot per record so one bad record does not sink the pass.
   `reader` returns columns, not rows, so the guest API does not change when the payload
   becomes Arrow. A large file is a read-only mount (D5), and a long result is sent as chunks.

The node validates everything that comes back against the declared result shape and stamps what
it owns (site, source, provenance) itself. Pickle is never used across the boundary. The child
dies with its parent; a place the node no longer tracks is swept.

The same messages run over a VM socket for the kernel tier and over the agent provider seam for
a remote steward, so a session does not change with where it is hosted.

### D5. Files in and out, for work that is not a conversation

A batch job (a build, a simulation run) declares input files, mounted read only, and output
files, copied out within stated sizes. This is what `ContainerBackend` does today; it stays and
becomes available on every runtime. Channel and files are the only two ways across the boundary.

### D6. How this sits with workloads and runs

- **The sandbox answers "where and how confined".** It knows nothing of offers, admission,
  stewards or schedules.
- **A workload (ADR-297) answers "who agreed to do it, and when".** Its container and virtual-machine
  backends are sandbox runtimes behind the four calls. Its scheduler and cloud-machine backends
  are **external targets**: the node cannot probe a remote cluster, so their confinement is
  attested by the target's record (ADR-294) and they are outside D3.
- **Kit code inside the node's own conform and derive passes is a call, not a workload.** By
  ADR-297 D0 a workload exists when another party must accept the work. The node runs its own
  site's approved kit under its own authority, so it opens a sandbox session directly. The
  same kit code handed to another node, or run on lent capacity, is offered as a workload and
  hosted in the same sandbox there.
- **Delegated work** (a local agent, a subagent, a remote agent) is ADR-297's path unchanged.
  What this decision adds is that every steward hosts it in this sandbox.

Every scenario is one form of work in one setting of the place:

| Scenario | Work | Place |
|---|---|---|
| Kit normalizer or transform; extractor; verified maths | call | process tier, per pass or call, sealed |
| A build, a simulation run | workload | process or kernel tier, per run, files in and out |
| The fixer editing and testing code | run | kernel tier, per attempt, sealed |
| An agent with its own computer | many runs over a conversation | kernel tier, persistent, egress, a person may attach |
| A subagent given a task | run or workload | a place of its own, always; a parent shares by sending files, never its place |
| A remote agent accepting work | workload | a place on the receiving node, under that node's policy |
| A support session | a person attached | an existing persistent place |

### D7. The guest side is one small library

`axiom_guest` ships with Axiom, has no dependencies, and is mounted into every Python sandbox.
It carries the channel loop and the types guest code registers with. A kit author writes
ordinary functions:

```python
from axiom_guest import normalizer, transform, DerivedEvent

@normalizer("example/frame-v1")
def rows(record): ...

@transform("high_runs", version="1", roles=("level",))
def derive(reader, start, end, state, params): ...
```

`reader` is a proxy whose calls go over the channel. `kit-try` on the author's machine runs
the kit through the same sandbox, so they see the limits and refusals the node will apply. A
refusal names the path or address that was blocked. The first version offers the standard
library and `axiom_guest`; declared third-party packages from a node-pinned list are an open
question.

### D8. What is replaced, so there is one of each

| Today | Becomes |
|---|---|
| Kit `conform/*.py` imported in process (`kit/runner.py`, skill `data.kit_try`) | A process-tier session. **Closed first**, before any new capability |
| Node refuses bundles with code (ADR-203 decision 6) | Accepts them when the flag is on and a runtime has passed the probe; runs normalizers and transforms in sessions |
| Library extractors: spawned process, pickled pipe | A process-tier session; `Outcome` and its failure classes are kept |
| scidisplay worker: `setrlimit` and stdin JSON | A process-tier sandbox, one request; its AST allow-list stays as a second check |
| scidisplay peer path: ssh and unpickling the reply | Removed. A peer computation is a workload with a typed result |
| Agent heartbeats under a transient systemd unit | The `bubblewrap` runtime's limits use the same systemd scope code; heartbeats are platform code and keep their unit |
| Fixer runs model-edited tests on the host | Kernel tier when it exists; until then only on a throwaway CI host |
| `wasm_sandbox`, `SubprocessDispatcher`, `NoSandboxEnforcer`, both `SandboxSpec`s, both `SandboxConfig`s | Removed, or replaced by `SandboxPolicy` |
| `workloads/probe.py`, `ContainerBackend`, `fit.Resources` | Kept; moved under or built on `axiom.infra.sandbox` |

Not changed: extensions and hooks an operator installs run in process, as reviewed releases.
`TaskRunner` (detached platform commands) and `RunManager` remain two lifecycles; joining them
is ADR-297's work and not decided here.

### D9. Build order

Each slice lands alone, test first.

1. **The primitive.** Policy, the `bubblewrap`, `seatbelt` and `container` runtimes, the probe
   generalised, the channel, `axiom_guest`. Tests on Linux and macOS: every probe check, a
   session with calls both ways, every limit ending the child, a bad reply refused.
2. **Kits.** `kit-try` and `kit-check` through the sandbox (closes the in-process import).
   Then normalizers in conform and transforms in derive on the node, behind the flag
   `kit_code`, off by default. End to end: a kit bundle with a normalizer and a transform is
   submitted, approved, conformed and derived, and its events are in gold.
3. **Existing callers.** Library extractors, the scidisplay worker; the peer pickle path
   removed.
4. **Workloads.** `ContainerBackend` re-based; the fixer hosted.
5. **Kernel tier.** The `microvm` runtime, with ADR-297's slice A9.
6. **The gate.** Egress through one gate, stand-in tokens, approvals in the client (D11).
7. **The persistent place.** The lifecycle, checkpoint and restore, the browser, attach and
   hand back (D10, D12). Slices 6 and 7 each need their own go-ahead.

### D10. A persistent sandbox is ADR-250's workspace, with one lifecycle

`create`, `start`, `suspend`, `resume`, `wipe`. A per-call sandbox does all five in one step. A
persistent one is ADR-250's workspace under its existing name and registry, and this
supersedes ADR-250 D3's "one run at a time" and its container-only form: it has an owner
(a person, an agent or a conversation), an expiry, and a size limit on what it keeps. Its
state is encrypted at rest and belongs to that one place; it is never shared between agents
or accounts. A suspended place is checkpointed and holds no cpu or memory; it still counts
against the node's cap for disk (ADR-297 D6a), and KEEL reclaims an expired one. A place that
cannot be restored exactly is restarted clean and says so. KEEP holds the key its state is
encrypted with. All sandboxes, per call or persistent, are accounted in one place against the
node's cap.

### D11. One gate is the only way out, and credentials are attached there

A sandbox with egress has no network of its own. Its traffic leaves through one gate that runs
outside it, on the node. The gate checks every request against the policy (destination, port,
method, path), refuses addresses inside the node's own networks, and writes the record. The
kernel tier reaches the gate over the VM socket; the process tier over a socket mounted into
it.

To check a path or attach a credential on an encrypted connection the gate ends the
connection itself, with a certificate authority that exists only for that place. The gate
resolves names, pins the address it checked, and checks every redirect again. A stand-in token
is bound to one place, one credential and one host, and is never attached after a redirect to
another host.

Real credentials never enter the place. KEEP holds them. The place holds stand-in tokens that
mean nothing elsewhere, and the gate swaps in the real credential for a request the policy and
any needed approval allow. This keeps ADR-250's rule that a workspace never holds a key, and
it is what Meta's and Google's agents do. A place does not get a vault of its own.

A signed-in browser session is a credential too. The aim is that the gate keeps the real
session cookie and the browser holds a stand-in, like any other credential; this needs a spike
before it is promised. Until it is proven, a place that holds a signed-in session has
allow-listed egress only. During a take-over every process in the place except the browser is
frozen, what the person types is not recorded, and no checkpoint is taken until the browser
has restarted.

Approvals for consequential actions are asked in the client, never in the conversation the
agent can write to, and are scoped: once, this session, this task, until a time, or standing
(ADR-236).

### D12. A person can attach: watch, take over, hand back

The control channel (the screen and its input, or a terminal) is a host-side connection the
place cannot reach or see. Three levels, each needing consent recorded as ADR-183's levels
are: **watch**; **take over**, during which the agent is paused and receives nothing the
person types; **hand back**, after which the agent resumes and is told only that the step is
done. Taking over never widens the policy: the person inside the place has the place's egress
and nothing more. The support session of ADR-250 D6 is this, attached to a terminal.

Prompt injection is not solved by any of this and no surveyed vendor claims otherwise. The
boundary is what holds when the defences fail: content the agent reads cannot reach a real
credential or another place. A place allowed to read the open web can still leak what it
knows through the addresses it asks for, which is why a place that has read anything above
`public` reads only from its allow-list.

### Amendment (2026-12-08): the Windows runtime, and what slice 1 proved on each system

Slice 1 is built and runs on four systems in CI (`.github/workflows/sandbox-runtimes.yml`),
where a system with no runtime fails and each must reach its grade:

| System | Runtime | Grade reached | Limits held by |
|---|---|---|---|
| Linux x86-64 | `bubblewrap` | production | a systemd user scope |
| Linux arm64 | `bubblewrap` | production | a systemd user scope |
| macOS | `seatbelt` | development | nothing place-wide (as D3 says) |
| Windows | `appcontainer` | production | a job object |

- **Windows is a process-tier runtime of its own.** The guest runs in an AppContainer with no
  capability (no network, loopback included; no file its access list does not grant to the
  container), inside a job object that holds memory, process count and cpu for the whole
  place and ends every process when the node lets go. Its token has every privilege removed
  but the one for walking folders. The guest is granted read on the interpreter and the guest
  library (to the "all application packages" group, as Windows' own system folders are),
  read on its mounts and modify on its scratch (to its own container identity, removed on
  close). Each place has its own container identity.
- **The administrators group is not turned deny-only.** Doing so stops the guest from starting.
  Inside a container the group opens nothing, because a container process is refused any
  object whose access list does not also name its container; the probe's file and process
  checks show this on an elevated runner. The Windows `not_root` check is therefore "a
  container token holding no privilege but the one for walking folders".
- **Granting read on the interpreter needs the right to change its access list.** On a
  machine where the node's account does not own the interpreter's folder, an administrator
  grants it once. This goes in the node recipe.
- **A home folder that shows only the way in is not a leak.** `bubblewrap` builds the guest's
  file tree from nothing, so the empty folders above a mount exist. The probe passes a home
  listing that shows only those and fails any other name.
- **An engine pipe counts only if it opens.** Windows shows pipe names to every process.
- **The `container` runtime moves to slice 4**, where `ContainerBackend` is re-based, so there
  is one argument builder.
- **A node on Ubuntu 24.04 needs the bubblewrap AppArmor profile** before the runtime can pass
  (the CI runner turns the restriction off instead). This is the node change already decided.

### Amendment (2026-12-08): slice 2, first half: a kit's `conform/` code leaves the caller's process

`kit-try`, `kit-check` and the sample inventory no longer import `conform/*.py`. They open
one session (`kit/sandboxed.py`) that may read the kit's `conform/` folder and its sample
bronze and nothing else, and they hold the same two registries as before; each function in
them forwards over the channel. What this settled:

- **Files written the first way load unchanged.** A file that defines `register_all` or
  `register_deposits` is loaded by the guest and registers through them. The decorators
  (`normalizer`, `deposit_normalizer`) are the other way. No kit has to be edited.
- **A file that cannot be imported is reported, and the guest goes on.** `guest.describe`
  lists each file with what it registered or the error it raised; the caller refuses the
  kit naming the file.
- **A reading's time crosses as the same instant.** A `datetime` in a row is marked on the
  wire and comes back a `datetime`, with its zone or without one, so the rule that refuses
  a time with no zone still judges what the normalizer returned.
- **A deposit is pulled a batch at a time** (`deposit.open`, `deposit.next`,
  `deposit.close`): one file can be millions of readings, and a caller that stops early
  closes it. `Declined(reason)` in guest code is the decline conform already records.
- **What kit code raises keeps its name.** The caller raises an exception whose class is
  named as the guest named it, so every message a provider reads is the one they read
  before.
- **An author's machine may use a development-grade runtime**; a machine with none is
  refused with what to install. The unit suite, on a runner whose sandbox cannot start,
  runs the guest loop as a plain child process (`tests/_kit_sandbox.py`, tests only); the
  per-system lane runs the same kit rows on the real runtime of each system and substitutes
  nothing.

Still to do in slice 2: normalizers in conform and transforms in derive on the node, behind
the flag `kit_code`. There the row normalizer is called a record at a time today; the node
path batches records per call.

### Amendment (2026-12-08): slice 2, second part: a kit's normalizers in the node's conform

Behind the flag `kit_code` (off by default; off, the node refuses every bundle that carries
code, as before). `kit-promote --with-code` sends `conform/`. What the node does with it:

- **At submit** the code is loaded in a sandbox and asked what it registers; none of its
  functions is called. A bundle that does not load, registers nothing, registers a schema
  ref the node's own packages already read, or registers a deposit normalizer is refused
  with the reason. What it registers is recorded in the bundle's manifest, so the reviewer
  approves named schema refs. A node accepts only a production-grade runtime.
- **In a conform pass** every applied bundle that carries code gets a sandbox of its own
  for the pass. A checked bundle is not run: approval is what puts code in a pass.
- **One site's code reads only that site's connectors.** The registry conform reads with
  is asked per site; a record of another site with the same schema ref finds no reader and
  is counted as unknown, as it would be without the kit.
- **The node's own normalizer always wins**, and a row from kit code cannot set `site`,
  `schema_ref`, `row_hash` or `conform_version`: what the code put there is dropped and
  the platform fills them.
- **A failure stays with its site.** A bundle whose sandbox will not start is in the
  pass's report (`kit_code`) and the pass goes on with everything else.

Not in this part, and refused or absent rather than half-done: deposit normalizers from a
kit (a file's bytes need D5's files-in path, and the content store is shared between
sites); transforms in derive; batching records per call (a record is one call today).

### Amendment (2026-12-08): slice 2, third part: a kit's transforms in the node's derive

A kit's `transforms/*.py` register with `axiom_guest.transform(name, version=, roles=,
family=, chunk_seconds=)` and travel with `kit-promote --with-code`, in the same bundle and
the same sandbox as its normalizers. Behind the same flag, `kit_code`.

- **The reader is lent, one call at a time.** The runner's reader is already held to one
  site, one feed, one source class and the feed's watermark. For the length of one derive
  call the node answers `reader.roles`, `reader.readings`, `reader.buckets` and
  `reader.units` from that reader; outside a call it answers none of them. The code never
  names a site or a feed, so it cannot ask for another's.
- **One answer carries a bounded number of readings** (200,000). More is refused with what
  to ask instead: a shorter span, or `reader.buckets`, which the database computes.
- **A site's transform runs for that site's feeds only**; the runner asks the registry
  per site. A transform the node's own packages supply is never replaced. At submit a
  transform with no family or no roles, or with a name the node already has, is refused.
- **Waiting and failing keep their meaning.** `NotNow` in guest code is the runner's
  `NotNow`; anything else it raises fails that chunk under the name it was raised with,
  and the sandbox goes on to the next chunk.
- A kit's transform does not need a declared site configuration to run (the kit carries
  its own thresholds); a declared one still reaches it as `params`.

The end-to-end row runs on a real database
(`derive/tests/test_a_kit_with_code_goes_from_promote_to_events_on_a_node.py`): a bundle with
a normalizer and a transform is submitted, checked, approved, conformed and derived, and
its events are stored, with neither piece of code imported into the node's process.

Still open in slice 2: trying transforms on the author's machine (`kit-try` loads
`conform/` only); deposit normalizers from a kit; batching records per call.

### Amendment (2026-12-08): slice 2, fourth part: a kit's transforms on its author's machine

`kit-try` now runs a kit's `transforms/*.py` as a tier of its own, between the silver
declarations and gold. `kit-check` reports on them.

- **It is the node's call, on the samples.** Each transform runs in the kit's sandbox with
  `conform/` loaded beside it, through the same lent reader as on a node, chunk by chunk in
  time order with the state one chunk returns handed to the next. The reader is the derive
  stage's own, over the rows `kit-try` just conformed, and roles reach it through the
  catalogue, which `kit-try` rebuilds from the sample rows after `silver/roles.toml` is
  applied.
- **It is a dry run.** The report lists, per transform and feed, how many chunks ran, how
  many events it would make and the first five. No event is written: events are kept only on
  a node, where the derive stage retires them and records the run. An event is counted by
  its start and kind, as the node's store identifies it, so one that a chunk leaves running
  and a later chunk ends is one event.
- **Two differences from a node, both stated in the module.** The samples are taken whole,
  so there is no watermark: the walk runs from a feed's first reading to its last. A site's
  declared configuration is not on the author's machine, so a transform is given no
  parameters.
- **Failures.** A transform that raises stops the try and names its file and the chunk. One
  that asks to wait is reported as waiting. A transform whose roles no sample feed carries is
  listed as not run, with the roles that are missing. A walk stops after 2,000 chunks and
  says so.
- **The check.** A transform a node could not run as registered (no event family, for
  instance) blocks. A transform reading a role that `silver/roles.toml` gives no channel is a
  note: it would load on a node and never run.

Still not built: deposit normalizers from a kit on a node, and batching records per call.

### Amendment (2026-12-09): slice 2, fifth part: a kit's deposit normalizers in the node's conform

Behind the same flag. A deposit normalizer reads a file's bytes, and the node's content store
holds every site's files side by side under their hashes, so mounting the store would show
one site's code every other site's files. It is never mounted. What happens instead:

- **Each bundle has a folder of its own, mounted read only** (D5's files-in path), empty when
  the sandbox starts and removed after it ends.
- **A file is lent for the call.** Before a deposit normalizer is called, the node puts the
  file in hand and the files deposited beside it (what `companion` reaches) in that folder,
  and hands the code those paths. When the next file comes from another source folder, the
  earlier ones are taken back. A link where the file system gives one, so no byte is copied
  and the store's file is not touched; a copy across volumes, and always on Windows, where
  the sandbox's identity reads only what was created inside the folder.
- **The same three rules as rows.** A site's code is asked only for that site's connectors;
  a deposit normalizer the node's own packages supply is never replaced (refused at submit,
  and asked first in a pass); and `site`, `schema_ref`, `row_hash`, `conform_version` are
  filled by the platform, whatever the code put there.
- **At submit** the refs are recorded in the manifest (`code.deposits`), so the reviewer
  approves them by name.
- The row pass and the deposit pass of one conform share one set of sandboxes.

Still not built: batching records per call.

## Options considered

- **A kit-only worker** (this document's first draft). Rejected: it would be the sixth
  child-with-limits in the platform and would not serve workloads, extractors or the fixer.
- **Make every sandboxed call a workload.** Rejected: ADR-297 D0 says work under the caller's
  own authority on its own node is never made a workload for the record's sake, and a
  per-record admission would make conform slow.
- **A database role per kit worker** (ADR-203 decision 6 as written). Rejected: it needs
  row-level security on a compressed table, which TimescaleDB refuses, and a leaked login
  outlives the worker.
- **Docker only.** Rejected for nodes whose service user is not root-equivalent. Kept as a
  runtime.
- **Restricting Python in process** (audit hooks, restricted builtins). Rejected: not a
  security boundary. Kept only as a second check inside a sandbox.
- **WebAssembly for kit code.** Rejected for now: no numpy or C extensions without extra work,
  and cpu limits are hard. It can be a runtime later.
- **A vault inside each computer** (Grok Bot's shape). Rejected: a secret on the agent's disk
  is readable by whatever the agent is talked into running, and sharing one signed-in computer
  between bots removes the boundary between them. Secrets stay with KEEP and are attached at
  the gate.
- **A separate "computer" primitive beside the sandbox.** Rejected: it would need its own
  policy, probe, record and cap, and a subagent or a remote steward would have to choose
  between two kinds of place.
- **A hosted sandbox vendor.** Rejected as the default: a facility node may have no outbound
  access. It fits behind the kernel tier's interface for nodes that may use one.

## Consequences

- Kits can ship normalizers and transforms; one probe, one policy type and one channel replace
  five partial ones; two unconfined paths in use today are closed.
- A node needs a runtime that passes the probe. The first production node needs one root
  action (the AppArmor profile for bubblewrap) and the owner's yes; until then it keeps
  refusing code.
- The process tier shares the kernel. It is for approved code from known people. Nothing
  model-written is hosted on it without that being recorded as an exception.
- Cost: a session start (tens of milliseconds for bubblewrap and Seatbelt, more for a
  container) and a message round trip per batch. Bulk history loads stay on reviewed
  extensions.
- macOS's `sandbox-exec` is marked deprecated by Apple while remaining what every surveyed
  local agent uses; the `container` runtime is the fallback there.
- Amends, each in its own change: ADR-203 (decision 6, phase 3), ADR-20261207-1924 (D8),
  ADR-297 (D5 backends are sandbox runtimes; D11's probe is this probe), ADR-250 (a workspace
  is a persistent sandbox; its egress goes through the gate), ADR-183 (attach levels),
  ADR-213 D6, ADR-039, ADR-040 D6.

## Recommended positions on the open decisions (await the owner)

The owner's direction (2026-12-07): the most autonomy with the least hand-holding, sensible,
close to industry practice. The rule that follows: **inside a place nothing asks; a person is
asked only where an effect leaves the place and cannot be undone, and an answer once given
stands.**

1. **Approvals.** Anything inside a place needs no approval, because the boundary holds
   whatever the agent does there. The gate asks only for effects that leave and are hard to
   undo: spending money, sending as a person, deleting or changing data outside the place,
   the first use of a credential at a destination, and sending data above `public` to a
   destination not on the allow-list. Middle-risk actions notify and proceed (ADR-236's
   `notify`). A grant given once stands for that destination and credential until it expires
   (90 days by default).
2. **Kit bundles: autonomy is earned, and unreviewed code gets the stronger boundary.**
   Declaration-only bundles promote by policy. A bundle with code is approved by a person
   other than its submitter, who sees its hash, until that contributor has earned standing
   approval as ADR-236 D7 sets out (ten clean approvals over at least three days, accepted by
   a person). After that its code bundles promote by policy and run on the kernel tier, since
   no person reviewed them. A normalizer or transform is owned per schema or name by the
   contributor who first promoted it; another contributor replacing it is asked about. A
   contributor's samples prove nothing on their own, so the node also runs the bundle on a
   slice of the site's real bronze before it promotes. Every promotion is versioned and
   reversible (ADR-203 decision 8).
3. **Secrets stay outside the place** (D11). Autonomy comes from standing grants, not from
   a vault the agent can read.
4. **Egress for an agent's computer.** Reading the open web is allowed through the gate, with
   the node's own networks refused. Sending is allow-listed. A place that has read data above
   `public`, or holds a signed-in session, reads and sends only on its allow-list. A node with a classification
   ceiling above `internal`, or a facility-side node, has no egress.
5. **A persistent place belongs to one agent acting for one person.** It is shared across that
   agent's conversations and never across agents or people. It is suspended after 30 idle
   minutes and wiped after 30 idle days, with one notice a week before.
6. **Packages for kit code.** A node-pinned list (to start: numpy, pandas, pyarrow), built
   into the read-only image, declared by the kit. Nothing is installed at run time.
7. **The fixer.** Allowed only where its host is itself a throwaway machine (a hosted CI
   runner) until the kernel tier exists. It is off on a node that serves people.
8. **The kernel tier moves ahead of re-basing existing callers** in D9, because the agent's
   computer and every model-written use wait on it.
9. **Nodes are set up for sandboxes by the node recipe** (the AppArmor profile for
   bubblewrap; later, access to the machine's virtualisation device), so it is one approved
   node change and not a question per node.

10. **Unattended work never waits on a person.** A scheduled job runs on standing grants. If
    it meets something that must be asked, that step fails with the reason and a notice, and
    the rest goes on.

## Adversarial review (2026-12-07)

An independent review attacked this design. What it found, and what changed:

| Finding | Resolution |
|---|---|
| Auto-approved code on the shared kernel; a stolen contributor credential promotes itself | Tier follows who vouched (D2); position 2 rewritten: earned standing, kernel tier, ownership per schema, real-bronze check |
| Model-written code on the process tier (the fixer, verified maths) | Fixer only on throwaway hosts; the maths exception is stated with its reason (D2) |
| Host-offered calls had no site binding or budget | D4 items 5 and 6 |
| The gate could not check paths or swap credentials on encrypted traffic; redirects, name resolution, token scope unspecified | D11 |
| A signed-in session, take-over and checkpoints leaked what the vault rule protects | D11: stand-in cookies as the aim, allow-list until proven, freeze during take-over, no checkpoint until restart |
| The probe was thinner than the code it replaces and covered only sealed places | D3 |
| "Workspace" here contradicted ADR-250 D3; a shared parent place is unenforceable | D10 supersedes it; subagents always get their own place (D6) |
| Remote schedulers and cloud machines cannot be probed | External targets (D6) |
| Large files, row-at-a-time JSON and a row-shaped reader | D4 item 6, D5 |
| Crash, upgrade, cap accounting, debugging, stdout as the channel | D4 item 4 and its last paragraph; D10 |

Estimated cost of the channel for kit normalizers, not measured: about 5 to 10 microseconds a
row in batches of a thousand, roughly a tenth of what the database write already costs; one
message per record would be ten times that and is not offered.

## Decided by the owner (2026-12-07)

- **A person's interactive session** (a notebook) on a shared node runs on the kernel tier,
  in a place that person owns. On their own machine it runs on the process tier. A person who
  already has a shell on the node may use the process tier there.
- **A GPU is a dial, and kit code is expected to use one more and more.** A kit declares the
  devices it needs as it declares its packages, and the node-pinned package list carries
  GPU-capable builds. Reviewed code may use the node's GPU on the process tier, inside the
  cap and yielding to model serving, with the device's memory cleared between places. Code no
  person reviewed never gets the node's GPU on the process tier: it goes to an external
  target, or to the kernel tier once a GPU can be given to a microVM safely (open below).
- **Node setup is one change.** The node recipe carries the confinement profile for
  bubblewrap and gives the service user the machine's virtualisation device, approved once
  per node. The microVM software is installed when that slice is built.

## Settled by the design

- **A remote offer states the dials it needs** in the offer's needs (ADR-297 D4): least tier,
  egress destinations, devices, lifetime, attach. The receiving node matches them against its
  targets and builds its own policy, at least as strict. It never runs under the sender's
  policy, and a refusal names the dial it could not meet.
- **Sandbox time is recorded per site from the first version**, in the run record. Limits per
  site are added when a shared node's measurements call for them.
- **A transform does not need a long-lived place.** Its state is saved by the node at every
  chunk boundary, so its place can end at any moment. The node may keep a warm session open
  between passes; kit authors and the policy do not see it. What starts a derive pass is the
  derive stage's decision (ADR-20261207-1924), not this one.

## Open questions

- A GPU on the kernel tier: which microVM software can be given a GPU, whether the card can
  still be shared with model serving, and how its memory is cleared. To be studied from
  primary sources before the kernel-tier slice; until then policy-promoted kit code that
  needs a GPU waits for a person's review or runs on an external target.
- Browser control, screen sharing and stand-in cookies: a spike when the persistent-place
  slice starts.
- Not verified from primary sources: rootless gVisor and Landlock as runtimes. Arrow is the
  intended columnar payload, to be confirmed by measurement.
- The inventory lists seventeen mechanisms; eight are tabled above. In-process extensions an
  operator installs remain outside this decision.
