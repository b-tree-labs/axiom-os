# ADR-20261204-0925: A filed table goes through the medallion: deposited in bronze, typed in silver, served from gold with the labels its item carried

<!-- Filename: docs/adrs/adr-20261204-0925-filed-tables-through-the-medallion.md -->

**Status:** Proposed (2026-12-04). Not accepted. The first slice is built on the branch that adds this file; the open questions below are the owner's.
**Extends:** [ADR-128](adr-128-medallion-tier-boundaries.md) (nothing in it changes: the conform pass is the only writer and a serving path reads gold), [ADR-194](adr-194-deposits-are-bronze-conform-owns-their-normalization.md) (a deposit is bronze and conform owns its normalization; this adds a second kind of deposit, one that is a table and not readings).
**Related:** [ADR-079](adr-079-data-modality-routing-tiered-gold-data-as-tool.md) (retrieval is a projection of gold), [ADR-174](adr-174-postgres-is-the-runtime-database-and-sqlite-is-for-tests.md), [ADR-217](adr-217-a-table-is-answered-in-the-database-by-keyset-and-says-what-it-applied.md) (the table door), [ADR-210](adr-210-a-feature-flag-is-declared-by-its-extension-and-resolved-default-env-node-account-user.md) (the `library_labels` flag), code in `src/axiom/extensions/builtins/data_platform/conformance/filed_tables.py`, `src/axiom/extensions/builtins/data_platform/filed_tables.py`, `src/axiom/extensions/builtins/library/table_deposit.py`, `src/axiom/extensions/builtins/library/table_conform.py`.

## Context

A person files a delimited file in the document library and expects every consumer to be able to use it: chat, charts, tools, exports and search. Before this ADR the library kept a 50-row sample for display and a capped row dump in the item's derived directory; neither is a data-platform tier, and nothing landed the file in bronze or conformed it. A first attempt served the whole table from a store in the library's own schema. That works, but it is a second serving path beside gold, and the working rule is that serving reads gold.

The existing deposit path (ADR-194) lands whole files in bronze and conforms them, but its normalizers yield timestamped readings for `silver.signals`. A filed table has no clock and no channels, so it does not fit that shape.

## Decision

### D1. Filing deposits the file in bronze

Filing a delimited file, or a new version of one, writes a deposit under the data platform's bronze root in the layout every whole-file deposit uses: the bytes content-addressed, and one record per item per day. The record carries the item's provenance (item id, site, version number, who filed it and when, the stated units, how the file was read) and its access labels (D4). The library writes bronze and nothing further.

### D2. Conform types it into silver, as one table of tables plus rows

A filed-table conform pass, part of the conform run and also callable for one item, walks the deposits with the same newest-record-wins rule. It writes `silver.filed_tables` (one row per item: typed columns with stated units and uncertainty pairing, version, content hash, labels) and `silver.filed_table_rows` (one row per table row, cells as a JSON array by column position). There is one pair of relations for all filed tables, not one relation per file.

Typing, unit stamping and uncertainty pairing are conform code. Units are only ever stated at filing; none is read from a column's name. An uncertainty column is paired by naming convention and an unknown uncertainty is null, never zero.

### D3. Gold publishes both, and every consumer reads gold

`gold.filed_tables` and `gold.filed_table_rows` are views that select, filter and join only. `data.table` with dataset `library:<item id>` reads them through the door every gold verb passes (admission, the binding, a read-only connection). The retrieval text of a filed table is built from its gold rows at index time.

### D4. Access is a predicate over labels that gold carries

Each gold row carries `site`, `access_tier`, `audience`, `owner` and `readers`. A read succeeds only when all of these hold:

- `site` is the reader's site;
- `access_tier` is within the reader's clearance. A table whose item has no confirmed label has the tier `unlabelled`, which is granted to nobody while labels are enforced;
- `audience` is `site`, or the reader is the `owner`, or the reader is named in `readers`.

A refusal says the same thing whether the table does not exist or the reader may not read it.

### D5. An item that must not be served has no gold rows

An item that is deleted, purged, held for review, a sample, or unlabelled while labels are enforced is withdrawn: its newest bronze record is not `allow`, and the conform pass deletes its silver rows, so gold has none. This is stronger than a filter: a held table is not in gold for any reader.

### D6. Versions, deletes and restores go through the same pass

A new version is a new deposit with a new content hash and replaces the table whole. A delete or a purge writes a withdrawal record. A restore deposits again and conforms again. A change of access, label or hold deposits the labels again; when the bytes are unchanged only the labels are re-stamped. Unchanged bytes with unchanged labels are not read again.

### D7. Conform runs at filing, and again on the schedule

The filing route asks for its one item to be conformed immediately, so the table is readable when the upload finishes. The scheduled conform run does the same pass over everything, so a node whose medallion was unreachable at filing catches up.

## Consequences

- One serving path. The library-schema store, its two tables and its migration are removed.
- Silver and gold need the node's medallion database. On a node without one, the deposit is written, the route reports that it waits for a conform pass, and the retrieval text falls back to the extractor's text of the same file.
- The library and gold can disagree for as long as a relabel takes to conform; the direction of the disagreement is the subject of the first open question.
- A table is bounded (50,000 rows, 1,000,000 cells). Over the bound it is recorded as refused with the limit stated, and has no gold rows.
- Filter and sort of a `library:` read run in the reader process over the item's rows, not in SQL.

## Open questions (the owner's)

1. **Label columns are narrower than the library's access decision.** The library decides access with roles, groups, folder inheritance and expiring grants. Gold carries only site-wide audience, the owner and people with a direct, non-expiring grant. A reader who has access only through a group, a folder or an expiring grant can open the item in the library and is refused the table in gold. This fails closed. The alternatives are to expand groups and folders into `readers` at deposit time (and re-deposit on every membership change), or to have gold ask the library's decision engine at read time (a cross-extension call from the serving path).
2. **Withdrawal leaves the bytes in bronze.** A purged item's content stays content-addressed under the bronze root; only its silver and gold rows go. Whether a purge must also remove bronze bytes is a retention decision.
3. **Whether held items should be deposited at all.** As built, a held item's bytes are not deposited until release. Depositing them with a non-`allow` disposition would keep bronze complete at the cost of holding controlled bytes in a second place.
4. **Units at filing.** Stated units are accepted only on the resumable upload route. The simple upload, the command line and the upload verb do not take them yet.
5. **Row filter and sort in SQL.** Moving them into the database (ADR-217) needs typed access to JSON cells or a typed projection per table.
