# Terminology Ledger

**Status:** Living. Founder direction 2026-09-24: minimize lingo;
force-introduce a term only where the introduction pays; standardize
on well-known proof-theory vocabulary where it is BOTH standard and
plain. Enforcement: the can-fail check below.

## The three tiers

Every surface-visible term is classified. A term not in this ledger
that appears on an operator-facing surface is a defect.

**PLAIN** (no introduction needed; the word means what it says):
claim · evidence · verified · unproven · stale · contradicted ·
counterexample · case · window · hold · approve · focus · owner ·
blast radius (borderline; vivid enough to pass) · trust change
(surface form of trust delta) · Ask · Auto · on the record · signed by ·
co-signed · read back · confirm / correct / cancel · supplement · observation · reading · statement · event (ADR-265: an
observation is a reading, a statement or an event; see Retired terms, `signal`).

**INTRODUCED-ONCE** (deliberately forced; the one-sentence
introduction is part of the term and appears at first contact,
in the legend, never per-row):
- **receipts** — brand/campaign register only. Introduction: "proof
  that it actually happened — the platform keeps the receipts."
- **axioms** — the declared trust anchors (keys, floors, pins).
  Introduction: "everything is proven except your axioms — and your
  axioms are declared."
- **proof-carrying** — whitepaper/architecture register. Work and
  answers ship with checkable evidence; checking is cheap, finding
  is expensive.
- **sound, not complete** — the guarantee, stated in the field's
  words: we never call verified what we didn't check; we willingly
  leave true things unproven.

- **surrogate** — "a fast stand-in for a slower model."
- **digital model, digital shadow, digital twin** — "how tightly it is tied
  to the real system: by hand, automatic one way, automatic both ways."
- **context of use** — "the job this model is trusted to do."
Full vocabulary and sources: [twin-concepts](../reference/twin-concepts.md).

**INTERNAL-ONLY** (code, specs, ADRs; never on a tenant surface):
seat (surface: the seat's own name, or "decision role") ·
calibration receipt (surface: the sentence — "said 90%, was right
84%") · courier · oversight item · TypedDecisionReceipt · witness
(API name for an evidence object) · conjecture (docs flavor for
UNPROVEN) · resolver/docket (borderline: docket may graduate to
introduced-once if dogfood shows it lands) · raci (surface: the
Ask/Auto dial and the window) · floor (surface: "some things always
Ask — that's a site rule") · ceiling (surface: "Auto must be
earned") · graduation (surface: "a proven track record") · shadow
record (surface: "supervised runs that went well") · calibration
miss (surface: "Auto starts getting things wrong") · demotion
(surface: "take it off Auto" / "switch it back to Ask") · serving
face (surface: "data service") · attestation (surface: "signed by …",
or the book's own entry noun) · signing grant (never surfaced) · assurance level (surface: "sign in again
to sign").

## The autonomy dial (founder ruling 2026-09-24)

A surface offers exactly TWO autonomy settings: **Ask** and **Auto**.
The safety net is never a third option — the gate class attaches it
to Auto (undoable → runs now with Undo; consequential → runs after a
notice, hold anytime; irreversible → never Auto). Per-instance lines
stay concrete and use "auto-runs" ("auto-runs at 09:00 unless
held" — never "acts 09:00", never "act with a window"). The
promotion prompt is one sentence with the evidence in it ("Approved
5/5, no reversals — switch to Auto?") and both answers go on the
record.

## The tenant vocabulary token

The evidence-noun is tenant-configurable like the accent color
(one-UI-infra): platform default **evidence** (brand register:
receipts); a regulated/nuclear tenant renders **objective evidence /
records** (its auditors' native NQA vocabulary); an agronomy tenant
renders **proof**. Statuses and glyphs never vary — vocabulary skins,
verdicts don't.

## Standard-terminology adoptions (proof theory / verifier framing)

- CONTRADICTED evidence is labeled a **counterexample** everywhere.
- **witness** is the canonical API/spec name for an evidence object.
- **proof-carrying** names the doctrine; **soundness over
  completeness** names the guarantee; "proof" itself is NEVER used
  for empirical verification in technical writing (evidence-checking
  is not deduction; "verified" and "witness" don't overclaim).
- The docket terminator MAY render as ∎ (the end-of-proof tombstone)
  with "that's everything" as its accessible label.

## The ship (house figure, 2026-10-31)

[the-ship.md](the-ship.md) is the figure for a deployed node and its agents.
Its words enter the ledger like any other; commands keep plain names.

**PLAIN:** buoy (a node fitted only to measure and send: an edge node
with a collector and a sender and nothing else, whatever its size) · drift (configuration that has moved
off its tracked source or disagrees with itself) · soundings (vitals:
disk, memory, GPU, temperatures) · sea trials (the rehearsals before a
live change; surface form of "rehearsal" where a partner is listening).

**INTRODUCED-ONCE:**
- **continuous survey** — the ConCert register. Introduction: "surveyed
  continuously and certified through a date, the way a classification
  society keeps a ship in class, instead of audited once a year."

**Never surfaced:** the crew table's one-liners (officer of the watch,
shipwright, strongroom …) are persona and explanation text, not UI
labels. An agent is addressed by its name.

## The acquisition path (2026-11-26, proposed)

The owner locked one word per concept for the path from an instrument to the home
(ADR-256, ADR-275, ADR-265 and ADR-255, each amended 2026-11-26; definitions in
[glossary-axiom.toml](../reference/glossary-axiom.toml)). The path reads:
instrument, read by another instrument or by a collector on an edge node, into a
journal; a sender sends the journal to the intake at the home.

**PLAIN:** instrument (the physical measuring thing, and its declaration on a node) ·
sensor (the transducer inside or behind an instrument, only where it matters) ·
channel · reading (one channel's value at one time) · record (every channel of one
instrument at one time) · row (only when talking about a table) · feed · collector ·
sender · home · edge node · deposit · emulator · add · check · verify · start · stop ·
status · events · diagnose · install · uninstall · remove · quality (`good`, `suspect`,
`bad`, `saturated`, `stale`).

**INTRODUCED-ONCE:**
- **reader** — "how the node reads one instrument" (`rtsp`, `tcp_struct`).
- **instrument kind** — "what an instrument yields: frames or readings." Always in full.
- **channel map** — "the site's file that says what each channel is, with its unit."
- **journal** — "the node's own store, written first, that nothing is lost from." Say
  **instrument journal** wherever the node journal (ADR-163) could be meant, and
  **event journal** for an instrument's events.
- **intake** — "where a home receives what is sent to it." A **public intake** is "a
  public node that only receives, and holds what it receives for the home to fetch."
- **enroll** — "ask the home to accept a feed; the home decides."
- **emitter** — "a partner's own program that sends records." Never our collector.
- **source class** — "what kind of knowledge a value is: measured, estimated, derived,
  predicted, simulated, stated or interpreted." `simulated` is the result of a simulation,
  a physics-based computational model executed on declared input; stand-in data (an
  emulator's output, synthetic test data, a self test) is also `simulated`, marked by `basis`.
  `predicted` is a data-driven model's output; a simulation run is never `predicted`. A replay keeps the class of what it
  replays; a trigger's event is `derived` (ADR-265 and ADR-200 amendments).
- **basis** — "how a value arrived: live, replay, emulated or self test." Never a second
  class list; the value names are set with the code.
- **provenance line** — "the row under a chart's title naming the site, feed and channel,
  the source class, the resolution and how well the values are known."
- **reconcile** — "compare what was sent with what landed."
- **continuity** — "whether a new feed continues a series the home already holds."

**Internal-only on this path** (listed apart from the INTERNAL-ONLY tier above, which the
can-fail check reads as its list):
a journal's cursor (surface: the count it moves, such as "sent") · consolidator · the DAQ
envelope (`SignalEnvelope`) · capture supervisor · the class names `DAQJournal`,
`DAQTransmitter`, `IngestSink`, `Forwarder`, `SourceKind` and their modules (surface:
journal, sender, intake, reader). Class and module names may stay; the rename is in what
people read.

**Always qualified, never bare**, because each has a settled meaning elsewhere:
**lane** (realtime lane, deposit lane, dev lane) · **run** (a test run, an agent run; see
the glossary's `run`) · **relay** (a hardware relay, or the **relay topology** of ADR-255 A5;
our software that sends is a sender, and the node that only receives is a public intake) · **kind** (instrument kind, connector
kind) · **source** (only in `source_class`; never a bare heading or flag).

## Retired terms

A word this ledger has ruled against, with what replaced it and when. Kept
because the next person to meet the old word in an old branch, a saved link or
a partner's config needs to know it is not a second thing.

**`stream` -> `feed`** (2026-09-28). A group of channels from one producer is
a **feed**. The store's column said `stream` and every surface said "feed",
which is the exact defect this ledger exists to catch: one thing with two
names, each authoritative in its own layer.

`stream` keeps its other, unrelated meaning — an HTTP response, a token
stream, an event stream — so the rename was done by SENSE and never by
substitution.

Where the old word still appears, and for how long:

| | | |
|---|---|---|
| the database column | renamed outright, no synonym | code we own; a loud failure at the next query beats a name that lives forever |
| the `?stream=` query parameter | read for one release | a saved link is somebody's artefact |
| a provider's `daq.toml` key | read, with a named warning and the fix | a config file on a partner's machine is theirs |
| an applied SQL migration | untouched, forever | a migration records what RAN |

**`signal` -> observation, reading, statement, event** (2026-11-18, ADR-265 D9).
"Signal" named three unrelated things, so it named none of them:

- a row of `silver.signals` / `gold.signals` is a **reading**: the quantified value
  an instrument or model produced (in instrumentation a signal is the sensor's raw
  output, which is not what the tier holds);
- what the `signals` extension extracted from a meeting, a memo or a diff is a
  **statement** (or, when it started, ended or occurred, an **event**); the
  extension becomes `observations`, its noun `observation`;
- a log record forwarded to the bus, and a CI-health waste measure, are named for
  what they are (a log-to-bus forwarder; a waste indicator).

**observation** is the umbrella: one thing the system learned about the world
(W3C/OGC SOSA's term), carried by `axiom.observation`. The agent SCAN keeps its
name: an agent's name is a persona, not a term.

The operating system's signal (`signal.SIGTERM`, a signal handler) is a different
word and stays. The rename is by sense, never by substitution.

Where the old word still appears, and for how long:

| | | |
|---|---|---|
| `silver.signals`, `gold.signals` | the new `readings` tables first, the old names kept as views for one release | every reader moves before the old name goes |
| the `signals` extension, noun `signal`, `axiom_signals__*` tools | a deprecated alias for one release that prints the new name | a script or a saved prompt is somebody's artefact |
| code and prose elsewhere | may only shrink: `tests/test_signal_is_retired.py` keeps a per-file count | the word must not spread while the renames land |
| an applied SQL migration | untouched, forever | a migration records what RAN |

**The acquisition path** (2026-11-26, proposed; ADR-256, ADR-275, ADR-265 and
ADR-255, each amended that day). The path had about 160 words for about 25
concepts. Each retirement below is by SENSE and never by substitution: the old
word keeps every unrelated meaning it has, and only the sense named here moves.

| Old word, in this sense | Now | Notes |
|---|---|---|
| provider, signal provider, source kind: how a node reads one instrument | **reader** | Flag `--reader`; `--kind` on `add` is an alias for one release. Secrets, storage, model and status providers are other senses and stay. The data platform's connector registry (`SourceKindProvider`: `box`, `push`, `edge`) is not a reader and keeps its name. |
| transmitter, forwarder, pusher, in operator text | **sender** | `DAQTransmitter`, `Forwarder` and their modules keep their names. |
| ingest face, face, front door, push gateway, ingest point | **intake** | `/ingest/rows` is unchanged. `face_url` stays readable. |
| ingest edge | **public intake** | ADR-177's title, `ingest_sink/edge.py` and `deploy/ingest-edge/` keep the old words. "Edge" now names only the sending node. |
| frame (outside video), instant, sample: every channel of one instrument at one time | **record** | Video keeps "frame" for a picture. `Instant` and `Sample` as class names may stay. "Sample" for a sampled subset (`data sample`) and a sample file is another sense and stays. |
| sample, value, point: one channel's value at one time | **reading** | Counts are always in readings. |
| spool, outbox, event ledger, ledger (of events): a node's durable store | **journal**; **event journal** for events | Say **instrument journal** wherever ADR-163's node journal could be meant. `ledger.py`, `EventLedger` and the folder names stay. The terminology ledger, the dedup ledger and `GateLedger` are other senses. |
| source, bare | the word for what is meant | Video's "source" is an **instrument**; `[connector.params.source]` holds the **reader**'s settings; the connector name in a POST body is the **connector**. Only `source_class` keeps the word. |
| lane, run, relay, kind, bare | always qualified | realtime lane, deposit lane, dev lane; test run, agent run; a hardware relay, the relay topology; instrument kind. |
| `simulated`, for a replay; `predicted`, for a simulation run | a replay keeps the class of what it replays, marked by `basis`; a simulation run is **`simulated`**, about the real system or not | ADR-200 as amended: `simulated` is the result of a simulation (a physics-based computational model executed on declared input); `predicted` is only a data-driven model's output. The run's inputs and their revision, and the library with its version, are recorded in the value's `derivation`, never as its model. Rows already stored are not relabelled here. |
| source line: the row under a chart's title that says where its values came from | **provenance line** | "Source" is never bare. Other senses of "line" are unaffected. |
| `uncertain`, `ok` (quality) | ADR-132's list | `good`, `suspect`, `bad`, `saturated`, `stale`. The acquisition core still writes `uncertain`: debt, not changed here. |

Where the old word still appears, and for how long:

| | | |
|---|---|---|
| a command form stored on machines we do not control (a service unit, a scheduled task, a chart) | kept until node heartbeats show no enrolled node has used it for 90 days; one line at start, never per call | ADR-256 amendment A6: a stored form is somebody's artefact, and a version number says nothing about whether it is still used |
| a flag or form a person types (`--kind`) | an alias for one release that names the new form | as `stream` and `signal` above |
| feed ids, `schema_ref`s, connector names, site ids, key principals, journal folders, node names | never renamed | they key stored data; renaming one strands it or loads it twice |
| class and module names | may stay | the rename is in what people read |
| documents and examples | change at once | |

## Enforcement (the can-fail check)

A test walks operator-facing strings (surface copy maps, CLI output,
brief renderer, microcopy/actions files) and fails on any
INTERNAL-ONLY term; introduced-once terms must co-occur with their
introduction at first use or in the legend. Same pattern as the
branding and microcopy guards; the ledger file is the allowlist the
test reads, so adding a term IS the review.
