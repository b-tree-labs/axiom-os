# ADR-256: An instrument quantifies what a sensor gives; `instrument` is the command noun, and kinds register under it

**Status:** Accepted (2026-11-26), by the owner's approval of this PR; proposed 2026-11-11, and built and in use before then. · **Amendment proposed** (2026-11-26): an instrument is the physical measuring thing, the noun takes the verbs every kind shares and owns its whole verb set, "reader" replaces "source kind", and a form stored on other people's machines is kept on evidence, not to a version. D1, D2 and D4 are revised; D3, D5 and D6 stand. See [Amendment (2026-11-26)](#amendment-2026-11-26-an-instrument-is-the-measuring-thing-and-the-noun-takes-the-shared-verbs).
**Related:** [ADR-056](adr-056-skill-as-function.md) (skills as functions; departed from in D5),
[ADR-243](adr-243-people-see-a-log-code-keeps-logbook-and-log-is-the-cli-noun.md) (one noun, a registered word in the second position, skill names unchanged: the pattern reused here),
[ADR-240](adr-240-a-video-source-is-a-connector-with-a-kind-and-a-trigger-is-a-registered-contract.md) (video, the first kind),
ADR-023-A1 (portfolio gate on discovered code), ADR-110 §1 (one registry mechanism),
[ADR-164](adr-164-a-node-declares-its-functions.md) (node functions),
[ADR-047](adr-047-availability-aware-cli-dispatcher.md) (availability gate),
[ADR-106](adr-106-push-ingest-gateway.md) and [spec-signal-ingest-and-producer](../specs/spec-signal-ingest-and-producer.md) (the scalar data path),
[prd-instrument](../prds/prd-instrument.md), [spec-instrument](../specs/spec-instrument.md)

## Context

A node takes things in from the physical world: frames from a camera today, readings
from a probe or a meter later. Each of those would otherwise arrive with a command noun
of its own (`axi video`, then the next one), and an operator would have to know which
noun holds which thing. The code owner asked for one noun, `instrument`, for all of it,
with video as the first.

Nothing has shipped under `axi video`; the video extension is on branches. A noun that
ships has to be renamed with a deprecation period (ADR-243 D6), so the decision is cheap
now and expensive after the first release.

Four facts about the platform shape the decision:

- **A noun has one owner, and the first one found wins.** Discovery keeps the first
  extension that provides a noun and skips the rest, and installed packages are searched
  before Axiom's builtins (`extensions/discovery.py`). A consumer package that provided
  `instrument` would hide Axiom's, every kind with it, with no error.
  `tests/extensions/test_cli_noun_collisions.py` only sees Axiom's own builtins. ADR-243 D5
  met the same problem for `log` and decided that a product does not override the noun.
- **Skill tooling reads the namespace as the text before the first dot.**
  `skills_emit._short_name` and `skill_dispatch.capability_namespace` both split there, so
  a three-part name such as `instrument.video.add` has the leaf `video.add` and the
  namespace `instrument` for every kind. ADR-056 says the namespace is the providing
  extension's noun, but six manifest-declared skill namespaces already name no noun, and
  ADR-243 D1 keeps `attest.*` under the noun `log`.
- **The command-path-to-skill join assumes two words.** `cli/command_space.py` turns
  `data show` into `data.show`, which is how Tab completion, `explore` and the `next:`
  lines learn a verb's skill and risk. It cannot work when the second word is a
  registered name; ADR-243 proposed an exported map for that case.
- **The data paths differ by what is produced.** Frames go over a lossy, in-process bus
  to triggers (ADR-240). Scalar readings are journaled and sent to an ingest face, and
  must not be lost (`data_platform/daq`, ADR-106). One abstraction over both would be
  wrong for both.

## Decision

**`instrument` is the command noun for everything a node quantifies from its sensors.
One thin extension owns the noun and a registry of instrument kinds; each kind
registers through the gate and never claims the noun.**

### D1: The words

- A **sensor** is the physical device: a camera, a temperature probe, a power meter. It
  produces a raw output and knows nothing about the node.
- An **instrument** is the part on the node that turns a sensor's output into
  quantified data: a video frame, a reading with a unit. One declared instance is one
  instrument (the video source `cam-1` is an instrument of kind `video`; the camera
  behind it is its sensor).
- An **instrument kind** is defined by what it quantifies into, not by the physical
  quantity. Video yields frames. A future scalar kind would yield readings with a unit,
  and temperature and power would be channels of that one kind, told apart by declared
  data rather than by code. The scalar kind's name and shape are not decided here.

### D2: One thin owner

The `instrument` extension owns the noun, the kind registry, and two verbs of its own:
`instrument list` (every instrument every kind reports, or with `--kinds` the registered
kinds) and `instrument status` (one summary per kind). It owns no capture, frames,
decoding, triggers, journal or connector kind. The noun carries node function `acquire`
(ADR-164) and the availability gate (ADR-047) for every kind under it.

### D3: Kinds register; they never claim the noun

A kind is declared by the manifest block `[[instrument_kinds]]` or the entry-point group
`axiom.instrument_kinds`. Both pass the portfolio gate (ADR-023-A1) before anything is
imported, as video triggers do (ADR-240 D3). Axiom's own kinds register the same way, so
a consumer's kind comes in through the same door as video. A kind name declared twice is
used by neither, and both origins are named. A product does not provide `instrument` as a
noun; it ships a kind.

### D4: The kind owns its verbs

`<cli> instrument <kind> <verb> ...` hands the rest of the command line to the kind's own
command entry, with the program name the person typed. The kind owns its verbs, flags,
output and exit code. `video` drops its `cmd` provider and registers kind `video`, so
`axi video add` becomes `axi instrument video add`.

### D5: Skill names follow the kind's extension

Video's skills stay `video.add`, `video.status` and so on, and their MCP tool names do
not change. This departs from ADR-056's "the registry namespaces skills under their
extension's noun" in the same way ADR-243 D1 does. The join from command path to skill
comes from a map the noun's module exports (`SKILL_FOR_VERB`, as ADR-243 proposed),
built from what each kind declares, and `command_space` reads it before it joins words.

### D6: Share the control surface, not the data path or the lifecycle

The kind contract assumes no frames, no bus, no triggers, no source kind and no
connector file. Claims, the boot unit and the diagnose ladder stay in `video` until a
second real kind exists; they are extracted from two examples, not one. `instrument`
measures nothing, so its uncertainty posture is `not-applicable`; each kind declares its
own.

### D7: Triggers and events belong to every instrument, not to video

A trigger watches what an instrument yields and emits events; that holds for every kind,
not only video. The event is one kind-neutral shape (the instrument it came from, the
trigger and its version, time, `started` / `ended` / `occurred`, a stable incident key,
a severity from the trigger's own configuration, a score and detail; never a recipient,
ADR-238 D2), and every kind's events go to one event ledger per node, read through one
`events` surface. What a trigger observes is the kind's own output (frames for video,
readings for a scalar kind), so the observing half of the contract is per kind, over the
shared event shape, and D6 still holds: the data paths stay separate. Trigger discovery
is gated the same way for every kind (ADR-023-A1). Video's `StreamTrigger`,
`TriggerEvent` and ledger (ADR-240 D3) are the first case; their event shape and ledger
are written so they can move under `instrument` without changing what a consumer's
trigger emits. The kind contract in D6 stays free of triggers: a kind offers them, the
noun does not require them.

## Options considered

- **Keep `axi video` and add `instrument` later.** The rename would then need forwarders
  and a deprecation period for every script and fix that names `axi video`. Rejected:
  nothing has shipped, so moving now costs edits only.
- **Fold video into the instrument extension (`instrument/video/`).** One extension, one
  manifest. Rejected: `ffmpeg`, the `video` extra and the capture service would sit on the
  umbrella, and Axiom's kind would reach the noun by a door a consumer's kind cannot use.
- **Nested nouns in the platform: a `cmd` provider declaring `noun = "instrument video"`.**
  The dispatcher, help, completion and both gates would then work per kind. Rejected for
  now: every noun-keyed surface changes (dispatch, help engine, completion index,
  vocabulary, collision guard, node functions) for one noun, while a registry under one
  noun is the shape ADR-243 already chose for `log`. If a third noun needs nesting, this
  is worth revisiting.
- **Three-part skill names (`instrument.video.add`).** Rejected: the tooling above reads
  `instrument` as every kind's namespace and `video.add` as the leaf, the MCP tool names
  change, and the command-path join still needs a map.
- **One data abstraction over frames and readings.** Rejected: frames are lossy and
  in-process, readings are journaled and must not be lost. Each kind keeps its own path.
- **Extract a shared lifecycle now.** Rejected: one example cannot show which parts are
  shared. The contract stays minimal until the second kind.
- **Triggers and events stay video's.** Simpler today. Rejected by the code owner: "did
  anything happen" is the same question for a reading crossing a threshold as for motion
  in a frame, and a second ledger and `events` verb per kind would split one record of
  what a node saw.

## Consequences

- Every fix string, skill precondition, document and test that names `axi video` moves to
  `axi instrument video` before the video extension merges (ADR-240, prd-video,
  spec-video).
- Platform work follows from D5 and from the second position being a registered name:
  `command_space` reads an exported verb-to-skill map (shared with ADR-243), the
  completion tree's fingerprint covers each kind's command module and the installed kinds,
  and chat's `/skills` shows a skill's command path from the annotated tree.
  spec-instrument lists each as an acceptance row.
- Per-kind gates do not exist: every kind runs under `acquire` and the noun's availability.
  A kind's own requirements (for video, `ffmpeg` and `numpy`) stay preconditions of its
  skills.
- The word "kind" now has three meanings on one command line: instrument kind (`video`),
  video source kind (`rtsp`) and connector kind (`video`). Help text names each in full.
- Existing documents use "instrument" for the physical emitter
  (prd-signal-ingest-and-producer, spec-signal-ingest-and-producer). Under D1 that is a
  sensor. Those documents are amended when the scalar kind is designed.
- A consumer layer's data-acquisition extension is expected to become a scalar kind under
  this noun later. Not now: this decision touches no repository but Axiom.
- Under D7, video's event shape and ledger must not assume a frame where they do not
  need one; a consumer's trigger written against ADR-240 keeps working when they move.
  Where the shared event type, ledger and `events` verb live, and the per-kind observing
  contract for readings, are designed with the second kind.
- Open, for the code owner: the scalar kind's name and shape, and whether it is the
  control surface of `data_platform/daq`; when the shared lifecycle is extracted.

## Amendment (2026-11-26): an instrument is the measuring thing, and the noun takes the shared verbs

Proposed on 2026-11-26. The owner has locked the vocabulary below; this section records it and
takes effect when he approves this text. Where this section and the decision above differ, this
section wins. It changes words and decisions only: the code follows in later changes, and nothing
here is built yet.

### Why

- **"Instrument" meant two things.** D1 made it the part on the node and called the physical device
  a sensor. Sites, their declarations and their staff use "instrument" for the physical measuring
  thing, and so did the documents D1 set out to correct. A site that declares a probe and a node that
  reads it were using one word for two objects.
- **The instrument kind is typed on every command, although every kind has the same verbs.** Video and
  readings each have `add`, `verify`, `start`, `stop`, `status`, `events`, `diagnose`, `install`,
  `uninstall` and a verb that removes an instrument (ADR-275 D1). An operator who wants to start an
  instrument has to know its kind first.
- **"Source kind" added a fourth meaning to "kind" and a third to "source"** on one command line
  (`add --kind <source kind>` beside `kind = "<connector kind>"`), and a product had no way to ship one:
  source kinds register in process only.
- **One instrument was described in several files**: the site's own declaration, the node's connector
  file, and settings copied between them by hand.

### A1. An instrument is the physical measuring thing (revises D1)

- An **instrument** is a physical measuring thing a site declares and, where a node reads it, its
  declaration on that node. One word covers both: the probe on the wall and the file that says how the
  node reads it.
- A **sensor** is the transducer inside an instrument or behind it. Say "sensor" only where the
  transducer itself matters: its calibration, its replacement, its failure.
- An instrument is read either by another instrument (a probe by the acquisition module it is wired
  to, the module by the system that polls it) or by the node. `instrument` lists and runs the
  instruments a node reads directly. An instrument whose job is to read other instruments is an
  acquisition system; "DAQ" is the everyday word for one.
- An **instrument kind** keeps D1's meaning: it is defined by what the instrument yields (frames,
  readings), not by the physical quantity. Write "instrument kind" in full, never a bare "kind".

D1's example now reads: the camera `cam-1` is an instrument of instrument kind `video`, and its
declaration on the node is the same instrument. The consequence that called older documents'
"instrument" a sensor is withdrawn: those documents used the word as this amendment does.

### A2. The noun takes the verbs every kind shares (revises D2 and D4)

- The noun gains the verbs every instrument kind has: `add`, `check`, `verify`, `start`, `stop`,
  `status`, `events`, `diagnose`, `install`, `uninstall` and `remove`, beside `list`.
  `<cli> instrument <verb> NAME` finds the instrument kind that owns `NAME` and hands the command to
  that kind's own entry, as D4 does today. `check` (the declaration is well formed; nothing is opened)
  is new to both kinds. `remove` stops an instrument and deletes its declaration; its journals stay.
- **`verify` keeps its name (decided 2026-11-30).** Help text and the glossary say "verify the
  instrument answers". It is not verification in the metrology sense (JCGM 200:2012, 2.44: evidence
  that an item meets specified requirements). The noun "verification" is reserved for model
  verification and is always qualified.
- The instrument kind is typed only for a verb one kind has alone, such as
  `<cli> instrument video align NAME`. For those, D4 stands, and `<cli> instrument <kind> <verb>`
  keeps working for every verb.
- **Instrument names are unique on a node across instrument kinds.** Both kinds already keep their
  declarations in one folder, `<state>/plinth/connectors/`, so this states what the files enforce.
- **`add` finds the instrument kind from the reader** (A3), because there is no instrument yet to look
  up. Reader names are therefore unique across instrument kinds. A reader name that two kinds register
  is used by neither, and both origins are named: D3's rule for kind names.
- The noun's reserved names (`list`, `status`, `help`) grow to every shared verb, so no instrument
  kind may be named after one.

**What does not change.** Skill and MCP tool names stay per kind (D5: `video.start`,
`readings.start`); the noun's verbs join to them through the verb-to-skill map, resolved for the named
instrument. The kind registry, its manifest block and entry-point group, and the portfolio gate stay
as D3 says. Each kind keeps its data path (D6). The noun keeps node function `acquire` and the
availability gate (D2).

### A3. "Reader" replaces "source kind"

- A **reader** is how a node reads one instrument: `rtsp` for a camera, `tcp_struct` for a console
  that sends fixed-size records. One word for both instrument kinds. It replaces "source kind" for
  video and for readings, and "provider" and "signal provider" in operator text. A reader yields what
  its instrument kind yields: frames or readings.
- The flag is `--reader`. `--kind` on `add` stays as an alias for one release, and says `--reader`
  when it is used. `list --kinds` keeps listing instrument kinds at the noun; the kinds' own listing of
  readers is renamed with the code.
- Class and module names may stay (`SourceKind`, `register_source_kind`, `VideoSource`,
  `ReadingsSource`, `sources/`). The rename is by sense in operator text, help and documents, never by
  substitution in code.

### A4. A product can ship a reader

Readers gain a registration point: an entry point and a manifest block, read through the portfolio
gate (ADR-023-A1) before anything is imported. It has the same shape as triggers
(`[[readings_triggers]]` and `axiom.readings_triggers`, ADR-275 D6). A product that brings a new way
to read an instrument of an existing kind ships a reader, not a kind. The group and block names are
set with the code.

### A5. One declaration file per instrument, in the site's repository

Each instrument a node reads is declared once, in one file kept in the site's repository, and
`<cli> instrument add NAME --from FILE` applies it on a node. The file names the instrument, its
instrument kind, its feed, its `schema_ref`, its channel map, and its reader with the reader's
settings. The node's connector file is written from it, not by hand. The file's format is set in
spec-instrument with the code.

### A6. A form stored on other people's machines is kept on evidence

- A command form stored on machines the maintainers do not control (a service unit, a scheduled task,
  a deployment chart) is kept until node heartbeats show that no enrolled node has used it for 90
  days. It is not removed at a version number, so no `*_REMOVED_IN` constant is set for it. Until then
  it prints one line when the process starts, never one per call, so a service's log stays readable.
  Documents and examples change at once.
- This narrows the one-release alias of ADR-265 D9 and the removal-version pattern of ADR-218 and
  ADR-243 D6, for stored forms only. A form a person types, such as `--kind` above, keeps the
  one-release alias.
- **Identifiers that key stored data are never renamed**: feed ids, `schema_ref`s, connector names,
  site ids, key principals, journal folders and node names. Renaming one strands data or loads it
  twice (`docs/conventions/names-for-sites-nodes-and-connectors.md`).

### A7. The noun owns its whole verb set, built in phases (revises D2)

The verbs in A2 are not all the noun has. The tree the owner locked also has, at the noun:

| Verb | What it does | For |
|---|---|---|
| `monitor [NAME]` | a live, read-only page on this machine | every instrument kind |
| `readers [READER]` | the readers this install has, and what each needs | every instrument kind |
| `inspect FILE [--stats]` | what a sample file is, and which reader would read it | every instrument kind |
| `add NAME --sample FILE --out DIR` | write a declaration (A5) from a sample, with no node; for a kind that yields readings, its channel map too | every instrument kind |
| `emulate NAME\|DECL` | serve what the real instrument serves, so the real reader reads it | every instrument kind |
| `preview NAME\|DECL` | the rows that would land, from a sample; nothing is sent | kinds that yield readings |
| `channels NAME [--set ...]` | what each channel means; refuses a unit the instrument contradicts | kinds that yield readings |
| `enroll NAME [--status]` | ask the home to accept the instrument's feed, and whether it has | kinds that yield readings |
| `continuity NAME` | whether the feed continues a series the home already holds | kinds that yield readings |
| `reconcile NAME` | what was sent against what landed, per channel | kinds that yield readings |

D3 says a product does not provide the noun, so a product cannot add a verb at it either; and none of
these verbs names a domain. So:

- **The `instrument` extension owns the noun's whole verb set:** A2's shared verbs and the verbs
  above. It builds them in phases: A2's verbs, `check`, `add --from` and the reader entry point first;
  the verbs above after them. Until a verb is built, the noun does not offer it.
- **A verb that only makes sense for an instrument kind that yields readings says so plainly.** Its
  help names that condition, and for an instrument of another kind it refuses and gives the reason,
  for example: "`cam-1` is of instrument kind `video`, which yields frames, not readings; `preview`
  shows the rows a readings instrument would land." It does not fail on a missing channel map or go
  quiet. An instrument kind states what it yields when it registers; the field is set with the code.
- **A product still adds behaviour only through instrument kinds, readers and triggers** (D3, A4,
  ADR-275 D6). A product whose own command does one of these jobs today registers readers, and its
  command passes the job on to the noun's verb once that verb is built.

**`events` at the noun supersedes ADR-275 D7's last sentence.** ADR-275 D7 kept each kind's events in
its own event journal, read by `<cli> instrument <kind> events`, and did not build one `instrument
events` read across every kind. ADR-275 declined a node-wide ledger because building one moves data on
running nodes for no reader that needs it. A2 makes that reader: an operator who names an instrument
without knowing its instrument kind. `<cli> instrument events NAME` finds the kind that owns `NAME` and
reads that instrument's event journal where the kind keeps it, so no data moves and no node-wide ledger
is built. D7's storage stands; only "is not built" is withdrawn.

### Consequences of the amendment

- Everything this amendment builds on for readings depends on the `readings` instrument kind (ADR-275)
  landing first; it is in review and not yet merged.
- An operator types `<cli> instrument start NAME` without knowing the instrument kind. Help, the
  terminology ledger and the glossary use instrument, sensor, reader, collector, sender, intake and
  home as defined there.
- `instrument` dispatches by name, so it reads each kind's instrument list before it hands over a
  command. A kind that cannot list its instruments cannot take a noun-level verb.
- Readers come in through the same gated door as triggers and kinds; nothing registers in process
  only.
- spec-instrument and prd-instrument gain the shared verbs, the verbs of A7, the reader registry and
  the declaration file as acceptance rows before any code changes.
- An instrument kind states what it yields when it registers, so the noun can refuse a verb with a
  reason (A7).
- Not decided here: how a shared verb given no name spans instrument kinds (`status`, `install`,
  `uninstall`, `events` with no name, `monitor` with no name): whether it reads each kind in turn and
  how it merges and orders what they return; whether the kinds' own `revoke` is renamed `remove`; what
  a node heartbeat must carry to show a stored form is unused.
