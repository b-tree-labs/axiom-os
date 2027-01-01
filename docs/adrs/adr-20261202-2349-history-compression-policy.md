# ADR-20261202-2349: History is kept in layers: a lossless archive, rollups that declare their error, and full-rate windows around events

<!-- Filename: docs/adrs/adr-20261202-2349-history-compression-policy.md -->

**Status:** Draft (2026-12-02). Ben approved building the first slice in the same change ("just update our existing PRD and ADRs where appropriate and get to building in the same PR"); the open questions below are his.
**Extends:** [ADR-265](adr-265-everything-the-system-learns-is-an-observation-sensing-and-signals-are-two-families-of-one-path.md) (Accepted; nothing in it changes). A rollup is a `derived` observation (C1); this ADR says what a derived time series must carry.
**Related:** [ADR-189](adr-189-a-time-series-table-is-declared-once-and-its-storage-follows.md) (storage of a declared time-series table; revised in place with a pointer to this), [ADR-200](adr-200-a-value-has-one-class-measured-predicted-estimated-or-simulated-and-its-feed-is-shown-with-it.md) (a value has one class), [ADR-206](adr-206-silver-identity-is-the-reading-and-a-rebuild-replaces-in-place.md) (silver identity), [ADR-251](adr-251-indexes-and-context-are-labelled-projections-the-record-is-sealed-never-compacted-one-check-at-every-door.md) (projections of a sealed record), [ADR-136](adr-136-uncertainty-is-a-platform-primitive.md) (uncertainty), [prd-data-platform](../prds/prd-data-platform.md) (§ History compression policy), code in `src/axiom/extensions/builtins/data_platform/history/`.

## Context

Time-series history grows without bound and is read in three very different ways: a chart wants a fast, small answer; an analysis, a training set or a regulatory question wants exactly what was recorded; and a person investigating an incident wants the full-rate data around it. One storage shape cannot serve all three. The usual answers fail in two opposite ways. Thinning the raw data (deadband, swinging-door and similar) is small and fast but throws information away that a later use may need, and a mean-only rollup is small and fast but hides the peak. ADR-189 already makes the table compressed and retained; it does not say what may be derived from it, how a derived series proves what it is, or who decides which moments matter.

## Decision

### D1. Layer 1, the archive, is lossless and never thinned

Raw samples are kept losslessly compressed (columnar delta plus zstd, or an equivalent lossless codec). Anything later used for ML training, a regulatory question or a twin goes back to it. The policy validator refuses a lossy archive codec.

### D2. Lossy compression is for plotting only

Deadband, swinging-door and similar lossy compression may produce a series to draw. It must not feed ML, analysis or anything regulatory, and the policy does not allow it as an archive or as a tier.

### D3. Layer 2, tiered rollups, are derived series that declare their error

Tiers (for example 1 s, 1 min, 1 h) keep per window: min, max, mean, first, last, count, standard deviation (population), sum, and the timestamps of the min and max. A rollup with fewer statistics, in particular a mean-only one, is refused, because min and max bound what a mean can hide. Each rollup is a `derived` series (ADR-265 C1) with a provenance record: the method, the parameters and their hash, the source windows, a hash of the source and of the output, the policy id and version, and a **declared error bound**: min and max are exact, any raw value in a window lies within its `[min, max]`, the widest window range is the most a mean-only reader could be off, and time is resolved only to the window.

Tiers **compose exactly**. Count, min, max, first, last and the timestamps are exact (ties go to the earliest timestamp); the sum is exact up to float addition (bit-exact for whole-number samples); the mean is the sum over the count, never an average of means; the standard deviation uses the stable parallel update of the sum of squared deviations. A 1 h rollup built from 1 min windows equals one built from raw.

### D4. Layer 3, event windows stay at full resolution; domain staff own what an event is

Windows around detected events stay at the full rate in the fast layer. Axiom does not decide which signals or changes count. Events come from detectors behind a small protocol: given a window of samples and channel metadata, return event windows with a kind and a confidence. Axiom ships the protocol, one trivial threshold-and-step reference detector, and the logic around any detector: expand by pre and post margins, merge overlapping or near windows, clip to the data, and cap the total (a fraction of the span, and optionally a count) so a noisy detector cannot keep everything. The cap drops the least confident windows first and says so; the archive still holds every sample.

### D5. The policy is a versioned, approved data document

Per channel pattern the policy names the archive, the tiers, the event rule (margins, cap, detector references, the owning domain staff) and a retention per layer. Every revision records who approved it and when; the current version must be approved. The archive must be kept at least as long as anything derived from it. It is data, edited and reviewed like any other record, not code.

### D6. Resolution is never invented

Data recorded only at a coarse rate (a source that only ever sampled once a minute) cannot be recovered at a finer resolution. The planner skips a tier finer than what the source recorded and says why. A stretch with no samples has no rollup window; nothing is interpolated into a stored series.

### D7. Detectors are versioned, pinned and approved

A detector declares a name and a release version. Every derived series' provenance (each rollup tier and the event windows) records each detector's name and version, so the series is reproducible. The policy pins the version of each detector it uses, and the revision that approves the policy lists those versions. A detector upgrade therefore needs a new policy revision with a recorded approval: a policy pinned to a version other than the installed one is refused on load, and at run time a mismatch fails safe (D8). An upgrade cannot silently change which windows are kept.

### D8. A failed detector never drops data

If a detector is missing, cannot be built, is at an unapproved version, raises, times out, or returns more windows than its declared limit, the planner keeps the whole span it was reading at full resolution (exempt from the cap) and reports the failure by name. Detectors run with a timeout and a bound on what they may return. Limits of this slice, stated plainly: the timeout abandons a runaway thread rather than killing it, and the output bound stops an oversized answer being used but not allocated. Hard memory and CPU isolation needs a process boundary, which belongs to the production wrapper (open question 3).

### D9. Detector packages are tested by a contract kit, and packaged for production

The core ships `detector_contract`: golden fixtures with known events and a check any detector package runs in its own CI (declares a name and a release version; valid windows; does not change its input; deterministic; in time; finds every expected event; quiet on a quiet case). A detector upgrade is then a test result, not a surprise. The policy states the production expectations and refuses to waive them: detectors are installed as separately versioned packages (a non-core detector names its package) with minimal declared dependencies, tagged releases and a changelog.

### D10. The first slice only plans

The slice is a library plus one read verb, `axi data history-plan` (and the `data.history_plan` MCP skill): given a policy and one channel's samples it prints what would be archived, built and kept at full resolution, with the error bounds. It writes nothing and adds no migration. A validation harness runs synthetic signals with known transients (spike, step, ramp, short pulse, glitch) through the policy and reports whether each stays visible and the reconstruction error per class.

## Options considered

- **Thin the raw data at the source.** Smallest, and irreversible: it cannot serve training or regulatory use. Refused (D1, D2).
- **Mean-only rollups.** The usual default, and it hides exactly the transients people look for. Refused (D3).
- **A hard-coded list of important signals.** Axiom is domain-agnostic and only domain staff can tell when an event definition is wrong. Pluggable detectors and a policy document instead (D4, D5).
- **Keep every window at full rate.** Defeats the point; the cap exists so a noisy detector cannot do this (D4).

## Consequences

- A derived series states what it is made from and how far to trust it, so a chart can say "min and max are exact here".
- Reads from the fast layer stay small; deep reads go to the archive and are exact.
- Detector quality is a domain concern: a bad detector costs fast-layer space (bounded by the cap) and never data.
- Upgrading a detector is a reviewed act: run its contract kit, bump the pin, record the approval in a new revision.
- Not in this slice: writing rollups or event windows to a store, scheduling, applying retention, the archive codec itself, and adapting any consumer's existing history loader to the policy. Each is a later step behind its own approval; a migration, if one is ever needed, is expand-only (ADR-182).

## Open questions (for the owner)

1. Where the rollup tiers live once written: a continuous aggregate per tier on the hypertable (ADR-189), or tables the policy engine fills itself (which keeps provenance and exact composition in our code, at the cost of a writer).
2. Whether a derived series' declared error bound joins the ADR-136 uncertainty envelope as a source, or stays on its provenance record until a reader asks for it.
3. Whether the production wrapper runs each detector in its own process with CPU and memory limits (the thread timeout here is a stop-gap), and where the approved detector packages are installed from.
4. Default tiers and margins: none are shipped on purpose; each channel family's policy is written and approved by the staff who own it.
