# ADR-296: A simulation output is versioned per run, and a training set is a cited dataset built by a recipe

**Status:** Accepted (2026-11-30, deciders: platform owner)
**Supersedes:** nothing. ADR-265 (Accepted) is not contradicted: its D1 already lists `run:` subjects and the `simulated` class, its D4 lets storage follow volume rather than family, and it leaves a reading's identity to ADR-206. Nothing in ADR-265 needs to be superseded.
**Revises in place (all Proposed):** [ADR-200](adr-200-a-value-has-one-class-measured-predicted-estimated-or-simulated-and-its-feed-is-shown-with-it.md), [ADR-206](adr-206-silver-identity-is-the-reading-and-a-rebuild-replaces-in-place.md), [ADR-079](adr-079-data-modality-routing-tiered-gold-data-as-tool.md). The changes are listed under Consequences.
**Related:** [Simulation Outputs PRD](../prds/prd-simulation-outputs.md) (the design; authoritative where older documents differ), [ADR-265](adr-265-everything-the-system-learns-is-an-observation-sensing-and-signals-are-two-families-of-one-path.md) (observations, readings), ADR-294 ([PR](https://github.com/b-tree-labs/axiom-os-private/pull/2544); the run record and its outputs), [ADR-250](adr-250-a-run-is-the-unit-of-isolation-a-chain-composes-runs-one-grant-and-the-node-writes-the-record.md) (runs, chains, the record the node writes), [ADR-185](adr-185-tools-declare-what-they-need-and-make-and-vetted-chains-are-published-as-recipes.md) and ADR-295 ([PR](https://github.com/b-tree-labs/axiom-os-private/pull/2551)) (recipes executed as chains), [ADR-136](adr-136-uncertainty-is-a-platform-primitive.md) (uncertainty), the `silver.readings` cutover ([PR #2449](https://github.com/b-tree-labs/axiom-os-private/pull/2449))

## Context

Simulation outputs are the main training input for trained models. The owner asked on 2026-11-30 for them to be defined, classified and designed. The Simulation Outputs PRD does that. Five of its calls are hard to reverse, because once data is written, cited by a training set and trained on, changing how it is identified or versioned breaks lineage that already exists:

1. How an output is identified and versioned.
2. Which reference names the run.
3. How simulated rows enter the readings table without merging with measured rows or with each other.
4. What a training set is, and how a trained model cites it.
5. The class of a value computed from both simulated and measured inputs.

Older documents disagree on some of these. ADR-206 rebuilds readings in place. ADR-079 sends array output straight to object storage, skipping silver. ADR-200's audit classes a production node's simulation feeds as `predicted`. The data architecture spec leaves output tables to domain products.

## Decision

**A simulation output is a reading (or an array held by pointer) of class `simulated`, identified by the run that wrote it, and immutable once that run closes. A training set is a versioned gold dataset built by a recipe that the node executes as a chain; a trained model's lineage cites the set by id, version and hash, and the chain journal supplies the rest.**

### D1. An output is identified by its run and never changes

- Every output value is an ADR-265 observation of the reading family, with `source_class` `simulated`, `basis` `live` for a real simulation run, and a `run:` subject naming the run. Large arrays are held by pointer with a hash; their manifest row is the observation.
- The platform owns the output classes (scalar, time series, field, state-point table, derived quantity, sensitivity, uncertainty or ensemble) and their required metadata. A domain product adds kinds, quantities and conformers; it does not add output classes.
- A run's outputs are immutable once its run record closes. Conforming again with a newer conformer writes a new version; the old version is kept while anything cites it. Lineage cites `id@version` with a content hash, never "latest".

### D2. The run has its own reference

The run is named by `run_ref`, the ADR-250 run record that ADR-294 extends with the input model, code and target revisions. `model_ref` is never reused for it: `model_ref` names a trained model revision. Whether a simulated value's input-model reference also rides in `model_ref` is left to ADR-200's revision.

### D3. Simulated rows enter readings without merging

Simulated and measured never merge, and two runs never merge. A simulation's timestamps are simulation time, which can overlap measured time on the same channel; `source_class`, and the run under step B, keep them apart.

- **Step A (first delivery, no schema change).** A chosen run enters `silver.readings` on its own feed. The feed id is the base feed, a dot, and the ADR-250 run id exactly as issued (`<base feed>.<run id>`, so it ends in `run_…`). **Decided** by the owner on 2026-11-30. Feed ids are never renamed once used, so this rule is fixed.
- **Step B (follow-up).** `run` joins the reading identity, `(site, feed, channel, ts, source_class, run)`, NOT NULL with an empty default so measured rows still deduplicate. It is sequenced after the cutover (#2449) and the history load, never folded into them. It changes a unique index on the largest hypertable on the node, so it needs a rehearsal and the owner's yes.

Rows in readings are a projection of a cited output version. Rebuilding the projection in place (ADR-206) is allowed, because the version it comes from does not change.

### D4. A training set is a cited dataset built by a recipe

- A training set is a gold dataset with an id, a version and a content hash per split.
- A recipe builds it, executed by the node as a chain of ADR-250 runs. Its input is a manifest recorded before training: the selection, resolved to exact runs and output versions; the design of experiments; features and targets; the window; and the splits, assigned before training by group (a whole run, an ensemble or a state point).
- The held-out split is sealed: its hash is recorded at build time and every read of it is logged.
- Rows keep their own class. Measured rows mixed into a set stay `measured`.
- A trained model revision cites `training_set@version` and its hash, plus the training run. Its lineage is read from the chain journal, never typed by hand.

### D5. Mixed inputs keep the stricter class

A value computed from simulated and measured inputs is `estimated` only when a registered estimator produced it. Otherwise it keeps the stricter class of its inputs, the one that claims less about the real system. A value with any simulated input is never `measured`.

## Options considered

| Option | Why not |
|---|---|
| Rebuild outputs in place, as ADR-206 does for readings | A trained model's training data would change under it; reproducibility is lost the first time a conformer improves |
| Carry the run in `model_ref` | `model_ref` already names a trained model revision; one field with two meanings breaks every join that relies on it |
| Add `run` to the reading identity now | It changes a unique index on the largest hypertable in the middle of the cutover and history load; step A delivers the requirement with no schema change |
| Put arrays straight into object storage with a catalog (ADR-079) | Arrays would skip conform, so they would carry no unit, class or run; silver manifest rows with pointers keep the bytes where they are and the metadata where it can be checked |
| Cite a list of runs on the trained model, as the first consumer does today | The list does not record the splits, the window, the output versions or what was held out, so training cannot be reproduced |
| Leave output schemas to domain products (spec-data-architecture) | Each product would mint its own shape, which ADR-265 forbids, and training sets could not span products |

## Consequences

- **ADR-200, revised in place (in the same PR):** decision 1's `simulated` row takes the 2026-11-26 amendment's meaning (the result of a simulation run on declared input, about a real system or not). The audit row that lists a production node's simulation feeds as `predicted` is corrected to `simulated`. The `estimated` row gains D5's rule. `model_ref` is no longer required on a simulated value; `run_ref` is.
- **ADR-206, revised in place (in the same PR):** the reading identity gains `run` under D3 step B, sequenced after #2449 and the history load, NOT NULL with an empty default. Its in-place rebuild applies to readings, including the projection of a run, and never to the versioned output a training set cites.
- **ADR-079, revised in place (in the same PR):** the row "scientific / array → object store + catalog" becomes "conform to silver; bytes stay in object storage by pointer; the manifest row is in silver; gold serves catalog cards and training sets".
- **spec-data-architecture:** its notes that domain products define simulation output tables now say the platform defines the output classes and schemas and a domain product adds kinds (changed in the same PR as this ADR).
- **First consumer:** its `training.training_runs`, `training.source_model`, `training.training_hash` and `trained_on` map to one training-set citation. The consumer states that mapping in its own documents.
- **Corral PRD:** lifecycle step 2, "a registered, versioned training set with a recorded split", is D4.
- Work created: the step A feed naming in the conformer for each code kind; the step B migration with its rehearsal; the training-set recipe; a reader for chunk reference indexes over HDF5 and NetCDF-4.
