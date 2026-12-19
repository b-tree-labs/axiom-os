# ADR-20261207-2109: A file bound for a log's chain is an upload route, and every surface commits through one import path

**Status:** Accepted (2026-12-07, by the owner in chat), with ADR-213. Amended at acceptance: decision 5 names the route a conform-side stage, decision 3 uses the existing `[[upload_routes]]` contribution and a precise dry-run key, decision 1 covers the command line, and decision 6 states its test.
**Status note (2026-12-08):** the owner decided three of the points left open below. The tag and route are named `log-history`. Uploading a file for a log needs only the right to read that log; committing still needs the `importer` role, so an upload alone changes nothing on the chain. A `log-history` extractor runs the export-control hook in `screen` mode, because a log's history may hold text that needs it. Still not verified: whether a mobile surface exists yet, and whether any import source file is kept today outside the digest.
**Related:** [ADR-213](adr-213-upload-is-a-composable-extraction-pipeline.md) (the upload pipeline, its extractors and routes),
[ADR-262](adr-262-an-imported-entry-means-imported-and-is-never-a-signature.md) (the `imported` meaning and the import record),
[ADR-128](adr-128-medallion-tier-boundaries.md) (what each tier may read),
[ADR-208](adr-208-conforming-utilities-are-governed-catalog-objects.md) (contributed extractors and readers),
ADR-056 (CLI verbs are thin wrappers over skills), Axiom #1804 (import records).

## Context

A log's history often starts in another system: an older logging application, or paper typed up.
ADR-262 places that history on the chain as `import` records. The Axiom half of that reads *mapped
history* (JSON Lines in a fixed shape), which a consumer's half produces from its own source format.

Today the bytes of an import arrive by a path of their own. Checked in the code on 2026-12-07:

- The Library's upload runs one pipeline for every surface (`received, stored, identified, extracted,
  conformed, indexed`, ADR-213 D1). Its guards, resumable sessions, content-addressed bronze copy and
  per-file job status are the platform's, and the HTTP route and the CLI/MCP skill both call the same
  `service.upload`.
- The attest import (`attest/imports.py`: `dry_run`, `commit`, `withdraw`) is already one set of
  functions that the skills, the HTTP route and the web confirm page all call, and the web route only
  renders. But it takes **raw bytes** and keeps the dry run in the node's state directory with a time
  limit. From what was read, the source file does not pass through the upload pipeline or reach
  bronze; the record keeps a digest of it.

So there are two ways to receive an uploaded file, with separate guards, no resumable transfer for
an import, no bronze copy of the source, and no job status a person can follow from any surface.
The pipeline's promise, "from here on the file is never lost", does not cover an import. A second
consumer with its own history would repeat the same gap.

The owner's rules (2026-12-07): a UI surface is thin; there are many surfaces (the web app, the
command line, MCP, a mobile app) and the processing behind an upload is one implementation that all
of them call, and it may grow more sophisticated; it should be reconciled with the bronze-to-silver
conform steps; build nothing the platform already has.

## Decision

**A file a person gives for a log's history is received by the ADR-213 pipeline like any other file.
Turning it into mapped history is an extractor. A new route offers that result to the existing import
dry run. Committing stays a separate act through the existing import path. No surface holds upload
processing of its own.**

1. **One receipt.** A file bound for a log enters through the pipeline (resumable or multipart), is
   stored in bronze content-addressed, and is identified. The attest import takes a reference to the
   stored item. Its current entry points that take raw bytes stay for one release as shims that stage
   the bytes through the pipeline first, so every import's source is retained in bronze. That includes
   `log <handle> import FILE` on the command line, which today reads a file of mapped history itself.
2. **Mapping is an extractor (ADR-213 D3, ADR-208).** A consumer contributes an extractor that reads
   its source format and returns mapped history in ADR-262's shape (`occurred_at`, `title`,
   `entry_type`, `source_ref`, and the rest). It declares the destination tag `log-history`. Contributed
   code returns results and writes nowhere. A core extractor accepts history that is already mapped
   JSON Lines, so today's input keeps working unchanged.
3. **A route decides (ADR-213 D7).** A `log-history` route, which the attest extension contributes through
   ADR-213's existing `[[upload_routes]]` (no new core machinery), takes the extractor's result for a
   named log and runs the import **dry run** against it. The route writes nothing to the chain. It is
   idempotent on (item, extractor), and it returns the dry run's counts, mapping decisions and warnings
   and a link, as every route does. The prepared dry run is keyed to the stored item's checksum, the extractor and its version,
   and the log, not to a file in the state directory, so a newer extractor's result is a new dry run.
4. **Commit is unchanged and separate.** Only a person holding the log's `importer` role commits, only
   if the input still has the dry run's digest, and an import is never a signature (ADR-262). Which
   surface the person commits from does not matter, because each calls the same `commit`.
5. **Tiers (ADR-128).** The extractor reads bronze, which is conform-side code. The `log-history` route is
   a conform-side stage too, as ADR-213 D7's `dataset` route already hands its results to the conform
   path: it reads the extractor's bronze-derived output (`_derived/<item>/<extractor>@<version>`, ADR-213
   D8), and writing to the log's chain is the pipeline's sink, not a served read. Nothing serves from that
   output, so no silver or gold object is added for it; people and every surface read the chain.
6. **One implementation, thin surfaces.** The logic stays in the pipeline and in `attest/imports.py`.
   An HTTP route, a CLI handler, an MCP tool, the web confirm page and a mobile client collect input,
   call these, and render the answer. A lint in the shape of ADR-056's checks it: a module that handles
   upload or import for a surface (an HTTP route, a CLI verb, an MCP tool, a web page) may reach upload
   and import work only through the pipeline's service, `attest.imports` and skills, and may not import a
   format reader (`csv`, `tomllib`, or a consumer's extractor) to read an upload itself. Existing
   offenders start a debt list that only shrinks.
7. **Re-extraction.** A newer extractor version is offered to the route again (ADR-213 D8). It produces
   a new dry run; batches already committed are not touched, and `withdraw` is unchanged.

## Options considered

- **Keep the raw-bytes import and add guards to it.** Smallest change, but it copies the pipeline's
  guards, resumable transfer and status, and still leaves the source out of bronze. Rejected as
  duplication.
- **Make each consumer upload through its own route and call the import.** Every consumer would re-do
  receipt, and every surface would need its own handling. Rejected.
- **Import straight from bronze with no extractor stage.** Mapping a source format is knowledge a
  consumer owns; ADR-213's whole shape is that the platform owns the strength and contributors own the
  knowledge. Rejected.

## Consequences

- Every import's source is kept in bronze and every surface gets the same guards, resumable transfer,
  export-control hook and job status. A consumer ships only an extractor.
- An import becomes two steps a person can see: upload (a job with a status), then review and commit.
  The web confirm page reads by item reference instead of holding pending content.
- The attest import's input changes in Axiom. Until that change lands, a consumer builds only the
  extractor, which is the same work either way.
- Follow-up work: the `log-history` tag and route, the item-keyed dry run, the shims, the core
  mapped-JSON-Lines extractor, and the thin-surface test. A spec amendment follows acceptance.

## Not decided here

1. **Names.** `log-history` for the tag and route is a placeholder.
2. **Who may upload.** Receiving a file for a log should need the right to see that log, not the
   `importer` role. Commit keeps `importer`. The exact check is for the spec.
3. **Export control.** Retrieval-bound text cannot declare the hook off (ADR-213 D9). The mode for a
   `log-history` extractor needs deciding.
4. **Not verified.** Whether a mobile surface exists yet, and whether any import source file is retained
   today outside the digest.
