# ADR-20261204-0239: One connection model: the connector extension owns it, and sync and keystores are kinds of connector

**Status:** Accepted (2026-12-07, by the owner in chat). D8 (keystore policy) was accepted on 2026-12-04. Amended at acceptance so the text matches what is built: D7's supervision and single-flight bullets, D10's scope, and migration step 2's record of the schedule.
**Status note (2026-12-08):** the fragment index that migration step 2 lists as landed (PR #2656) was reverted automatically on 2026-12-04, 26 minutes after it merged (commit `2e5f190c0`): it kept its index in SQLite, which ADR-174 does not allow at runtime, and the runtime-SQLite guard failed on main. The folded-source echo fix shipped in the same PR was reverted with it. Sync stays correct: a run with no changes still stops at its fingerprint check before reading the ledger (D7a item 1). A run with a changed file loads every fragment to check for echoes, so D7a item 2 is not met until an index stored in Postgres lands.
**Related:** ADR-057 (connector as a top-level primitive), ADR-068 (connector detection), ADR-074 (registry fabric), ADR-110 (connector identity profiles), ADR-171 (every external system is an optional, additive connector), ADR-220 (a storage provider is a connector type built by factory from configuration), ADR-238 (every connector is set up the same way), ADR-240 (a video source is a connector with a kind), ADR-087, ADR-088 and ADR-092 (cross-harness memory), ADR-056 (skill as function), `docs/prds/prd-connections.md`, `docs/specs/spec-connections.md`.

## Context

Axiom talks to external systems through four models that grew separately. ADR-057 named the problem and deferred it ("a future ADR consolidates"). That ADR is this one.

| Layer | Where | Owns |
|---|---|---|
| Connector extension | `extensions/builtins/connector/` (ADR-057, ADR-068) | `axi connector add / status / reconnect / reload / roles`, the status store, the setup wizard, bus events, the four-state `detect()`, typed provider interfaces (storage, tunnel, channel) |
| Legacy connections | `infra/connections.py`, `extensions/builtins/connect/` (`axi connect <name>`) | `Connection` and `ConnectionRegistry`, credential resolution (environment, settings, a 0600 file), health checks, the `axi status` section |
| Registry fabric | `infra/connector_fabric.py` (ADR-074) | `ConnectorDescriptor` and `SetupSpec` (the catalog and its setup copy), `ConnectionInstance`, `ConnectionStatus`, and the `connector.list / show / install / enable` verbs, which live in the `connect` extension |
| Manifest declaration | `ConnectionDef` in `extensions/contracts.py`, `[[connections]]` in `axiom-extension.toml` | What an extension says it needs |

Each has its own status vocabulary (`ConnectorState`, `ConnectionStatus`, `HealthStatus`), its own setup path and its own credential handling. Two CLI nouns (`axi connect`, `axi connector`) reach overlapping behaviour. Per-extension variants add more (`ConnectorSpec`, `ConnectorConfig`, `ConnectorReadiness`).

Two pieces of new work make this cost real now:

1. **Background memory sync** (ADR-087 D2, ADR-092) connects Axiom to the memory stores of Claude Code, Codex, Gemini CLI and the rules files of Cursor, Cline, Continue and Roo. A first implementation (PR #2652) wrote its own installer, status words and setup step, because no single model was there to join. It was returned to draft for that reason, and closed once the runner landed.
2. **Keystores.** The vault will integrate with the Mac keychain, 1Password and similar. That is the same shape: one canonical store in Axiom and external stores with their own formats and access rules.

Three decisions already point one way. ADR-220 makes a storage provider "a connector type built by factory from configuration", ADR-240 makes a video source "a connector with a kind", and ADR-238 says every connector is set up the same way. A kind under one connector primitive is the established direction; it is only unfinished.

## Decision

### D1. One noun, two words, one CLI

A **connector** is a kind of thing Axiom can connect to (a catalog entry). A **connection** is one configured, authenticated instance of a connector. Nothing else is called a connector or a connection in new code. `axi connector` is the canonical noun (ADR-057 is Accepted). `axi connect` stays as a permanent short alias for the guided setup verb (`axi connector add`) because people type it, and it forwards without logic of its own. `axi connector list / show / enable` replace the fabric verbs now in `connect`.

### D2. The `connector` extension is the one home

The registry, lifecycle, status store, setup wizard and events live in `extensions/builtins/connector/`. The other three layers map into it and keep their data formats where those are good:

| Today | Becomes |
|---|---|
| `ConnectorDescriptor` and `SetupSpec` (fabric) | The single catalog entry and the setup copy the wizard renders. Kept as the data format. |
| `ConnectionDef` (`[[connections]]` in a manifest) | Still valid input. Discovery compiles it to a `ConnectorDescriptor`, so there is one declaration and two ways to write it, never two registries. |
| `ConnectionInstance` (fabric) | The connection record. It gains `credential_type = none` (below). |
| `Connection` and `ConnectionRegistry` (`infra/connections.py`) | Reduced to the credential-resolution and health-probe helpers the connector extension calls. Its registry stops being a second source of truth. |
| `ConnectionStatus`, `HealthStatus` | Retired as vocabularies. See D3. |

### D3. One status vocabulary: ADR-068's four states

A connector or connection is `CONFIGURED`, `PARTIAL`, `BROKEN` or `ABSENT`, from `detect()`, with a one-line next action and the `SetupSpec` remedy for the error. `ConnectionStatus` maps in: pending to `PARTIAL`, active to `CONFIGURED`, error to `BROKEN`, revoked to `ABSENT`. A connection that has a schedule adds two facts beside the state, never a new state: the time of the last completed run and the age at which a run counts as overdue. A run that is overdue reports `BROKEN` with that reason. Every surface (`axi connector status`, `axi status`, the setup wizard, KEEL) reads this one vocabulary.

### D4. A connection may need no credential

The fabric's `ConnectionInstance` requires a `secret_ref`. The legacy `ConnectionDef` already allows `credential_type = "none"`. The unified record allows it too, with an `auth_mode` of `local` for a store on this machine that needs no credential (for example a tool's memory folder). A connection that does have a credential keeps `secret_ref`, and a missing one is still an error. Nothing weakens for credentialed connections.

### D5. Credentials resolve through the vault, never a file copy

A new connection never writes a credential file. It stores a `secret_ref` and resolves the value through the vault (`axi vault`, KEEP), so rotation, audit and exposure handling apply (repository invariant on secrets). The environment variable source stays supported for CI and containers. The resolution chain in `infra/connections.py` (environment, settings, file) keeps its file step as a read-only migration path; `store_credential` stops being called by new code and is removed once nothing writes there.

### D6. Kinds: one provider interface per type of connector

Each connector kind has a provider interface that its connectors implement; the connector extension discovers providers by kind and builds them from configuration (ADR-220). Storage, tunnel and channel kinds exist. This ADR adds two:

- **`memory-store`**: a tool's memory or rules files. Providers: Claude Code, Codex, Gemini CLI, AGENTS.md, Goose, Hermes, Letta, and the rules files of Cursor, Cline, Continue and Roo. These are today's absorb adapters (`memory/absorb/`), which already return candidates with a source coordinate and content hash. They become `memory-store` providers without a rewrite.
- **`keystore`**: an external secret store (the Mac keychain, 1Password, and so on). Policy in D8.

A provider declares `capabilities` (read, write, watch, scopes) and a `health()`. Nothing else in the platform learns a vendor name.

### D7. Sync is a facet of a connection, run by one generic runner

A connection of a sync-capable kind may carry a **sync facet**: a direction (inbound, outbound or both), a cadence and a scope. One runner in the connector extension executes every sync facet:

- **Run once per connection**, isolated: one failing connection never stops the others; the outcome is recorded in the existing status store (ADR-057), which is what `detect()` reads.
- **Change detection** from the P4 `ChangeDetector` (ADR-092), so a repeat run touches only what changed. A full re-scan each cadence is not acceptable (D7a).
- **Echo suppression and conflict handling** from the P4 engine and the P2 queue: a memory already present is skipped, an exact or near duplicate collapses, a changed source is kept as both versions and queued as a conflict, and source stores are never written.
- **Scheduling** on the platform scheduler (PULSE), as a hosted schedule the connector extension declares; the install's one background service runs the scheduler on every platform. Amended 2026-12-07 while this decision was still Proposed: the first design installed one operating-system job per sync (a launch agent, a systemd timer, a cron line or a Windows task), and each was one more login item and, on macOS, one more "background items" notice. An install that still has that job loses it on the first scheduled run, which is itself the proof the scheduler is running. No connector writes its own plist, timer or task.
- **Supervision** by the connection's own status: a sync that misses three intervals is reported `BROKEN` with the time of its last good run (D3), and `axi connector sync status` shows it. With the hosted schedule there is no operating-system unit for KEEL's unit inventory to watch, so no per-connector "binary missing" check exists or is added.
- **Single flight** by an operating-system file lock per connection, so a scheduled run, a login run and a manual run cannot overlap on one machine. The PULSE `LeaseManager` would also cover several nodes, but it is an in-memory stub today and does not guard separate processes; the runner moves to it when it does.

A connector adds no scheduler, lock, status file or installer of its own.

### D7a. Sync cost follows the change, not the ledger, and it degrades instead of failing

Measured 2026-12-04: a first absorb of 1,271 memory files into a ledger of 25,238 fragments ran for more than 40 minutes, because the near-duplicate check (`DedupEngine.write_time_check`) compares each new memory with every live fragment of the principal, deserializing and tokenizing each one. Cost per memory grows with the ledger, so a sync that was fine on day one slows down for good. Every re-run also builds its echo index (`_origin_index`) by loading every fragment. The runner must therefore meet these requirements, each with a test:

1. **A run with no changes reads no ledger rows.** Each source keeps a small manifest (source reference, modification time, content hash). The change detector compares the source with the manifest and stops there. Test: a no-change run over a synthetic ledger of 100,000 fragments finishes in under one second and makes zero ledger reads.
2. **A changed file costs the same at any ledger size.** The echo check is an indexed lookup by origin key, never a load of every fragment. The near-duplicate check finds neighbors through a persisted, incrementally maintained index on the blocking tokens (ADR-087 open question "SQL pre-filters"), not a scan. Test: the time to import one changed file at 1,000 and at 100,000 fragments differs by less than a small constant factor.
3. **A bulk first import is cheap first, thorough later.** The first absorb lands candidates with the exact-hash check only (an indexed lookup) and queues near-duplicate matching as a background pass (the reversible recluster of ADR-087 D3). Correctness is unchanged because near-duplicate merges were already reversible; only the timing moves.
4. **Every run has a budget and a backlog.** A run has a wall-clock budget and stops at a safe point when it is spent. Unfinished work carries over to the next run through a cursor, so a large backlog never monopolizes the machine. A run that is behind reports its backlog count while the connection stays `CONFIGURED`; only a run that is overdue reports `BROKEN` (D3). The job runs at background priority.
5. **Idle sources back off.** When nothing changed for several runs, the interval for that source lengthens up to a ceiling and snaps back on the next change. A file-watch event may replace polling where the platform offers one.
6. **A failure is contained and backs off.** One source failing never stops the others (D7). A source that fails repeatedly backs off exponentially and stops retrying until the next scheduled window, so a broken store cannot cause a retry storm.
7. **Loss of a dependency lowers quality, never availability.** If the embedder or the near-duplicate index is unavailable, candidates land by exact hash and are queued for matching later. If the ledger is briefly unavailable, the run records that it was skipped and the next run proceeds. Sync never writes to a source store, so a crash at any point leaves sources untouched.
8. **The runner reports its own cost.** Each run records duration, files seen, files changed, time spent in matching and backlog, so a slowdown is visible in `axi connector status` before a person notices it.

### D8. Keystore policy (accepted by the owner, 2026-12-04)

Secrets differ from memory, so the `keystore` kind has stricter rules that the runner enforces:

1. **Reference, not copy, by default.** Axiom holds a pointer to the external item and fetches the value on use. Importing a value into the Axiom vault is an explicit, per-item choice.
2. **Read-only in the first release.** Writing from Axiom into a keystore is a separate decision.
3. **Every read is audited** through the vault's audit trail, with the connector and item named and never the value.
4. **Secrets never enter the memory recall corpus** (ADR-088: the vault is excluded by construction). A keystore connection is not a `memory-store`.
5. **A keystore provider with no declared policy is refused** by the runner.

### D9. One setup experience

The setup wizard and `axi connector add` render the same `SetupSpec` through the same wizard (ADR-238). The wizard's connection step lists every available connector by kind with its `detect()` state, offers the safe ones first, and says plainly what is read and what is never changed. A read-only connector that needs no credential is offered on by default. One that needs a credential or can write is offered, never preselected. Upgrade repair is one verb: re-running `axi connector add <name>` rebinds a connection to the current install.

### D10. A guard keeps it one universe

A test fails when a new class named `Connection*` or `Connector*` is defined under `src/axiom/` outside the consolidated modules (`extensions/builtins/connector/`, `infra/connector_fabric.py`, `infra/connections.py` and `extensions/contracts.py`), using the debt-list pattern of the domain-naming guard: every existing offender is named, the list only shrinks, and a file already clean fails the guard until its line is deleted. An exception class (one that subclasses an exception, such as `ConnectorNotFound`) is out of scope: an error named for what it concerns is not a second model. On 2026-12-07 nine classes outside those modules would start the list, among them `ConnectorReadiness`, `ConnectorConfig` and a second `ConnectorRegistry`.

## Migration

Each step ships end to end with its deletions, test first, and changes no behaviour a person relies on until its own step says so.

1. **Mappings, no behaviour change.** `credential_type = none` and `auth_mode = local` on the instance; `ConnectionDef` compiles to a descriptor; `ConnectionStatus` derives from `detect()`; the guard from D10 lands with its debt list.
2. **The generic sync runner and the `memory-store` kind.** Claude Code, Codex and Gemini CLI first, then the four rules-file tools. This replaces PR #2652's installer, status words and setup phase; the work it contains (run isolation, status words) moves into the runner. PR #2652 was closed when the runner landed.

   *Landed (2026-12-04):* the runner with isolation, per-connection state, a time budget, back-off and a single-flight lock, and `axi connector sync run | status | enable | disable` (PR #2663); a setup step that offers sync on by default and a `--dry-run` that writes nothing (PR #2663); the schedule, first as one operating-system job per sync through the `SchedulerBackend` (PR #2663) and then as a hosted schedule on PULSE (commit `d8821cf65`, see D7); the fragment index that makes a no-change run cheap (PR #2656); and the connection recording the person's account so already-imported sources are recognised (PR #2668). The first run on the owner's ledger recognised 1,271 of 1,277 sources as already imported and imported 6.

   *Still open in this step:* the four rules-file tools, which join once a project folder is named and need project-root discovery; a Gemini CLI fingerprint; importing exact-hash sources in bulk before the near-duplicate check; and idle back-off.
3. **CLI consolidation.** `connector list / show / enable` move out of `connect`; `axi connect` becomes the alias; `axi status` reads the one vocabulary.
4. **The `keystore` kind**, Mac keychain read-only first, then 1Password, under the accepted D8 policy.
5. **Retire the legacy paths.** The file credential write, the second registry, and the duplicate status page.

## Consequences

- One place to learn, test and fix how Axiom reaches anything outside it, and one setup and status experience for every connector (ADR-238's promise, finished).
- Background memory sync and keystores add providers, not infrastructure. A third kind (a calendar, a ticket system) costs a provider interface and an adapter.
- The sync work already done is reused, not discarded: the adapters become providers, and the run isolation and status words move into the runner.
- Cost: touching the credential path used by the LLM gateway and embeddings (D5) needs a careful, tested migration, and a read-only file fallback stays until nothing depends on it.
- Cost: two CLI nouns remain for a while as aliases.
- Risk: retiring `ConnectionStatus` and `HealthStatus` changes values that dashboards or tests may read. Step 1 maps them and finds the readers before anything is removed.

## Not decided here

- Keystore write-back, and whether an imported secret may be refreshed from its source on a schedule (D8).
- A hosted catalog of third-party connectors and their trust tiers (the fabric's later phases).
- Whether outbound memory write-back (ADR-087 D6) becomes an `outbound` sync facet on the same connections or stays a separate cadence.
- The product requirements for the unified setup experience: those belong in `docs/prds/prd-connections.md`, which a follow-up amends from this decision.
