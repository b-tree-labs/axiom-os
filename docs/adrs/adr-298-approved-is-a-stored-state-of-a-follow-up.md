# ADR-298: Approved is a stored state of a follow-up

**Status:** Accepted (2026-12-01, deciders: platform owner)
**Related:** [ADR-196](adr-196-a-follow-up-is-a-tracked-commitment-clerk-owns-it-the-scheduler-keeps-the-clock-and-herald-delivers.md) (Accepted; a follow-up is a tracked commitment; this ADR amends its D1 state list and its D3 ladder rules, and changes nothing else), [ADR-161](adr-161-program-tracking-is-a-composed-clerk.md) (the composed CLERK), [ADR-242](adr-242-clerk-writes-progress-from-cited-evidence-never-dates.md) (CLERK writes from cited evidence), [ADR-052](adr-052-database-tenancy-schema-per-extension.md) (a schema per extension)

## Context

ADR-196 D1 gives a follow-up six states: `open`, `due`, `acknowledged`, `snoozed`,
`done`, `expired`. Agents now file follow-ups for proposals that wait on a person
(a fix that runs only after its plan is approved). When the person approves,
`program.followup_mark` records an `approved` event in the journal and returns a
display-only `stage`, but the stored `state` stays where it was until `done`.

So every report that wants to say "approved, not yet applied" must replay the
journal. `owed`, `list`, the CLERK digest and the data-growth report cannot group
or count approved items from the record, and the ladder keeps reminding the owner
about a decision they already made.

## Decision

**`approved` is a seventh stored state, with an approver and a time. The record
says it, not only the journal.**

1. **Order.** `open`, `due`, `snoozed`, `acknowledged` and `expired` may move to
   `approved`; `approved` moves only to `done`. Acknowledging says "I have seen it";
   approving says "I decided yes", so it sits after acknowledging and before done.
   A `done` follow-up cannot be approved.
2. **Stored fields.** `approved_by` (the calling principal, per ADR-196 D5) and
   `approved_at`. They are kept when the follow-up is later closed, so a closed
   record still says who approved it.
3. **Idempotent.** Approving an approved follow-up changes nothing and answers
   "already approved"; the first approver and time stand. The journal row keeps
   its existing dedup key, so it is written once.
4. **Approval stops the reminders.** The person has answered, so the ladder stops
   and the clock row is cancelled, as an acknowledgement does. An approved
   follow-up stays owed until `done`, is never expired by the sweep (it is
   answered, not abandoned), is never reported missed, and cannot be snoozed
   (close it with `done`, which is what is still owed).
5. **Not nagging is not hiding.** An approved follow-up older than seven days is
   shown with `stalled: true` in every view, and `owed` groups approved items under
   their own heading. Nothing is sent for it.
6. **Reports read the state.** `owed` and `list` group by stored state; the
   data-growth report and the CLERK digest count their open items by state. The
   digest does not list personal follow-ups (ADR-196 D5 keeps them private).
7. **Migration.** Expand-only: two nullable columns, and the state check widened
   to admit `approved`. Existing follow-ups that carry an `approved` journal event
   are backfilled from the earliest such event: an unclosed one moves to
   `approved`, a closed one keeps `done` and gains its approver and time. A clock
   row left armed for a backfilled follow-up fires once and finds nothing to do.

`followup_mark` keeps its name and inputs (`mark='approved'`); the CLI gains
`followup approve`.

## Consequences

- Approved items are countable with one query; no caller replays the journal.
- An approved proposal that is never applied no longer reminds anyone. It stays
  in `owed`, marked stalled after a week, which is the trade chosen over repeating
  a reminder for a decision already made.
- The downgrade restores the narrower check only after approved rows are moved
  back, so it is written but not expected to run.
