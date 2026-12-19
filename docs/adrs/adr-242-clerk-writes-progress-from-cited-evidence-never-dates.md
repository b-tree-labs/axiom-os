# ADR-242: CLERK writes progress from cited evidence, and never writes dates

**Status:** Draft (revised 2026-11-30: links may be inferred, and `done` needs a person's word)
**Related:** [ADR-161](adr-161-program-tracking-is-a-composed-clerk.md), [ADR-162](adr-162-the-watcher-primitive.md), [ADR-165](adr-165-program-self-update-and-per-consumer-change-detection.md), [ADR-166](adr-166-program-membership-is-a-principal-not-a-tracker-seat.md), [ADR-173](adr-173-estimation-is-deterministic-the-model-proposes-a-size-never-a-date.md), [spec-program](../specs/spec-program.md) §Tracking from GitHub across many repositories

## Context

Until now the program feeders only detected: they overlaid tracker facts into
a namespaced block and reported findings, and every human-committed field
(`owner`, dates, `status`, `pct`) was written only by a person. A program
tracked from GitHub across many repositories produces a steady stream of
evidence (linked issues closing, pull requests merging), and asking an owner
to restate a percent the evidence already shows is the busywork that makes a
tracker go stale. At the same time, a date is a commitment a person makes to
other people, and a percent that moved with no stated reason cannot be
trusted. Once CLERK writes a field, consumers (the status page, the forecast,
follow-ups) start relying on it, so which fields an agent may write is hard to
take back.

## Decision

CLERK may write an item's `pct` and a new `delivery` state (`not_started` |
`in_progress` | `done`) from evidence, and only from evidence it cites: every
such write records `progress_basis[field]` (the basis sentence and the
evidence URLs) and the change-log entry carries the same citation. Writes
only move forward (a percent rises, delivery steps ahead); anything else is a
`progress_proposal`. A deployment opts in with `program.evidence_updates:
"apply"`; the default is `"propose"`. CLERK **never** writes a date or the
`status` commitment: a date the evidence disagrees with is a `date_proposal`
finding for the item's owner.

Evidence rolls up to an item through an explicit link written in the work
(tracker reference, URL, a `Program:` line, or a closing reference), and,
since the 2026-11-30 revision, through an **inferred link that carries its
confidence and its reasons**. Deterministic cues are scored first (an item
number in prose, the item id or work already linked to the item, the branch
name, the repositories the item links to, the lane's declared repositories,
the owner, title and Done-when terms); a model-backed matcher, behind the
gateway and local-only when declared (ADR-293), takes what is left. An
inferred link is written as evidence only under `apply`, only at high
confidence with a clear margin, and only when a specific cue supports it;
a model's answer alone is capped below that bar. Everything else is a
`link_proposed` finding. Each written link is logged (`link_inferred`) with
its confidence and reasons, and a person can refuse it (`rejected_links`).

**`done` is a person's word.** Evidence moves an item to `in_progress` (open
or merged linked work, a closed linked issue) and never to `done`: merges and
a closed program issue only propose `done` and ask the owner whether the
Done-when is met. `done` is written only from `delivery_confirmed`, recorded
when a person sets delivery (`axi program item edit --delivery done`), and the
change log cites who said so. `evidence_state` keeps "nothing linked"
(`no_evidence`) apart from "linked but not started", and marks items no code
can show (`owner_word`). An item with no fresh evidence past
`program.owner_ask_after_days` becomes a structured owner ask
(`axiom.program.owner_ask/0.1`) with canned answers that are ordinary
`program.item_edit` calls.

## Options considered

- **Detect only (status quo).** Safe, but the percent goes stale and owners
  repeat what the evidence already says.
- **Write everything the evidence suggests, including dates.** Fastest to a
  "live" chart, but it moves commitments other people planned against without
  their owner, which is the failure ADR-173 already ruled out for estimates.
- **Infer links from text similarity or authorship.** Rejected in the first
  draft because a wrong guess silently moves progress. Adopted in the
  2026-11-30 revision with the guard that made it safe: every inferred link
  carries its confidence and reasons, only strong, specific links are
  written, a written link can only move an item to `in_progress` (never
  `done`), and a person can refuse it. On the live program 162 merged pull
  requests named no item and no status moved, so explicit links alone left
  the tracker stale, which is the failure this ADR exists to prevent.
- **Let a closed program issue mean done.** Rejected in the revision: on the
  live program, lane definition issues were closed while their work went on,
  and a closing reference in a pull request closes an issue with no person
  deciding the Done-when is met.

## Consequences

- The status page and change log show progress that follows the work, each
  change with a reason a reader can check.
- `delivery` joins the schema and `delivery_changed` joins the closed change
  vocabulary (ADR-165).
- Owners receive date proposals through the existing drift and `changes`
  surfaces; accepting one is an ordinary owner edit.
- `link_inferred` and `link_withdrawn` join the change vocabulary.
- Follow-up: let an owner accept a link proposal in one step, and deliver the
  owner ask (HERALD email with canned and free-text replies; the "Needs you"
  queue).
