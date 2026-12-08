# ADR-20261207-1924: A derive stage runs after conform, from a change feed and a library of transforms

<!-- Filename: docs/adrs/adr-20261207-1924-a-derive-stage-runs-after-conform-from-a-change-feed-and-a-library-of-transforms.md -->

**Status:** Proposed (2026-12-07). Not accepted. Revised again 2026-12-07 on the owner's direction: a pass is started by the change feed, by a deposit landing in bronze and by the clock, not by conform finishing; a transform may read bronze; bronze nobody conformed is a finding (D4); kit transform code runs in the sandbox of ADR-20261207-1637 (D8). Revised 2026-12-07 while building: a transform carries state between chunks in place of a declared read margin (D4), and the watermark is kept beside the change feed, not on its records (D1, D3). The change feed, the watermark and the runner are built behind a flag that is off by default. The owner approved the direction in conversation on 2026-12-07 ("a conforming event library that could get increasingly powerful and reusable"; "a new formal kind of hook in the data pipeline").
**Extends:** [ADR-265](adr-265-everything-the-system-learns-is-an-observation-sensing-and-signals-are-two-families-of-one-path.md) (the path is capture, conform, correlate, derive, surface; this ADR gives the derive stage for readings its mechanism), [ADR-20261204-1902](adr-20261204-1902-timeline-events-are-an-axiom-primitive-and-a-domain-brings-only-config.md) (timeline events: this ADR is where a family's events come from).
**Related:** [ADR-206](adr-206-silver-identity-is-the-reading-and-a-rebuild-replaces-in-place.md) (a rebuild replaces in place), [ADR-200](adr-200-a-value-has-one-class-measured-predicted-estimated-or-simulated-and-its-feed-is-shown-with-it.md) (source class), [ADR-049](adr-049-data-platform-orchestration-boundary.md) (the data platform's boundary), [ADR-20261202-2349](adr-20261202-2349-history-compression-policy.md) (what a derived series must carry), [ADR-20261204-1923](adr-20261204-1923-event-families-are-registered-owned-scoped-and-retired-never-deleted.md) (the family registry).

## Context

ADR-265 names five stages and gives each one owner. Conform is built: a registry of normalizers, keyed by schema ref, turns each bronze deposit into silver readings. Derive, for readings, is not built as a stage. What exists instead is a set of one-off transforms, each with its own trigger, its own cursor, its own idea of which data to read and its own way to resume: a domain product's event backfill that scans a table day by day, monitor checks on timers, a freshness timer.

Three things showed the cost in one week:

- A site's live relay went silent and stayed silent for 19 days. The bridge logged it within minutes. No stage existed whose job was to turn "this feed stopped" into an event anyone would see.
- A domain product's event detection could only read one legacy table, which held the wrong history. Making it read the right data meant inventing a second ingestion path beside the one that already pulls those files into bronze. The owner refused that, rightly: "We already have bronze data ingestion. We should hook into the one we have."
- The source of a site's high-rate history is about to change twice (a file pull now, the silver history after a cutover, a collector relaying batches later). Anything that reads a specific source has to be rewritten each time.

The industry answer is settled, and it is the same in each case: derived products run downstream of the conformed layer, triggered by a record of what changed, with a completeness mark per source and state carried across batches (the lakehouse medallion with a change feed and watermarks; plant historians' event templates, where an event stays open until its end condition is met; reusable condition libraries over time series).

## Decision

Derive is a stage of the data platform with one mechanism. Conform records what it changed; a runner gives each registered transform the changed span of conformed readings; the transform's output replaces what it produced for that span before. Nothing in a transform knows where the readings came from.

### D1. A change feed: conform records what it changed

When conform commits a batch, it appends one **change record** per feed it touched: site, feed, source class, the time span of the readings changed, the deposits they came from, and the conform version. The record is written in the same transaction as the readings (or, for a feed not kept in silver, D2, when the deposit is accepted).

The feed is a durable, ordered record, not a callback. A transform that fails is behind, not lost; a new transform, or a new version of one, replays the feed from the start.

### D2. One reader for conformed readings, two places they can be

A transform asks for "the conformed readings of these channels over this span". The reader answers from wherever the feed's readings live:

- **the silver table**, when the feed is kept there;
- **the bronze deposits, through the feed's registered normalizer**, when it is not. These are the same rows silver would hold, by construction: the same normalizer over the same bytes.

Whether a feed is kept in silver is the feed's storage setting, and it can change (a high-rate history moved into silver later; a feed whose raw samples stay in bronze for good). The reader follows the setting. A transform's results do not change when it does, because event identity (D5) does not include where the readings were read.

### D3. A watermark, per feed

Each feed carries the instant up to which its data is known to be complete. A source that delivers whole days marks the end of the newest day delivered; a relay that delivers batches marks the end of the contiguous run of batches received. The newest timestamp seen is not completeness and is never used as one.

The watermark is kept per feed, beside the change feed and not on a change record: it also advances when nothing changed (the same readings delivered again, this time as a whole day), and then there is no record to carry it. The source declares it; conform stores the furthest instant declared and never moves it back. A feed whose source declares nothing has no watermark and is not derived.

The runner never derives past the watermark. A missing stretch older than it is a gap in what the source recorded, and is derived as a gap.

### Terms

The words are the industry's, so a data scientist can read this without a glossary: a **transform** turns conformed data into derived data (dbt, Spark); a **detector** is a transform whose output is events; the **change feed** is the record of what conform changed (change data capture); a **watermark** is the instant a feed is complete through (stream processing). Conform's existing per-file read positions, called watermarks in the code today, are offsets and are renamed so the word has one meaning. "Projection" is not used here: ADR-251 already gives it to indexes.

### D4. Transforms are registered, declare what they need, and are run by one runner

A **transform** is registered the way a normalizer is, and declares:

- **inputs by role** (the roles a site's channel map gives its channels), never by feed name or schema ref, so one transform serves every source and site that has those roles;
- **its chunk**: the stretch of time it is run over at once (a UTC day unless it says otherwise). It is called once per chunk, in time order, and hands **state** to the next chunk: an event still running, the last value seen. State is how an event across two chunks is one event. It replaces a declared read margin, which would cut a long event at the margin and would re-read the margin on every run;
- **what it reads**: conformed readings (the default), or **bronze deposits** of a named schema, for a source that is not readings: a log, a filed table, a file that has no normalizer. A bronze transform is handed each deposit as a read-only file, with the deposit's reference, and never reads silver past the watermark;
- **its version**, and the site configuration it requires. A transform that needs thresholds does not run at a site that has not declared them; the platform ships no thresholds.
- **its output**: the event family (ADR-20261204-1923) or derived feed it writes.

The runner is the only thing that reads the change feed. For each record it finds the transforms whose input roles the feed carries, finds the chunks the changed span touches, bounds the read at the watermark, runs the transform in isolation with a timeout, and writes its output (D5). It keeps one cursor per transform and site. A transform failure is recorded against that span and retried; it never blocks conform and never blocks another transform.

The runner saves the state at every chunk boundary. A late deposit re-derives its own chunk from the state saved before it. If the state that chunk now hands forward equals the one saved, the runner stops there; if it differs, the next chunk is derived too, and so on until it stops differing. A correction to one day costs that day unless it changes what follows.

**What starts a pass.** The runner does not wait for conform. Three things start it, and a pass that finds nothing to do costs one read of the cursors:

1. **The change feed.** A new change record or a watermark that moved, whoever wrote it. Conform finishing is one writer among several.
2. **A deposit landing in bronze.** Capture writes a change record of kind `deposit` when a deposit lands, before and whether or not it is conformed. Transforms that read bronze are run from these.
3. **The clock.** PULSE runs a pass at a minimum cadence (one minute by default), so what depends on time and not on new data still happens: a feed gone silent, an event still open, a transform that said "not now".

**Bronze nobody conformed is a finding.** A deposit that has sat in bronze longer than a stated time (fifteen minutes by default) with no normalizer for its schema, or with no conform pass since it landed, is reported once, as a silent feed is: an open data-quality event and a safety-check finding that names the schema and the fix. It closes when the deposit is conformed or a transform that reads bronze has taken it.

### D5. Output replaces by span; an event may be open

A run's output **replaces** what the same transform wrote for the same span: events it no longer finds are retired, with the run that retired them recorded. This is ADR-206's rule one stage down. It is what makes a revised deposit, a corrected time base or a new transform version repair history without anyone remembering to.

An event whose end lies beyond the watermark is written **open**: it has a start, no end, and says so. A later run closes it. Surfaces may show an open event as in progress. An event that spans two batches is therefore one event, not two halves.

Every event carries its derivation: the transform and version, the span and deposits read, the site configuration's id and version, and whether that configuration is approved by the site or still a proposal. An event from an unapproved configuration is **provisional** and is shown as such.

Identity is (site, subject, transform, transform version, start, kind). It does not include the reader's backend or the source, so the same event derived again from another place is the same event.

### D6. The library has three layers

| Layer | Holds | Examples |
|---|---|---|
| **Axiom** | domain-free transforms | step, spike, ramp, steady stretch, threshold crossing, rate of change; and data quality: a feed gone silent, a gap, a held value, a clock that stopped advancing |
| **A domain product** | transforms that mean something in its domain, usually composed from Axiom's | named operating events; reconciliation of detected events against a logged mode |
| **A site** | configuration only | thresholds, vocabulary maps, quiet hours, approval |

Transforms compose: a transform may take another transform's events as input ("a stop during a start"). The library grows from use. This ADR adds the mechanism and moves existing transforms onto it; it does not commission a catalogue.

### D7. What moves onto the stage

- A domain product's event detection becomes library entries, run by the runner. Its own backfill command, cursor and table reader are retired once the runner covers them; "backfill" becomes "replay the change feed".
- A feed gone silent becomes an Axiom transform over the watermark and expected cadence, emitting an event that the notifications path can alert on.
- Monitor checks and freshness timers that read conformed readings move over as they are next touched. Nothing is rewritten for its own sake.

### D8. Data kits: a kit configures and composes transforms, and may carry transform code

A data kit (ADR-203) is how a site contributes to each tier. It meets this stage as follows:

- **Roles** are declared in the kit, and are what a transform's inputs name (D4).
- **A transform's site configuration is a kit declaration**: which library transform, on which roles, with which thresholds. It is data, so it is promoted as ADR-203 promotes gold SQL. **Approving the bundle is approving the configuration**: events from a configuration in a bundle not yet approved are provisional (D5). There is no second approval path.
- **A kit may declare an event family** (the site origin of ADR-20261204-1923) for its transforms to write.
- **A kit's derived channels** (one arithmetic step) are the smallest transforms and run on this runner.
- **Kit automations** (a verb on a cadence, a condition, notify or annotate) converge on this stage: triggered from the change feed, writing events to a family. Existing automations keep working until they are moved.
- **The local loop runs the stage**: `kit-try` derives over the sample data and `kit-check` gates on it, so a contributor sees their events before promoting.
- **The runner keeps the tenant boundary**: it runs as the site's role and reads only that site's conformed data.

New transform code is Python. A kit may carry it (`derive/*.py` beside `conform/*.py`), and it runs only in the sandbox of ADR-20261207-1637: no network, no credentials, the bundle read-only, limits enforced from outside, and every read done by the node on its behalf, bound to the kit's own site and never past the watermark. `kit-try` runs it in the same sandbox. Until a node has a runtime that passed that decision's probe, it refuses a bundle that carries transform code, and declaration-only bundles promote. A kit may declare a GPU among the devices it needs.

### D9. An upload is a deposit, and feeds the same change feed

Filing a table in the library deposits it in bronze and conform types it (ADR-20261204-0925). That conform pass writes change records like any other, so transforms run on filed tables too. A filed file in a registered readings format, placed where the site says such files go, is conformed as readings, which makes upload the manual fallback for a pull that is down. One model for every way in (pull, push, relay, upload): a deposit in bronze, conformed, derived from, served from gold.

### D10. Change records are per feed per conform run, and the feed is compacted

One change record per feed per conform run, covering the span that run changed and naming its deposits; two records when one run changes two spans far apart, so nothing between them is derived again. Latency is bounded by how often something is written to the feed, and by the clock's cadence when nothing is (D4). Once every registered transform has passed a record, records older than 90 days collapse to one per feed per day. Bronze holds every deposit, so a new transform replays from the feed's extent in the data, and each event keeps its own derivation.

## Options considered

- **Run transforms inside conform, as part of the normalizer.** One step instead of two. It lost: conform sees one deposit at a time, and an event spans deposits; a transform failure would stop readings landing; and it merges two stages ADR-265 gives separate owners.
- **A callback from conform.** Simpler than a feed. It lost because a failed or missing subscriber loses the change, and a new transform has nothing to replay.
- **Each transform keeps its own source reader and schedule** (today). It lost on the evidence above: every source change is a rewrite, and nothing makes revisions repair their events.
- **Wait until every high-rate feed is in silver, and read only silver.** It lost because some feeds will never be kept whole in silver, a relay's batches arrive in bronze first, and the reader in D2 costs little: the normalizer already exists.

## Consequences

- One trigger, one cursor model and one resume model for everything derived from readings. A new source (a relay at the edge) needs a normalizer and a watermark rule, and every transform follows.
- Events appear as data conforms, including history: a history load fills in its events as it goes.
- Conform gains a write (the record) on its commit path. The stage ships behind a flag, off by default, so a release carrying it changes nothing on a node until the node turns it on.
- Events stay where each family's source keeps them for now. Moving derived events into the one observation store ADR-265 describes is a later step, and D5's identity and derivation are chosen so that move is a copy.
- Replace-by-span means an event can disappear when its data is revised. The record of the retiring run is how a reader finds out why.
- Follow-up work: the change record and the watermark in conform; the reader with both backends; the transform registry and runner; the silent-feed transform; the storage setting per feed; the domain product's entries and the retirement of its backfill; glossary terms (change record, the watermark, transform, open event, provisional).

## Open questions

1. **Who at a site may approve a kit bundle that carries transform configuration**: any site admin, or a role the site names for it, with the author excluded.
2. **Upload as readings (D9)**: where a site says such files go, and whether the file's format is recognised or stated.
