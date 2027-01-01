# ADR-20261230-0626: RIVET's memory on a hosted runner is a storage plug-in of Axiom memory

**Status:** Proposed (2026-12-30).
**Amends:** [ADR-174](adr-174-postgres-is-the-runtime-database-and-sqlite-is-for-tests.md) D1, for one case: a CI runner that has no database and is discarded after the job.
**Related:** ADR-087 (recall), ADR-088 (recall corpus)

## Context

RIVET now finds out why a pull request is red before it spends anything on a repair, and has to
remember what turned out to be true. It runs on hosted runners. They have no Postgres and keep
nothing. A database started inside the job would be empty every time, so its content would still
have to be carried from run to run.

Axiom memory takes its storage as plug-ins: an `ArtifactBackend` holds the records and the recall
index takes any store with four methods.

## Decision

- **D1. The same memory, two plug-ins.** On a hosted runner RIVET uses `CompositionService`
  unchanged with `RefBackend` (records in one signed file under `refs/rivet/memory` of the
  repository they are about) and `WordStore` (text recall). On a node it uses Postgres.
- **D2. The memory stays in its repository.** Nothing moves between repositories. Whoever can read
  the repository can read what RIVET remembers of it.
- **D3. A signature decides what is read.** The signing key is derived from the App's private key
  and never stored. A file another key signed is set aside, not used and not overwritten.
- **D4. Memory is evidence, never authority.** It can change what RIVET repairs or re-runs. It
  cannot land, approve or release a hold.
- **D5. Learning is measured.** What happened next marks each diagnosis right, wrong or unclear.
  One repeat failure in four is diagnosed without the memory, and each run prints the comparison.

## Consequences

- The two plug-ins ship with the shared action. They can move into the package at a release.
- Recall on a runner matches words. There is no embedding model there.
- 106 failures from one repository's last three days held 28 exact repeats, 8 of them seen earlier
  on another branch. Exact matches will settle a minority; the control group says whether
  recalling similar failures helps with the rest.
- On a node the Postgres copy and the repository's copy are separate until something syncs them.
